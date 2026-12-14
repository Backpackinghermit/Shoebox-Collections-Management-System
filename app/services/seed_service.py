"""Demo seed generator: ~200 realistic objects with placeholder images & thumbnails."""

from __future__ import annotations

from datetime import date
import hashlib
import random
from pathlib import Path

from PIL import Image, ImageDraw
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import AppConfig
from app.models import (
    CollectionObject,
    Location,
    LocationHistory,
    ObjectImage,
    User,
)

CATEGORIES: list[dict[str, object]] = [
    {
        "type": "Textile",
        "titles": ["Wedding Ring Quilt", "Indigo Coverlet", "Work Apron", "Embroidered Sampler", "Linen Shirtwaist", "Woven Shawl"],
        "makers": ["Unknown, American", "Hannah Weller", "M. Ostrander", "E. Vance", "Local Guild"],
        "media": ["Cotton, indigo dye", "Wool and linen", "Silk on linen", "Handspun cotton", "Dyed wool"],
        "dimensions": ["84 x 76 in.", "72 x 68 in.", "34 x 28 in.", "16 x 14 in.", "24 x 18 in."],
        "color": (45, 106, 79),
    },
    {
        "type": "Ceramic",
        "titles": ["Stoneware Crock", "Slipware Pie Plate", "Salt-Glazed Jug", "Earthenware Pitcher", "Transferware Bowl"],
        "makers": ["J. Bell Pottery", "Unknown, Pennsylvania", "C. Hart & Son", "Shenandoah Kiln"],
        "media": ["Salt-glazed stoneware", "Redware, lead glaze", "Glazed earthenware", "Porcelain"],
        "dimensions": ["12 x 9 in.", "10 in. diam.", "14 x 8 in.", "8 x 6 in."],
        "color": (46, 95, 168),
    },
    {
        "type": "Tool & Hardware",
        "titles": ["Carpenter's Plane", "Forged Fireplace Trammel", "Brass Surveying Compass", "Spinning Wheel", "Cast-Iron Kettle"],
        "makers": ["Stanley Rule & Level", "Local Blacksmith", "W. & L.E. Gurley", "Unknown"],
        "media": ["Maple, steel", "Wrought iron", "Brass, glass", "Oak, iron", "Cast iron"],
        "dimensions": ["14 x 3 x 5 in.", "36 x 6 in.", "7 x 7 x 3 in.", "42 x 38 in."],
        "color": (178, 106, 0),
    },
    {
        "type": "Document & Archive",
        "titles": ["Dyer's Notebook", "Township Ledger", "Land Deed", "Account Book", "Broadside Poster", "Survey Map"],
        "makers": ["J. Caldwell", "Oakridge Clerk", "County Recorder", "H. Miller"],
        "media": ["Paper, iron gall ink", "Bound ledger paper", "Parchment, ink", "Letterpress on rag paper"],
        "dimensions": ["9 x 7 in.", "14 x 10 in.", "18 x 12 in.", "24 x 18 in."],
        "color": (107, 114, 128),
    },
    {
        "type": "Fine Art",
        "titles": ["Portrait of a Young Woman", "Pastoral Landscape", "Harbor Watercolor", "Silhouette Profile", "Botanical Study"],
        "makers": ["Unidentified Artist", "A. Peale (attr.)", "M. Greene", "T. Cole (circle of)"],
        "media": ["Oil on canvas", "Watercolor on paper", "Cut paper on silk", "Graphite and wash"],
        "dimensions": ["24 x 20 in.", "18 x 24 in.", "12 x 16 in.", "8 x 6 in."],
        "color": (179, 57, 43),
    },
]

LOCATIONS = [
    ("Main Building", None),
    ("Gallery 1", "Main Building"),
    ("Gallery 2", "Main Building"),
    ("Storage A-03", "Main Building"),
    ("Storage A-07", "Main Building"),
    ("Storage B-12", "Main Building"),
    ("Archive 4", "Main Building"),
    ("Conservation Lab", "Main Building"),
]

STATUSES = ["In storage", "In storage", "In storage", "On view", "Needs conservation"]
CONDITIONS = ["Good", "Fair", "Excellent", "Needs conservation"]


def _generate_placeholder_image(
    config: AppConfig,
    accession: str,
    title: str,
    rgb: tuple[int, int, int],
) -> tuple[str, str, int, str, int, int]:
    """Create a PNG placeholder image and 240x240 thumbnail on disk."""
    safe_name = accession.replace("/", "_").replace(".", "_")
    img_rel = f"images/{safe_name}.png"
    thumb_rel = f"thumbs/{safe_name}_thumb.png"
    img_abs = config.media_dir / img_rel
    thumb_abs = config.media_dir / thumb_rel

    img = Image.new("RGB", (600, 450), color=rgb)
    draw = ImageDraw.Draw(img)
    draw.rectangle([24, 24, 576, 426], outline=(255, 255, 255), width=4)
    draw.text((48, 190), accession, fill=(255, 255, 255))
    draw.text((48, 220), title[:36], fill=(235, 242, 238))
    img.save(img_abs, format="PNG")

    thumb = img.copy()
    thumb.thumbnail((240, 240))
    thumb.save(thumb_abs, format="PNG")

    raw_bytes = img_abs.read_bytes()
    sha = hashlib.sha256(raw_bytes).hexdigest()
    return img_rel, thumb_rel, len(raw_bytes), sha, 600, 450


def seed_demo_data(
    db: Session,
    config: AppConfig,
    *,
    count: int = 200,
    generate_images: bool = True,
    seed: int = 42,
) -> int:
    """Populate realistic sample locations and objects if not already seeded."""
    existing = db.execute(select(func.count(CollectionObject.id))).scalar_one()
    if existing >= count:
        return 0

    rng = random.Random(seed)
    admin = db.execute(select(User).where(User.role == "admin").limit(1)).scalar_one_or_none()
    user_id = admin.id if admin else None

    loc_map: dict[str, Location] = {}
    for name, parent_name in LOCATIONS:
        parent = loc_map.get(parent_name) if parent_name else None
        full_path = f"{parent.full_path} > {name}" if parent else name
        loc = db.execute(select(Location).where(Location.full_path == full_path)).scalar_one_or_none()
        if loc is None:
            loc = Location(name=name, full_path=full_path, parent_id=parent.id if parent else None)
            db.add(loc)
            db.flush()
        loc_map[name] = loc

    leaf_locations = [loc_map[name] for name, parent in LOCATIONS if parent is not None]
    created = 0

    for i in range(1, count + 1):
        year = rng.randint(1975, 2024)
        lot = (i % 45) + 1
        accession = f"{year}.{lot:03d}.{i:03d}"
        if db.execute(select(CollectionObject.id).where(CollectionObject.accession_number == accession)).scalar_one_or_none():
            continue

        cat = CATEGORIES[(i - 1) % len(CATEGORIES)]
        title_base = rng.choice(cat["titles"])  # type: ignore[arg-type]
        title = f"{title_base} #{i}" if i > 20 else str(title_base)
        maker = rng.choice(cat["makers"])  # type: ignore[arg-type]
        medium = rng.choice(cat["media"])  # type: ignore[arg-type]
        dimensions = rng.choice(cat["dimensions"])  # type: ignore[arg-type]
        date_year = rng.randint(1810, 1965)
        date_display = f"ca. {date_year}" if i % 3 == 0 else str(date_year)
        status = rng.choice(["In storage", "In storage", "In storage", "On view", "On view", "On loan"])
        condition = "Needs conservation" if i % 9 == 0 else rng.choice(CONDITIONS)
        acc_date = date(year, rng.randint(1, 12), rng.randint(1, 28))
        loc = rng.choice(leaf_locations)

        obj = CollectionObject(
            accession_number=accession,
            accession_date=acc_date,
            title=title,
            object_type=str(cat["type"]),
            description=f"Cataloged {str(cat['type']).lower()} example ({medium.lower()}) dating to {date_display}.",
            maker=str(maker),
            date_display=date_display,
            date_start=date_year,
            date_end=date_year,
            medium=str(medium),
            dimensions=str(dimensions),
            condition=condition,
            status=status,
            current_location_id=loc.id,
            created_by=user_id,
            updated_by=user_id,
        )
        db.add(obj)
        db.flush()

        db.add(
            LocationHistory(
                object_id=obj.id,
                from_location_id=None,
                to_location_id=loc.id,
                from_location_text=None,
                to_location_text=loc.full_path,
                moved_by=user_id,
                reason="Initial catalog entry",
            )
        )

        if generate_images:
            img_rel, thumb_rel, size, sha, w, h = _generate_placeholder_image(
                config, accession, title, cat["color"]  # type: ignore[arg-type]
            )
            db.add(
                ObjectImage(
                    object_id=obj.id,
                    file_path=img_rel,
                    thumb_path=thumb_rel,
                    original_filename=Path(img_rel).name,
                    mime_type="image/png",
                    file_size=size,
                    sha256=sha,
                    width=w,
                    height=h,
                    caption=f"Primary view of {title}",
                    sort_order=0,
                    is_primary=True,
                    uploaded_by=user_id,
                )
            )
        created += 1

    db.commit()
    return created
