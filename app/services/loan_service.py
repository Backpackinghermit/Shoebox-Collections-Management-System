"""Unified Loans module service (outgoing & incoming loans, objects, disk documents, and locking)."""

from __future__ import annotations

import hashlib
import mimetypes
import re
import uuid
from datetime import date, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session, selectinload

from app.config import AppConfig
from app.models import CollectionObject, Loan, LoanDocument, LoanObject, ObjectImage, User, utcnow
from app.services.audit_service import log_audit_event
from app.services.media_service import MAX_DOC_BYTES, stream_upload_to_path

VALID_LOAN_DIRECTIONS = ("outgoing", "incoming")
VALID_LOAN_STATUSES = ("requested", "approved", "active", "overdue", "returned")
MAX_LOAN_DOC_BYTES = MAX_DOC_BYTES

_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


class LoanLockError(Exception):
    """Raised on concurrent edit version mismatch for a Loan."""

    def __init__(self, current_loan: Loan, updated_at: datetime) -> None:
        self.current_loan = current_loan
        ts = updated_at.strftime("%Y-%m-%d %H:%M UTC") if updated_at else "recently"
        self.message = (
            f"Loan {current_loan.loan_number} was updated at {ts} while you were editing. "
            "Review the latest details before saving."
        )
        super().__init__(self.message)


def _parse_opt_date(raw: str | date | None, label: str) -> date | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, date):
        return raw
    clean = str(raw).strip()
    if not clean:
        return None
    try:
        return date.fromisoformat(clean)
    except ValueError as exc:
        raise ValueError(f"{label} must be a valid date (YYYY-MM-DD).") from exc


def effective_loan_status(loan: Loan, today: date | None = None) -> str:
    """Compute effective status, flagging active past-due loans as overdue."""
    ref_day = today or date.today()
    if loan.status == "returned":
        return "returned"
    if loan.status == "overdue":
        return "overdue"
    if loan.end_date is not None and loan.end_date < ref_day and loan.status in ("active", "approved"):
        return "overdue"
    return loan.status


def loan_status_presentation(eff_status: str, direction: str = "outgoing") -> tuple[str, str]:
    """Return (display_label, dot_css_class) matching Mockup 4."""
    if eff_status == "requested":
        return "Awaiting signature", "dot-amber"
    if eff_status == "approved":
        return "Agreement signed", "dot-blue"
    if eff_status == "active":
        return ("Active (borrowed)" if direction == "incoming" else "Active / Out"), "dot-green"
    if eff_status == "overdue":
        return "Overdue", "dot-red"
    if eff_status == "returned":
        return "Returned", "dot-neutral"
    return eff_status.title(), "dot-neutral"


def generate_next_loan_number(db: Session, direction: str = "outgoing") -> str:
    """Generate a unique sequential loan number such as L-2026-001 or IL-2026-001."""
    prefix = "IL" if direction == "incoming" else "L"
    year = date.today().year
    seq = db.execute(select(func.count(Loan.id))).scalar_one() + 1
    while True:
        candidate = f"{prefix}-{year}-{seq:03d}"
        exists_id = db.execute(
            select(Loan.id).where(func.lower(Loan.loan_number) == candidate.lower())
        ).scalar_one_or_none()
        if exists_id is None:
            return candidate
        seq += 1


def _matches_bucket(eff_status: str, bucket: str) -> bool:
    if bucket in ("", "all"):
        return True
    if bucket == "active":
        return eff_status == "active"
    if bucket == "pending":
        return eff_status in ("requested", "approved")
    if bucket == "overdue":
        return eff_status == "overdue"
    if bucket == "returned":
        return eff_status == "returned"
    return True


def list_loans_and_counts(
    db: Session,
    *,
    direction_filter: str = "",
    bucket: str = "all",
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Return filtered loan rows (with object summaries) and sidebar counts grouped by direction."""
    today = date.today()
    all_loans = list(
        db.execute(
            select(Loan).order_by(Loan.end_date.is_(None).asc(), Loan.end_date.asc(), Loan.id.desc())
        ).scalars().all()
    )

    loan_ids = [ln.id for ln in all_loans]
    objects_by_loan: dict[int, list[CollectionObject]] = {}
    if loan_ids:
        lo_rows = db.execute(
            select(LoanObject.loan_id, CollectionObject)
            .join(CollectionObject, CollectionObject.id == LoanObject.object_id)
            .where(LoanObject.loan_id.in_(loan_ids))
            .order_by(CollectionObject.title.asc())
        ).all()
        for lid, cobj in lo_rows:
            objects_by_loan.setdefault(lid, []).append(cobj)

    counts: dict[str, Any] = {
        "total": len(all_loans),
        "outgoing": {"all": 0, "active": 0, "pending": 0, "overdue": 0, "returned": 0},
        "incoming": {"all": 0, "active": 0, "pending": 0, "overdue": 0, "returned": 0},
    }

    filtered_rows: list[dict[str, Any]] = []
    dir_clean = direction_filter.strip().lower()
    bucket_clean = (bucket or "all").strip().lower()

    for ln in all_loans:
        eff = effective_loan_status(ln, today)
        d_key = "incoming" if ln.direction == "incoming" else "outgoing"
        counts[d_key]["all"] += 1
        if eff == "active":
            counts[d_key]["active"] += 1
        elif eff in ("requested", "approved"):
            counts[d_key]["pending"] += 1
        elif eff == "overdue":
            counts[d_key]["overdue"] += 1
        elif eff == "returned":
            counts[d_key]["returned"] += 1

        if dir_clean in VALID_LOAN_DIRECTIONS and d_key != dir_clean:
            continue
        if not _matches_bucket(eff, bucket_clean):
            continue

        linked_objs = objects_by_loan.get(ln.id, [])
        if not linked_objs:
            obj_summary = "No objects linked"
        elif len(linked_objs) <= 2:
            obj_summary = ", ".join(o.title for o in linked_objs)
        else:
            obj_summary = f"{linked_objs[0].title}, {linked_objs[1].title} (+{len(linked_objs) - 2} more)"

        label, dot_cls = loan_status_presentation(eff, d_key)
        filtered_rows.append(
            {
                "loan": ln,
                "objects": linked_objs,
                "objects_summary": obj_summary,
                "effective_status": eff,
                "status_label": label,
                "status_dot": dot_cls,
            }
        )

    return filtered_rows, counts


def create_loan(
    db: Session,
    *,
    loan_number_raw: str | None = None,
    direction: str = "outgoing",
    counterparty_name: str,
    contact_details: str | None = None,
    start_date_raw: str | None = None,
    end_date_raw: str | None = None,
    status: str = "requested",
    next_step: str | None = None,
    notes: str | None = None,
    initial_object_ids: list[int] | None = None,
    user: User,
) -> Loan:
    """Create an outgoing or incoming loan record and link initial objects."""
    clean_dir = (direction or "outgoing").strip().lower()
    if clean_dir not in VALID_LOAN_DIRECTIONS:
        raise ValueError("Loan direction must be outgoing or incoming.")

    clean_party = (counterparty_name or "").strip()
    if not clean_party:
        raise ValueError("Borrower or lender name is required.")

    clean_num = (loan_number_raw or "").strip()[:80] or generate_next_loan_number(db, clean_dir)
    dup = db.execute(
        select(Loan.id).where(func.lower(Loan.loan_number) == clean_num.lower())
    ).scalar_one_or_none()
    if dup is not None:
        raise ValueError(f"Loan number '{clean_num}' is already in use.")

    start_dt = _parse_opt_date(start_date_raw, "Start / Out date")
    end_dt = _parse_opt_date(end_date_raw, "Due back date")
    if start_dt and end_dt and end_dt < start_dt:
        raise ValueError("Due back date cannot be earlier than start date.")

    clean_status = (status or "requested").strip().lower()
    if clean_status not in VALID_LOAN_STATUSES:
        clean_status = "requested"

    now = utcnow()
    loan = Loan(
        loan_number=clean_num,
        direction=clean_dir,
        counterparty_name=clean_party[:200],
        contact_details=(contact_details or "").strip() or None,
        start_date=start_dt,
        end_date=end_dt,
        status=clean_status,
        next_step=(next_step or "").strip()[:255] or None,
        notes=(notes or "").strip() or None,
        version=1,
        created_by=user.id,
        created_at=now,
        updated_at=now,
    )
    db.add(loan)
    db.flush()

    added_count = 0
    if initial_object_ids:
        seen: set[int] = set()
        for oid in initial_object_ids:
            if oid in seen or db.get(CollectionObject, oid) is None:
                continue
            seen.add(oid)
            db.add(LoanObject(loan_id=loan.id, object_id=oid))
            added_count += 1

    log_audit_event(
        db,
        user=user,
        entity_type="loan",
        entity_id=loan.id,
        action="create",
        summary=f"Created {clean_dir} loan {loan.loan_number} with '{loan.counterparty_name}' ({added_count} objects)",
    )
    db.commit()
    db.refresh(loan)
    return loan


def update_loan(
    db: Session,
    *,
    loan_id: int,
    expected_version: int,
    loan_number_raw: str,
    direction: str,
    counterparty_name: str,
    contact_details: str | None = None,
    start_date_raw: str | None = None,
    end_date_raw: str | None = None,
    status: str = "requested",
    next_step: str | None = None,
    notes: str | None = None,
    user: User,
) -> Loan:
    """Update a loan record with optimistic locking."""
    loan = db.get(Loan, loan_id)
    if loan is None:
        raise LookupError("Loan not found.")

    if loan.version != expected_version:
        raise LoanLockError(loan, loan.updated_at)

    clean_dir = (direction or loan.direction).strip().lower()
    if clean_dir not in VALID_LOAN_DIRECTIONS:
        raise ValueError("Loan direction must be outgoing or incoming.")

    clean_num = (loan_number_raw or "").strip()[:80]
    if not clean_num:
        raise ValueError("Loan number is required.")

    dup = db.execute(
        select(Loan.id).where(func.lower(Loan.loan_number) == clean_num.lower(), Loan.id != loan.id)
    ).scalar_one_or_none()
    if dup is not None:
        raise ValueError(f"Loan number '{clean_num}' is already in use.")

    clean_party = (counterparty_name or "").strip()
    if not clean_party:
        raise ValueError("Borrower or lender name is required.")

    start_dt = _parse_opt_date(start_date_raw, "Start / Out date")
    end_dt = _parse_opt_date(end_date_raw, "Due back date")
    if start_dt and end_dt and end_dt < start_dt:
        raise ValueError("Due back date cannot be earlier than start date.")

    clean_status = (status or loan.status).strip().lower()
    if clean_status not in VALID_LOAN_STATUSES:
        clean_status = "requested"

    claim = db.execute(
        update(Loan)
        .where(Loan.id == loan.id, Loan.version == expected_version)
        .values(version=expected_version + 1)
    )
    if claim.rowcount != 1:
        db.rollback()
        fresh = db.get(Loan, loan_id)
        assert fresh is not None
        raise LoanLockError(fresh, fresh.updated_at)

    updates = {
        "loan_number": clean_num,
        "direction": clean_dir,
        "counterparty_name": clean_party[:200],
        "contact_details": (contact_details or "").strip() or None,
        "start_date": start_dt,
        "end_date": end_dt,
        "status": clean_status,
        "next_step": (next_step or "").strip()[:255] or None,
        "notes": (notes or "").strip() or None,
    }

    changes: dict[str, dict[str, Any]] = {}
    for k, new_val in updates.items():
        old_val = getattr(loan, k)
        if old_val != new_val:
            changes[k] = {"old": old_val, "new": new_val}
            setattr(loan, k, new_val)

    loan.version = expected_version + 1
    loan.updated_at = utcnow()
    log_audit_event(
        db,
        user=user,
        entity_type="loan",
        entity_id=loan.id,
        action="update",
        summary=f"Updated loan {loan.loan_number}",
        changes=changes or None,
    )
    db.commit()
    db.refresh(loan)
    return loan


def delete_loan(db: Session, config: AppConfig, *, loan_id: int, user: User) -> None:
    """Delete a loan record and clean up its attached documents on disk."""
    loan = db.get(Loan, loan_id)
    if loan is None:
        raise LookupError("Loan not found.")

    docs = list(
        db.execute(select(LoanDocument).where(LoanDocument.loan_id == loan.id)).scalars().all()
    )
    doc_paths = [config.media_dir / d.file_path for d in docs]
    lnum = loan.loan_number

    for d in docs:
        db.delete(d)
    db.delete(loan)
    log_audit_event(
        db,
        user=user,
        entity_type="loan",
        entity_id=loan_id,
        action="delete",
        summary=f"Deleted loan {lnum}",
    )
    db.commit()

    for path in doc_paths:
        try:
            if path.is_file():
                path.unlink()
        except OSError:
            pass


def get_loan_detail(
    db: Session,
    loan_id: int,
) -> tuple[Loan | None, list[dict[str, Any]], list[LoanDocument]]:
    """Return (loan, involved_objects_with_thumbs, attached_documents)."""
    loan = db.get(Loan, loan_id)
    if loan is None:
        return None, [], []

    rows = db.execute(
        select(LoanObject, CollectionObject)
        .join(CollectionObject, CollectionObject.id == LoanObject.object_id)
        .options(selectinload(CollectionObject.current_location))
        .where(LoanObject.loan_id == loan.id)
        .order_by(CollectionObject.accession_number.asc())
    ).all()

    obj_ids = [obj.id for _, obj in rows]
    thumbs: dict[int, str] = {}
    if obj_ids:
        img_rows = db.execute(
            select(ObjectImage)
            .where(ObjectImage.object_id.in_(obj_ids))
            .order_by(ObjectImage.is_primary.desc(), ObjectImage.sort_order.asc(), ObjectImage.id.asc())
        ).scalars().all()
        for im in img_rows:
            if im.object_id not in thumbs:
                thumbs[im.object_id] = im.thumb_path

    object_entries = [
        {"loan_object": lo, "obj": obj, "thumb_path": thumbs.get(obj.id)}
        for lo, obj in rows
    ]

    docs = list(
        db.execute(
            select(LoanDocument)
            .where(LoanDocument.loan_id == loan.id)
            .order_by(LoanDocument.uploaded_at.desc(), LoanDocument.id.desc())
        ).scalars().all()
    )
    return loan, object_entries, docs


def add_objects_to_loan(
    db: Session,
    *,
    loan_id: int,
    object_ids: list[int] | None = None,
    accession_numbers_raw: str = "",
    user: User,
) -> int:
    """Link one or more catalog objects to a loan."""
    loan = db.get(Loan, loan_id)
    if loan is None:
        raise LookupError("Loan not found.")

    resolved_ids: list[int] = list(object_ids or [])
    if accession_numbers_raw.strip():
        tokens = [t.strip().lower() for t in re.split(r"[,\n;]+", accession_numbers_raw) if t.strip()]
        if tokens:
            found = db.execute(
                select(CollectionObject.id).where(func.lower(CollectionObject.accession_number).in_(tokens))
            ).scalars().all()
            resolved_ids.extend(found)

    existing = set(
        db.execute(select(LoanObject.object_id).where(LoanObject.loan_id == loan.id)).scalars().all()
    )
    added = 0
    for oid in resolved_ids:
        if oid in existing or db.get(CollectionObject, oid) is None:
            continue
        existing.add(oid)
        db.add(LoanObject(loan_id=loan.id, object_id=oid))
        added += 1

    if added:
        loan.updated_at = utcnow()
        log_audit_event(
            db,
            user=user,
            entity_type="loan",
            entity_id=loan.id,
            action="update",
            summary=f"Added {added} object(s) to loan {loan.loan_number}",
        )
        db.commit()
    return added


def update_loan_object_notes(
    db: Session,
    *,
    loan_id: int,
    loan_object_id: int,
    notes: str | None,
    user: User,
) -> None:
    """Update per-object loan notes."""
    lo = db.execute(
        select(LoanObject).where(LoanObject.id == loan_object_id, LoanObject.loan_id == loan_id)
    ).scalar_one_or_none()
    if lo is None:
        raise LookupError("Loan object entry not found.")
    lo.notes = (notes or "").strip() or None
    log_audit_event(
        db,
        user=user,
        entity_type="loan",
        entity_id=loan_id,
        action="update",
        summary=f"Updated object note on loan #{loan_id}",
    )
    db.commit()


def remove_object_from_loan(
    db: Session,
    *,
    loan_id: int,
    loan_object_id: int,
    user: User,
) -> None:
    """Unlink an object from a loan."""
    lo = db.execute(
        select(LoanObject).where(LoanObject.id == loan_object_id, LoanObject.loan_id == loan_id)
    ).scalar_one_or_none()
    if lo is None:
        return
    oid = lo.object_id
    db.delete(lo)
    log_audit_event(
        db,
        user=user,
        entity_type="loan",
        entity_id=loan_id,
        action="update",
        summary=f"Removed object #{oid} from loan #{loan_id}",
    )
    db.commit()


def add_loan_document(
    db: Session,
    config: AppConfig,
    *,
    loan: Loan,
    filename: str,
    content_type: str | None,
    data_bytes: bytes | None = None,
    staged_file_path: Path | None = None,
    staged_file_size: int | None = None,
    staged_sha256: str | None = None,
    title: str | None,
    user: User,
) -> LoanDocument:
    """Save a loan agreement/paperwork file on disk and store metadata in loan_documents."""
    base = Path(filename or "loan_document.pdf").name
    safe_orig = _SAFE_FILENAME_RE.sub("_", base).strip("._")[:120] or "loan_document.pdf"
    unique_id = uuid.uuid4().hex[:12]
    doc_rel = f"docs/loan_{loan.id}_{unique_id}_{safe_orig}"
    doc_abs = config.media_dir / doc_rel

    if staged_file_path is not None:
        if not staged_file_path.is_file():
            raise ValueError("Uploaded document file is empty.")
        file_size = staged_file_size if staged_file_size is not None else staged_file_path.stat().st_size
        if file_size <= 0:
            raise ValueError("Uploaded document file is empty.")
        if file_size > MAX_LOAN_DOC_BYTES:
            limit_mb = max(1, MAX_LOAN_DOC_BYTES // (1024 * 1024))
            raise ValueError(f"Document exceeds the {limit_mb} MB upload limit.")
        if staged_sha256:
            sha = staged_sha256
        else:
            digest = hashlib.sha256()
            with staged_file_path.open("rb") as fh:
                for blk in iter(lambda: fh.read(1024 * 1024), b""):
                    digest.update(blk)
            sha = digest.hexdigest()
        doc_abs.parent.mkdir(parents=True, exist_ok=True)
        staged_file_path.replace(doc_abs)
    else:
        if not data_bytes:
            raise ValueError("Uploaded document file is empty.")
        if len(data_bytes) > MAX_LOAN_DOC_BYTES:
            limit_mb = max(1, MAX_LOAN_DOC_BYTES // (1024 * 1024))
            raise ValueError(f"Document exceeds the {limit_mb} MB upload limit.")
        doc_abs.parent.mkdir(parents=True, exist_ok=True)
        doc_abs.write_bytes(data_bytes)
        file_size = len(data_bytes)
        sha = hashlib.sha256(data_bytes).hexdigest()

    guessed_mime, _ = mimetypes.guess_type(safe_orig)
    mime = (content_type or guessed_mime or "application/octet-stream")[:100]
    clean_title = (title or "").strip()[:255] or Path(safe_orig).stem

    doc = LoanDocument(
        loan_id=loan.id,
        file_path=doc_rel,
        original_filename=safe_orig,
        title=clean_title,
        mime_type=mime,
        file_size=file_size,
        sha256=sha,
    )
    db.add(doc)
    db.flush()

    log_audit_event(
        db,
        user=user,
        entity_type="loan",
        entity_id=loan.id,
        action="upload_document",
        summary=f"Attached document '{clean_title}' to loan {loan.loan_number}",
    )
    db.commit()
    db.refresh(doc)
    return doc


async def add_loan_document_from_upload(
    db: Session,
    config: AppConfig,
    *,
    loan: Loan,
    upload_file: Any,
    title: str | None,
    user: User,
) -> LoanDocument:
    """Stream an UploadFile directly to disk and register it in loan_documents."""
    tmp_path = config.docs_dir / f".upload_loan_{uuid.uuid4().hex}.tmp"
    try:
        file_size, sha = await stream_upload_to_path(upload_file, tmp_path, MAX_LOAN_DOC_BYTES)
        return add_loan_document(
            db,
            config,
            loan=loan,
            filename=upload_file.filename or "loan_agreement.pdf",
            content_type=upload_file.content_type,
            staged_file_path=tmp_path,
            staged_file_size=file_size,
            staged_sha256=sha,
            title=title,
            user=user,
        )
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def delete_loan_document(
    db: Session,
    config: AppConfig,
    *,
    loan: Loan,
    doc_id: int,
    user: User,
) -> None:
    """Remove an attached loan document from DB and disk."""
    doc = db.execute(
        select(LoanDocument).where(LoanDocument.id == doc_id, LoanDocument.loan_id == loan.id)
    ).scalar_one_or_none()
    if doc is None:
        return
    doc_abs = config.media_dir / doc.file_path
    title = doc.title
    db.delete(doc)
    log_audit_event(
        db,
        user=user,
        entity_type="loan",
        entity_id=loan.id,
        action="delete_document",
        summary=f"Removed document '{title}' from loan {loan.loan_number}",
    )
    db.commit()
    try:
        if doc_abs.is_file():
            doc_abs.unlink()
    except OSError:
        pass
