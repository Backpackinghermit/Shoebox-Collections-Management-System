"""Disk-backed image, thumbnail, and document storage service (zero DB blobs)."""

from __future__ import annotations

import hashlib
import io
import logging
import os
import re
import uuid
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps, UnidentifiedImageError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import AppConfig
from app.models import CollectionObject, ConditionReport, CustodyReceipt, ObjectDocument, ObjectImage, TreatmentRecord, User
from app.services.audit_service import log_audit_event

logger = logging.getLogger(__name__)

ALLOWED_IMAGE_FORMATS: dict[str, tuple[str, str]] = {
    "JPEG": (".jpg", "image/jpeg"),
    "MPO": (".jpg", "image/jpeg"),
    "PNG": (".png", "image/png"),
    "WEBP": (".webp", "image/webp"),
    "GIF": (".gif", "image/gif"),
    "TIFF": (".tif", "image/tiff"),
    "BMP": (".bmp", "image/bmp"),
}
SAFE_INLINE_IMAGE_EXTENSIONS: frozenset[str] = frozenset(
    {".jpg", ".jpeg", ".png", ".webp", ".gif", ".tif", ".tiff", ".bmp"}
)


def resolve_detected_image_format(img_format: str | None) -> tuple[str, str]:
    """Return canonical (extension, mime_type) for a Pillow-detected image format."""
    key = (img_format or "").strip().upper()
    resolved = ALLOWED_IMAGE_FORMATS.get(key)
    if resolved is None:
        raise ValueError(
            "Unsupported image format. Allowed formats: JPEG, PNG, WebP, GIF, TIFF, BMP."
        )
    return resolved


def audit_existing_image_files(config: AppConfig) -> list[Path]:
    """Log warnings for any existing files in media/images/ that lack a safe image extension."""
    flagged: list[Path] = []
    if not config.images_dir.is_dir():
        return flagged
    for entry in sorted(config.images_dir.iterdir()):
        if entry.is_file() and entry.suffix.lower() not in SAFE_INLINE_IMAGE_EXTENSIONS:
            logger.warning("Non-image extension found in media/images: %s", entry.name)
            flagged.append(entry)
    return flagged


def _resolve_max_doc_bytes() -> int:
    """Resolve the document upload limit (default 250 MB, overridable via COLLECTIONS_MAX_DOC_MB)."""
    raw = os.environ.get("COLLECTIONS_MAX_DOC_MB", "").strip()
    if raw:
        try:
            mb = max(1, int(raw))
            return mb * 1024 * 1024
        except ValueError:
            pass
    return 250 * 1024 * 1024  # 250 MB default


MAX_IMAGE_BYTES = 100 * 1024 * 1024  # 100 MB
MAX_DOC_BYTES = _resolve_max_doc_bytes()
_UPLOAD_CHUNK_BYTES = 1024 * 1024  # 1 MiB
THUMB_SIZE = (240, 240)
PREVIEW_SIZE = (1600, 1600)
PREVIEW_QUALITY = 85
Image.MAX_IMAGE_PIXELS = 250_000_000  # 250 MP ceiling (safe for stitched scans, stops bombs)

_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _sanitize_filename(filename: str, fallback: str = "file") -> str:
    base = Path(filename or fallback).name
    cleaned = _SAFE_FILENAME_RE.sub("_", base).strip("._")
    return cleaned[:120] or fallback


def preview_rel_for_image(file_path: str) -> str:
    """Return the deterministic relative preview path for an image's file_path."""
    stem = Path(file_path).stem
    return f"previews/{stem}_preview.jpg"


def _render_preview_jpeg_bytes(img: Image.Image) -> bytes:
    """Render a web-sized (<=1600px) progressive JPEG preview from an already-transposed PIL Image."""
    preview = img.copy()
    if preview.mode in ("RGBA", "LA") or (preview.mode == "P" and "transparency" in preview.info):
        rgba = preview.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.getchannel("A"))
        preview = bg
    elif preview.mode != "RGB":
        preview = preview.convert("RGB")
    preview.thumbnail(PREVIEW_SIZE, Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    preview.save(buf, format="JPEG", quality=PREVIEW_QUALITY, optimize=True, progressive=True)
    return buf.getvalue()


def ensure_image_preview(config: AppConfig, file_path: str) -> Path:
    """Return the cached web preview path for `file_path`, generating it lazily on first request."""
    orig_abs = config.media_dir / file_path
    preview_abs = config.media_dir / preview_rel_for_image(file_path)
    if preview_abs.is_file():
        return preview_abs
    if not orig_abs.is_file():
        return orig_abs

    try:
        with Image.open(orig_abs) as opened:
            transposed = ImageOps.exif_transpose(opened)
            preview_bytes = _render_preview_jpeg_bytes(transposed)
        preview_abs.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = preview_abs.with_suffix(f".{uuid.uuid4().hex[:8]}.tmp")
        try:
            tmp_path.write_bytes(preview_bytes)
            tmp_path.replace(preview_abs)
        finally:
            tmp_path.unlink(missing_ok=True)
        return preview_abs
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
        return orig_abs


def add_object_image(
    db: Session,
    config: AppConfig,
    *,
    obj: CollectionObject,
    filename: str,
    content_type: str | None,
    data_bytes: bytes,
    caption: str | None = None,
    make_primary: bool = False,
    user: User | None = None,
) -> ObjectImage:
    """Validate an uploaded image, save it and a 240x240 thumbnail on disk, and store metadata."""
    if not data_bytes:
        raise ValueError("Uploaded image file is empty.")
    if len(data_bytes) > MAX_IMAGE_BYTES:
        raise ValueError("Image exceeds the 100 MB upload limit.")

    try:
        with Image.open(io.BytesIO(data_bytes)) as raw_img:
            raw_img.verify()
        with Image.open(io.BytesIO(data_bytes)) as opened:
            ext, mime = resolve_detected_image_format(opened.format)
            transposed = ImageOps.exif_transpose(opened)
            width, height = transposed.size
            preview_bytes = _render_preview_jpeg_bytes(transposed)
            thumb = transposed.copy()
            if thumb.mode not in ("RGB", "RGBA"):
                thumb = thumb.convert("RGB")
            thumb.thumbnail(THUMB_SIZE)
            thumb_buf = io.BytesIO()
            thumb.save(thumb_buf, format="PNG")
            thumb_bytes = thumb_buf.getvalue()
    except Image.DecompressionBombError as exc:
        raise ValueError("Image dimensions exceed the maximum safe pixel limit (250 MP).") from exc
    except (UnidentifiedImageError, OSError) as exc:
        raise ValueError("Uploaded file is not a valid image.") from exc

    safe_orig = _sanitize_filename(filename, fallback=f"image{ext}")
    unique_id = uuid.uuid4().hex[:12]

    img_rel = f"images/{obj.id}_{unique_id}{ext}"
    thumb_rel = f"thumbs/{obj.id}_{unique_id}_thumb.png"
    preview_rel = preview_rel_for_image(img_rel)
    img_abs = config.media_dir / img_rel
    thumb_abs = config.media_dir / thumb_rel
    preview_abs = config.media_dir / preview_rel

    img_abs.parent.mkdir(parents=True, exist_ok=True)
    thumb_abs.parent.mkdir(parents=True, exist_ok=True)
    preview_abs.parent.mkdir(parents=True, exist_ok=True)
    img_abs.write_bytes(data_bytes)
    thumb_abs.write_bytes(thumb_bytes)
    preview_abs.write_bytes(preview_bytes)

    sha256 = hashlib.sha256(data_bytes).hexdigest()

    existing_images = list(
        db.execute(
            select(ObjectImage)
            .where(ObjectImage.object_id == obj.id)
            .order_by(ObjectImage.sort_order.asc(), ObjectImage.id.asc())
        ).scalars().all()
    )
    is_primary = make_primary or len(existing_images) == 0
    if is_primary:
        for idx, existing in enumerate(existing_images, start=1):
            existing.is_primary = False
            existing.sort_order = idx
        next_order = 0
    else:
        next_order = (max((im.sort_order for im in existing_images), default=-1) + 1)

    record = ObjectImage(
        object_id=obj.id,
        file_path=img_rel,
        thumb_path=thumb_rel,
        original_filename=safe_orig,
        mime_type=mime,
        file_size=len(data_bytes),
        sha256=sha256,
        width=width,
        height=height,
        caption=(caption or "").strip() or None,
        sort_order=next_order,
        is_primary=is_primary,
        uploaded_by=user.id if user else None,
    )
    db.add(record)
    db.flush()

    log_audit_event(
        db,
        user=user,
        entity_type="object",
        entity_id=obj.id,
        action="upload_image",
        summary=f"Uploaded image '{safe_orig}' to {obj.accession_number}",
    )
    db.commit()
    db.refresh(record)
    return record


def set_primary_image(db: Session, *, obj: CollectionObject, image_id: int, user: User) -> None:
    """Mark one image on an object as the primary image and move it to the front of the gallery."""
    images = list(
        db.execute(
            select(ObjectImage)
            .where(ObjectImage.object_id == obj.id)
            .order_by(ObjectImage.sort_order.asc(), ObjectImage.id.asc())
        ).scalars().all()
    )
    target = next((im for im in images if im.id == image_id), None)
    if target is None:
        raise ValueError("Image not found on this object.")
    reordered = [target] + [im for im in images if im.id != image_id]
    for idx, im in enumerate(reordered):
        im.sort_order = idx
        im.is_primary = im.id == image_id
    log_audit_event(
        db,
        user=user,
        entity_type="object",
        entity_id=obj.id,
        action="update",
        summary=f"Set '{target.original_filename}' as primary image for {obj.accession_number}",
    )
    db.commit()


def reorder_object_image(
    db: Session,
    *,
    obj: CollectionObject,
    image_id: int,
    direction: str,
    user: User,
) -> None:
    """Move an image earlier ('up') or later ('down') in the object's gallery order."""
    images = list(
        db.execute(
            select(ObjectImage)
            .where(ObjectImage.object_id == obj.id)
            .order_by(ObjectImage.sort_order.asc(), ObjectImage.id.asc())
        ).scalars().all()
    )
    for idx, im in enumerate(images):
        im.sort_order = idx

    target_idx = next((idx for idx, im in enumerate(images) if im.id == image_id), None)
    if target_idx is None:
        raise ValueError("Image not found.")

    swap_idx = target_idx - 1 if direction == "up" else target_idx + 1
    if 0 <= swap_idx < len(images):
        images[target_idx].sort_order, images[swap_idx].sort_order = (
            images[swap_idx].sort_order,
            images[target_idx].sort_order,
        )
        log_audit_event(
            db,
            user=user,
            entity_type="object",
            entity_id=obj.id,
            action="update",
            summary=f"Reordered image '{images[target_idx].original_filename}' on {obj.accession_number}",
        )
        db.commit()


def update_image_caption(
    db: Session,
    *,
    obj: CollectionObject,
    image_id: int,
    caption: str | None,
    user: User,
) -> None:
    """Update an image caption."""
    image = db.execute(
        select(ObjectImage).where(ObjectImage.id == image_id, ObjectImage.object_id == obj.id)
    ).scalar_one_or_none()
    if image is None:
        raise ValueError("Image not found.")
    old_caption = image.caption
    new_caption = (caption or "").strip() or None
    image.caption = new_caption
    log_audit_event(
        db,
        user=user,
        entity_type="object",
        entity_id=obj.id,
        action="update",
        summary=f"Updated caption for '{image.original_filename}'",
        changes={"image_caption": {"old": old_caption, "new": new_caption}},
    )
    db.commit()


def delete_object_image(
    db: Session,
    config: AppConfig,
    *,
    obj: CollectionObject,
    image_id: int,
    user: User,
) -> None:
    """Remove an image record, clean up disk files, and ensure primary flag continuity."""
    image = db.execute(
        select(ObjectImage).where(ObjectImage.id == image_id, ObjectImage.object_id == obj.id)
    ).scalar_one_or_none()
    if image is None:
        raise ValueError("Image not found.")

    was_primary = image.is_primary
    img_abs = config.media_dir / image.file_path
    thumb_abs = config.media_dir / image.thumb_path
    preview_abs = config.media_dir / preview_rel_for_image(image.file_path)
    orig_name = image.original_filename

    db.delete(image)
    db.flush()

    if was_primary:
        next_img = db.execute(
            select(ObjectImage)
            .where(ObjectImage.object_id == obj.id)
            .order_by(ObjectImage.sort_order.asc(), ObjectImage.id.asc())
            .limit(1)
        ).scalar_one_or_none()
        if next_img is not None:
            next_img.is_primary = True

    log_audit_event(
        db,
        user=user,
        entity_type="object",
        entity_id=obj.id,
        action="delete_image",
        summary=f"Removed image '{orig_name}' from {obj.accession_number}",
    )
    db.commit()

    for path in (img_abs, thumb_abs, preview_abs):
        try:
            if path.is_file():
                path.unlink()
        except OSError:
            pass


async def read_upload_bounded(
    upload_file: Any,
    max_bytes: int,
    *,
    label: str = "File",
) -> bytes:
    """Read an UploadFile into memory in chunks while aborting immediately past `max_bytes`."""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await upload_file.read(_UPLOAD_CHUNK_BYTES)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            limit_mb = max(1, max_bytes // (1024 * 1024))
            raise ValueError(f"{label} exceeds the {limit_mb} MB upload limit.")
        chunks.append(chunk)
    return b"".join(chunks)


async def stream_upload_to_path(
    upload_file: Any,
    dest_path: Path,
    max_bytes: int,
) -> tuple[int, str]:
    """Stream an UploadFile directly to `dest_path` in chunks, computing SHA-256 and enforcing `max_bytes`."""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    total_bytes = 0
    try:
        with dest_path.open("wb") as out_fh:
            while True:
                chunk = await upload_file.read(_UPLOAD_CHUNK_BYTES)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > max_bytes:
                    limit_mb = max(1, max_bytes // (1024 * 1024))
                    raise ValueError(f"Document exceeds the {limit_mb} MB upload limit.")
                digest.update(chunk)
                out_fh.write(chunk)
        if total_bytes == 0:
            raise ValueError("Uploaded document file is empty.")
    except Exception:
        dest_path.unlink(missing_ok=True)
        raise
    return total_bytes, digest.hexdigest()


def add_object_document(
    db: Session,
    config: AppConfig,
    *,
    obj: CollectionObject,
    filename: str,
    content_type: str | None,
    data_bytes: bytes | None = None,
    staged_file_path: Path | None = None,
    staged_file_size: int | None = None,
    staged_sha256: str | None = None,
    title: str | None,
    doc_type: str | None,
    condition_report_id: int | None = None,
    custody_receipt_id: int | None = None,
    treatment_record_id: int | None = None,
    user: User | None = None,
    auto_commit: bool = True,
) -> ObjectDocument:
    """Store an attached document on disk and record metadata in object_documents."""
    if condition_report_id is not None:
        cr = db.execute(
            select(ConditionReport).where(
                ConditionReport.id == condition_report_id,
                ConditionReport.object_id == obj.id,
            )
        ).scalar_one_or_none()
        if cr is None:
            raise ValueError("Selected condition report does not belong to this object.")

    if custody_receipt_id is not None:
        rec = db.execute(
            select(CustodyReceipt).where(
                CustodyReceipt.id == custody_receipt_id,
                CustodyReceipt.object_id == obj.id,
            )
        ).scalar_one_or_none()
        if rec is None:
            raise ValueError("Selected custody receipt does not belong to this object.")

    if treatment_record_id is not None:
        tr = db.execute(
            select(TreatmentRecord).where(
                TreatmentRecord.id == treatment_record_id,
                TreatmentRecord.object_id == obj.id,
            )
        ).scalar_one_or_none()
        if tr is None:
            raise ValueError("Selected treatment record does not belong to this object.")

    safe_orig = _sanitize_filename(filename, fallback="document.bin")
    unique_id = uuid.uuid4().hex[:12]
    doc_rel = f"docs/{obj.id}_{unique_id}_{safe_orig}"
    doc_abs = config.media_dir / doc_rel

    if staged_file_path is not None:
        if not staged_file_path.is_file():
            raise ValueError("Uploaded document file is empty.")
        file_size = staged_file_size if staged_file_size is not None else staged_file_path.stat().st_size
        if file_size <= 0:
            raise ValueError("Uploaded document file is empty.")
        if file_size > MAX_DOC_BYTES:
            limit_mb = max(1, MAX_DOC_BYTES // (1024 * 1024))
            raise ValueError(f"Document exceeds the {limit_mb} MB upload limit.")
        if staged_sha256:
            sha256 = staged_sha256
        else:
            digest = hashlib.sha256()
            with staged_file_path.open("rb") as fh:
                for blk in iter(lambda: fh.read(_UPLOAD_CHUNK_BYTES), b""):
                    digest.update(blk)
            sha256 = digest.hexdigest()
        doc_abs.parent.mkdir(parents=True, exist_ok=True)
        staged_file_path.replace(doc_abs)
    else:
        if not data_bytes:
            raise ValueError("Uploaded document file is empty.")
        if len(data_bytes) > MAX_DOC_BYTES:
            limit_mb = max(1, MAX_DOC_BYTES // (1024 * 1024))
            raise ValueError(f"Document exceeds the {limit_mb} MB upload limit.")
        doc_abs.parent.mkdir(parents=True, exist_ok=True)
        doc_abs.write_bytes(data_bytes)
        file_size = len(data_bytes)
        sha256 = hashlib.sha256(data_bytes).hexdigest()

    import mimetypes

    guessed_mime, _ = mimetypes.guess_type(safe_orig)
    mime = content_type or guessed_mime or "application/octet-stream"
    clean_title = (title or "").strip() or Path(safe_orig).stem

    doc = ObjectDocument(
        object_id=obj.id,
        file_path=doc_rel,
        original_filename=safe_orig,
        title=clean_title[:255],
        doc_type=(doc_type or "").strip()[:60] or "Other",
        mime_type=mime[:100],
        file_size=file_size,
        sha256=sha256,
        condition_report_id=condition_report_id,
        custody_receipt_id=custody_receipt_id,
        treatment_record_id=treatment_record_id,
        uploaded_by=user.id if user else None,
    )
    db.add(doc)
    db.flush()

    log_audit_event(
        db,
        user=user,
        entity_type="object",
        entity_id=obj.id,
        action="upload_document",
        summary=f"Attached document '{clean_title}' to {obj.accession_number}",
    )
    if auto_commit:
        db.commit()
        db.refresh(doc)
    return doc


async def add_object_document_from_upload(
    db: Session,
    config: AppConfig,
    *,
    obj: CollectionObject,
    upload_file: Any,
    title: str | None,
    doc_type: str | None,
    condition_report_id: int | None = None,
    custody_receipt_id: int | None = None,
    treatment_record_id: int | None = None,
    user: User | None = None,
    auto_commit: bool = True,
) -> ObjectDocument:
    """Stream an UploadFile directly to disk and register it in object_documents."""
    tmp_path = config.docs_dir / f".upload_{uuid.uuid4().hex}.tmp"
    doc_path_to_cleanup: Path | None = None
    try:
        file_size, sha256 = await stream_upload_to_path(upload_file, tmp_path, MAX_DOC_BYTES)
        doc = add_object_document(
            db,
            config,
            obj=obj,
            filename=upload_file.filename or "document.pdf",
            content_type=upload_file.content_type,
            staged_file_path=tmp_path,
            staged_file_size=file_size,
            staged_sha256=sha256,
            title=title,
            doc_type=doc_type,
            condition_report_id=condition_report_id,
            custody_receipt_id=custody_receipt_id,
            treatment_record_id=treatment_record_id,
            user=user,
            auto_commit=auto_commit,
        )
        doc_path_to_cleanup = config.media_dir / doc.file_path
        return doc
    except Exception:
        tmp_path.unlink(missing_ok=True)
        if doc_path_to_cleanup is not None and auto_commit:
            doc_path_to_cleanup.unlink(missing_ok=True)
        raise


def delete_object_document(
    db: Session,
    config: AppConfig,
    *,
    obj: CollectionObject,
    doc_id: int,
    user: User,
) -> None:
    """Remove an attached document from DB and disk."""
    doc = db.execute(
        select(ObjectDocument).where(ObjectDocument.id == doc_id, ObjectDocument.object_id == obj.id)
    ).scalar_one_or_none()
    if doc is None:
        raise ValueError("Document not found.")

    doc_abs = config.media_dir / doc.file_path
    doc_title = doc.title
    db.delete(doc)
    log_audit_event(
        db,
        user=user,
        entity_type="object",
        entity_id=obj.id,
        action="delete_document",
        summary=f"Removed document '{doc_title}' from {obj.accession_number}",
    )
    db.commit()

    try:
        if doc_abs.is_file():
            doc_abs.unlink()
    except OSError:
        pass
