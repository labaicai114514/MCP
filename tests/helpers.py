from __future__ import annotations

import zipfile
from pathlib import Path

from PIL import Image, ImageDraw


def save_jpeg(path: Path, width: int = 800, height: int = 600, color=(30, 60, 120), mode: str = "RGB", exif_orientation: int | None = None) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("L", (width, height), 128) if mode == "L" else Image.new(mode, (width, height), color)
    exif = None
    if exif_orientation is not None:
        exif = Image.Exif()
        exif[274] = exif_orientation
    save_kwargs = {"format": "JPEG", "quality": 90}
    if exif is not None:
        save_kwargs["exif"] = exif
    img.save(path, **save_kwargs)
    return path


def save_two_tone(path: Path, width: int = 800, height: int = 600, exif_orientation: int | None = None) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (width, height), (220, 30, 30))
    ImageDraw.Draw(img).rectangle([width // 2, 0, width - 1, height - 1], fill=(30, 30, 220))
    exif = None
    if exif_orientation is not None:
        exif = Image.Exif()
        exif[274] = exif_orientation
    save_kwargs = {"format": "JPEG", "quality": 92}
    if exif is not None:
        save_kwargs["exif"] = exif
    img.save(path, **save_kwargs)
    return path


def save_rgba_png(path: Path, width: int = 64, height: int = 64) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    ImageDraw.Draw(img).rectangle([0, 0, width // 2 - 1, height - 1], fill=(200, 20, 20, 255))
    img.save(path, format="PNG")
    return path


def make_zip(path: Path, files: dict[str, bytes]) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return path


def rows(project, sql: str, *args):
    conn = project.db()
    try:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


def box_object(x0, y0, x1, y1, color=0, vehicle=5, view_id=None, v=(2, 2, 2, 2)):
    obj = {
        "color_id": color,
        "vehicle_id": vehicle,
        "corners": [
            {"x": x0, "y": y0, "v": v[0]},
            {"x": x0, "y": y1, "v": v[1]},
            {"x": x1, "y": y1, "v": v[2]},
            {"x": x1, "y": y0, "v": v[3]},
        ],
    }
    if view_id is not None:
        obj["view_id"] = view_id
    return obj


def ingest_named(project, tmp_path, specs: dict):
    """specs: {filename: (width, height, color)} -> {filename: item_id}"""
    import uuid

    from atlabel.ingest import ingest

    src = tmp_path / f"src_{uuid.uuid4().hex[:8]}"
    for name, (w, h, color) in specs.items():
        save_jpeg(src / name, w, h, color)
    ingest(project, [src])
    conn = project.db()
    try:
        return {r["original_name"]: r["item_id"] for r in conn.execute("SELECT original_name, item_id FROM item_sources")}
    finally:
        conn.close()
