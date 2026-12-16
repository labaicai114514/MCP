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


def force_reject(project, item_id, reason_code="BOX_CORNER_ERROR", note=None, sub_reasons=(), reviewer="tester"):
    import json

    from atlabel.project import transaction, utc_iso

    conn = project.db()
    try:
        now = utc_iso()
        with transaction(conn):
            item = conn.execute("SELECT * FROM items WHERE item_id = ?", (item_id,)).fetchone()
            rev = conn.execute(
                "SELECT * FROM revisions WHERE item_id = ? AND revision_no = ?",
                (item_id, item["current_revision"]),
            ).fetchone()
            conn.execute(
                "INSERT INTO reviews(item_id, revision_no, revision_hash, decision, reason_code, sub_reasons_json, "
                "note, reviewer, created_at) VALUES(?, ?, ?, 'rejected', ?, ?, ?, ?, ?)",
                (item_id, item["current_revision"], rev["content_hash"], reason_code, json.dumps(list(sub_reasons)), note, reviewer, now),
            )
            conn.execute(
                "UPDATE items SET status = 'rework', rejection_count = rejection_count + 1, updated_at = ? WHERE item_id = ?",
                (now, item_id),
            )
    finally:
        conn.close()


def claim_first(project, tmp_path, name="img.jpg", w=1280, h=1024, color=(20, 30, 40)):
    ids = ingest_named(project, tmp_path, {name: (w, h, color)})
    item_id = ids[name]
    claim = workflow_claim(project, kind="auto", limit=1)
    assert len(claim) == 1 and claim[0]["item_id"] == item_id
    return item_id, claim[0]["claim_id"]


def workflow_claim(project, kind="auto", limit=1):
    from atlabel.workflow import claim_items

    return claim_items(project, kind=kind, limit=limit)["claims"]


def view_all(project, item_id, claim_id):
    from atlabel.workflow import get_scan_plan, view_image

    plan = get_scan_plan(project, item_id)
    view_image(project, item_id, claim_id)
    for tile in plan["tiles"]:
        view_image(project, item_id, claim_id, region=tile["region"], max_side=plan["preset"]["return_long_side"])
    return plan


from contextlib import contextmanager


@contextmanager
def running_server(app):
    """Run an ASGI app under uvicorn in a background thread and yield its base URL."""
    import socket
    import threading
    import time

    import uvicorn

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="on")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, name="atlabel-test-uvicorn", daemon=True)
    thread.start()
    deadline = time.time() + 20.0
    while time.time() < deadline:
        if getattr(server, "started", False):
            break
        if not thread.is_alive():
            raise RuntimeError("uvicorn exited before startup")
        time.sleep(0.05)
    else:
        raise RuntimeError("uvicorn did not start within 20s")
    try:
        yield "http://127.0.0.1:" + str(port)
    finally:
        server.should_exit = True
        thread.join(timeout=15.0)
