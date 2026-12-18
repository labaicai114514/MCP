from __future__ import annotations

import hashlib
import json
import math
import re
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml
from PIL import Image

from .contracts import (
    COLOR_NAMES,
    CONTRACT_VERSION,
    VEHICLE_NAMES,
    ContractError,
    format_label_line,
    render_data_yaml,
    resolve_objects,
    validate_geometry,
)
from .errors import AppError
from .project import Project, record_event, transaction, utc_iso
from .workflow import statistics

EXPORT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
_WINDOWS_RESERVED_NAMES = frozenset(
    ["CON", "PRN", "AUX", "NUL"] + [f"COM{i}" for i in range(1, 10)] + [f"LPT{i}" for i in range(1, 10)]
)
UPSTREAM_REPO = "https://github.com/zz17360039377-sys/armor-ulm"
UPSTREAM_COMMIT = "9559111f36d01702ded3ec411cad31536109b5b3"

# 独立校验器常量：不引用 contracts.format_label_line/parse_label_line/resolve_objects
_V_COLORS = {0: "red", 1: "blue", 2: "gray"}
_V_VEHICLES = {0: "sentry", 1: "no1", 2: "no2", 3: "no3", 4: "no4", 5: "outpost", 6: "base"}


def validate_export_id(export_id: Any) -> None:
    """校验 export_id：字符集/长度、禁止尾部点、禁止 Windows 保留设备名（含带扩展名的形式）。"""
    if not isinstance(export_id, str) or not EXPORT_ID_RE.match(export_id):
        raise AppError(
            "EXPORT_INVALID", "export_id must match [A-Za-z0-9][A-Za-z0-9_.-]{0,63}", {"export_id": export_id},
            fix="use letters, digits, underscore, dash or dot only",
        )
    if export_id.endswith("."):
        raise AppError(
            "EXPORT_INVALID", "export_id must not end with a dot (Windows strips trailing dots)",
            {"export_id": export_id}, fix="remove trailing dots from export_id",
        )
    stem = export_id.split(".", 1)[0].upper()
    if stem in _WINDOWS_RESERVED_NAMES:
        raise AppError(
            "EXPORT_INVALID", f"export_id uses reserved Windows device name {stem!r}",
            {"export_id": export_id}, fix="choose an export_id that is not a Windows reserved device name",
        )


def _expected_data_yaml() -> dict[str, Any]:
    names = {c * 7 + v: f"{_V_COLORS[c]}_{_V_VEHICLES[v]}" for c in range(3) for v in range(7)}
    return {
        "path": ".",
        "train": "images/train",
        "val": "images/val",
        "nc_vehicle": 7,
        "nc_color": 3,
        "nc": 21,
        "kpt_shape": [4, 3],
        "flip_idx": [1, 0, 3, 2],
        "vehicle_names": dict(_V_VEHICLES),
        "names": names,
    }


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def validate_export(export_dir: str | Path, allow_empty: bool = True) -> dict[str, Any]:
    """完全独立的导出重读校验：不调用 atlabel.contracts 的格式化/解析/几何函数。"""
    root = Path(export_dir)
    errors: list[str] = []
    error_count = 0
    stats: dict[str, Any] = {
        "images": {"train": 0, "val": 0},
        "objects": {"train": 0, "val": 0, "total": 0},
        "label_lines": 0,
        "class_counts": {},
    }

    def err(message: str) -> None:
        nonlocal error_count
        error_count += 1
        if len(errors) < 100:
            errors.append(message)

    if not root.is_dir():
        return {"ok": False, "errors": ["export directory does not exist"], "error_count": 1, "stats": stats}

    yaml_path = root / "data.yaml"
    if not yaml_path.is_file():
        err("data.yaml is missing")
    else:
        try:
            doc = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
        except yaml.YAMLError as exc:
            err(f"data.yaml: invalid YAML: {exc}")
            doc = None
        if doc is not None:
            expected = _expected_data_yaml()
            if not isinstance(doc, dict):
                err("data.yaml: top-level must be a mapping")
            else:
                for key, value in expected.items():
                    if doc.get(key) != value:
                        err(f"data.yaml: key {key!r} must equal {value!r}, got {doc.get(key)!r}")
                extra = sorted(set(doc) - set(expected))
                if extra:
                    err(f"data.yaml: unexpected keys {extra}")

    seen_hashes: dict[str, str] = {}
    for split in ("train", "val"):
        img_dir = root / "images" / split
        lbl_dir = root / "labels" / split
        if not img_dir.is_dir():
            err(f"images/{split} directory is missing")
            continue
        if not lbl_dir.is_dir():
            err(f"labels/{split} directory is missing")
            continue
        img_files = {p.stem: p for p in sorted(img_dir.iterdir()) if p.is_file() and p.suffix.lower() in (".jpg", ".jpeg")}
        lbl_files = {p.stem: p for p in sorted(lbl_dir.iterdir()) if p.is_file() and p.suffix.lower() == ".txt"}
        if not img_files:
            err(f"images/{split} is empty")
        for stem in sorted(set(lbl_files) - set(img_files)):
            err(f"labels/{split}/{stem}.txt has no matching image")
        for stem, img_path in sorted(img_files.items()):
            stats["images"][split] += 1
            data = img_path.read_bytes()
            sha = hashlib.sha256(data).hexdigest()
            rel_img = f"images/{split}/{img_path.name}"
            if sha in seen_hashes:
                err(f"duplicate image content: {rel_img} duplicates {seen_hashes[sha]}")
            else:
                seen_hashes[sha] = rel_img
            try:
                with Image.open(img_path) as im:
                    im.load()
                    if im.format != "JPEG":
                        err(f"{rel_img}: image must be JPEG, got {im.format}")
                    if im.width <= 0 or im.height <= 0:
                        err(f"{rel_img}: invalid image size")
            except Exception as exc:  # noqa: BLE001
                err(f"{rel_img}: cannot decode image: {exc}")
            lbl_path = lbl_files.get(stem)
            if lbl_path is None:
                err(f"{rel_img} has no matching label")
                continue
            rel_lbl = f"labels/{split}/{lbl_path.name}"
            try:
                text = lbl_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                err(f"{rel_lbl}: cannot read label: {exc}")
                continue
            lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
            if not lines and not allow_empty:
                err(f"{rel_lbl}: empty label file")
            seen_objects: list[tuple[int, int, tuple[float, float, float, float]]] = []
            for lineno, line in enumerate(lines, start=1):
                where = f"{rel_lbl}:{lineno}"
                tokens = line.split()
                if len(tokens) != 18:
                    err(f"{where}: expected 18 columns, got {len(tokens)}")
                    continue
                try:
                    color = int(tokens[0])
                    vehicle = int(tokens[1])
                    floats = [float(t) for t in tokens[2:]]
                except ValueError:
                    err(f"{where}: non-numeric token")
                    continue
                if color < 0 or color > 2:
                    err(f"{where}: color_id {color} out of range 0..2")
                    continue
                if vehicle < 0 or vehicle > 6:
                    err(f"{where}: vehicle_id {vehicle} out of range 0..6 (dual-attribute collision guard)")
                    continue
                if not all(math.isfinite(x) for x in floats):
                    err(f"{where}: non-finite coordinate")
                    continue
                cx, cy, w, h = floats[0:4]
                xs: list[float] = []
                ys: list[float] = []
                vs: list[int] = []
                ok = True
                for k in range(4):
                    x, y = floats[4 + 3 * k], floats[5 + 3 * k]
                    v_token = tokens[8 + 3 * k]
                    if v_token not in ("0", "1", "2"):
                        err(f"{where}: corner[{k}] v must be integer 0, 1 or 2")
                        ok = False
                    if not (0.0 <= x <= 1.0 and 0.0 <= y <= 1.0):
                        err(f"{where}: corner[{k}] coordinate out of [0,1]")
                        ok = False
                    xs.append(x)
                    ys.append(y)
                    vs.append(int(v_token) if v_token in ("0", "1", "2") else 0)
                if not ok:
                    continue
                pts = list(zip(xs, ys))
                crosses = []
                for k in range(4):
                    ax, ay = pts[k]
                    bx, by = pts[(k + 1) % 4]
                    dx, dy = pts[(k + 2) % 4]
                    crosses.append((bx - ax) * (dy - by) - (by - ay) * (dx - bx))
                if not all(c < -1e-9 for c in crosses):
                    err(f"{where}: corners must be a strict convex quadrilateral in lt->lb->rb->rt order")
                    continue
                if any(abs(pts[i][0] - pts[j][0]) < 1e-6 and abs(pts[i][1] - pts[j][1]) < 1e-6 for i in range(4) for j in range(i + 1, 4)):
                    err(f"{where}: duplicate corners")
                    continue
                px0, py0, px1, py1 = min(xs), min(ys), max(xs), max(ys)
                ecx, ecy, ew, eh = (px0 + px1) / 2.0, (py0 + py1) / 2.0, px1 - px0, py1 - py0
                if max(abs(cx - ecx), abs(cy - ecy), abs(w - ew), abs(h - eh)) > 3e-6:
                    err(f"{where}: box cx cy w h does not equal the corner AABB")
                if w <= 0 or h <= 0:
                    err(f"{where}: box width/height must be positive")
                bbox = (px0, py0, px1, py1)
                for pc, pv, pb in seen_objects:
                    if (pc, pv) == (color, vehicle):
                        inter = max(0.0, min(px1, pb[2]) - max(px0, pb[0])) * max(0.0, min(py1, pb[3]) - max(py0, pb[1]))
                        union = (px1 - px0) * (py1 - py0) + (pb[2] - pb[0]) * (pb[3] - pb[1]) - inter
                        if union > 0 and inter / union > 0.95:
                            err(f"{where}: duplicate object (same class, bbox IoU > 0.95)")
                seen_objects.append((color, vehicle, bbox))
                stats["label_lines"] += 1
                stats["objects"][split] += 1
                stats["objects"]["total"] += 1
                class_name = f"{_V_COLORS[color]}_{_V_VEHICLES[vehicle]}"
                stats["class_counts"][class_name] = stats["class_counts"].get(class_name, 0) + 1

    manifest_path = root / "manifest.json"
    if not manifest_path.is_file():
        err("manifest.json is missing")
    else:
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            listed = {f["path"]: f for f in manifest.get("files", [])}
            actual: set[str] = set()
            for sub in ("data.yaml", "images", "labels"):
                p = root / sub
                if p.is_file():
                    actual.add(sub)
                elif p.is_dir():
                    for f in p.rglob("*"):
                        if f.is_file():
                            actual.add(f.relative_to(root).as_posix())
            for rel, meta in listed.items():
                if rel not in actual:
                    err(f"manifest lists missing file {rel}")
                    continue
                data = (root / rel).read_bytes()
                if hashlib.sha256(data).hexdigest() != meta.get("sha256"):
                    err(f"manifest sha256 mismatch for {rel}")
                if len(data) != meta.get("bytes", len(data)):
                    err(f"manifest byte size mismatch for {rel}")
            for rel in sorted(actual - set(listed) - {"manifest.json", "data.yaml"}):
                err(f"file not listed in manifest: {rel}")
            counts = manifest.get("counts", {})
            if counts.get("train") != stats["images"]["train"]:
                err("manifest train count mismatch")
            if counts.get("val") != stats["images"]["val"]:
                err("manifest val count mismatch")
            if counts.get("objects_total") != stats["objects"]["total"]:
                err("manifest objects_total mismatch")
        except Exception as exc:  # noqa: BLE001
            err(f"manifest.json invalid: {exc}")

    return {"ok": error_count == 0, "errors": errors, "error_count": error_count, "stats": stats}


def _status_counts(items: list[Any]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for item in items:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    return counts


def export_dataset(project: Project, include_empty: bool = False, export_id: str | None = None) -> dict[str, Any]:
    cfg = project.config
    now_dt = datetime.now(timezone.utc)
    if export_id is None:
        export_id = f"exp_{now_dt.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
    validate_export_id(export_id)
    final_dir = project.exports_dir / export_id
    if final_dir.exists():
        raise AppError(
            "EXPORT_INVALID", f"export directory already exists: {final_dir}; exports are immutable",
            {"export_id": export_id}, fix="omit export_id or pass a new export_id",
        )

    conn = project.db()
    try:
        all_items = conn.execute("SELECT * FROM items ORDER BY split, item_id").fetchall()
        snapshot = {
            "max_event_id": int(conn.execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchone()[0]),
            "max_revision_id": int(conn.execute("SELECT COALESCE(MAX(id), 0) FROM revisions").fetchone()[0]),
            "items_total": len(all_items),
        }
        sources_by_item: dict[str, list[dict[str, str]]] = {}
        for s in conn.execute("SELECT item_id, source_name, member_path, original_name FROM item_sources ORDER BY id"):
            sources_by_item.setdefault(s["item_id"], []).append(
                {"source_name": s["source_name"], "member_path": s["member_path"], "original_name": s["original_name"]}
            )
        accepted = [
            i for i in all_items
            if i["status"] == "accepted" and i["accepted_revision"] is not None and i["accepted_revision"] == i["current_revision"]
        ]
        selected_raw: list[dict[str, Any]] = []
        for item in accepted:
            rev = conn.execute(
                "SELECT * FROM revisions WHERE item_id = ? AND revision_no = ?",
                (item["item_id"], item["accepted_revision"]),
            ).fetchone()
            if rev is None:
                raise AppError("EXPORT_INVALID", f"accepted revision missing for {item['item_id']}", {"item_id": item["item_id"]})
            accepted_review = conn.execute(
                "SELECT * FROM reviews WHERE item_id = ? AND revision_no = ? AND decision = 'accepted' ORDER BY id DESC LIMIT 1",
                (item["item_id"], item["accepted_revision"]),
            ).fetchone()
            selected_raw.append(
                {"item": item, "revision": rev, "accepted_review": dict(accepted_review) if accepted_review else None,
                 "sources": sources_by_item.get(item["item_id"], [])}
            )
        status_counts = _status_counts(all_items)
        accepted_mismatch = sum(
            1 for i in all_items
            if i["status"] == "accepted" and (i["accepted_revision"] is None or i["accepted_revision"] != i["current_revision"])
        )
    finally:
        conn.close()

    selected: list[dict[str, Any]] = []
    empty_excluded = 0
    for entry in selected_raw:
        item = entry["item"]
        rev = entry["revision"]
        raw_objects = json.loads(rev["objects_json"])
        if not raw_objects and not include_empty:
            empty_excluded += 1
            continue
        resolve_input = [
            {"color_id": o["color_id"], "vehicle_id": o["vehicle_id"], "corners": o["corners"]} for o in raw_objects
        ]
        try:
            resolved = resolve_objects(resolve_input, {})
        except ContractError as exc:
            raise AppError("EXPORT_INVALID", f"accepted revision of {item['item_id']} is invalid: {exc.message}", {"item_id": item["item_id"]}) from exc
        errors, _warnings = validate_geometry(
            resolved, item["width"], item["height"],
            corner_min_vector_px=project.config.corner_order_min_vector_px,
            corner_axis_min_cos=project.config.corner_order_axis_min_cos,
            edge_pairing_suspect_ratio=project.config.edge_pairing_suspect_ratio,
        )
        if errors:
            raise AppError("EXPORT_INVALID", f"accepted revision of {item['item_id']} fails geometry validation", {"item_id": item["item_id"], "errors": errors})
        selected.append({**entry, "objects": resolved})

    train_sel = [s for s in selected if s["item"]["split"] == "train"]
    val_sel = [s for s in selected if s["item"]["split"] == "val"]
    if not train_sel or not val_sel:
        raise AppError(
            "EXPORT_INVALID",
            f"both train and val must be non-empty (train={len(train_sel)}, val={len(val_sel)})",
            {"train": len(train_sel), "val": len(val_sel)},
            fix="确认 split.group_ranges/val_ratio 设置，并保证两个 split 都有人工接受的非空条目后再导出",
        )

    tmp_dir = project.exports_dir / f".tmp_{export_id}_{uuid.uuid4().hex[:6]}"
    try:
        for split in ("train", "val"):
            (tmp_dir / "images" / split).mkdir(parents=True, exist_ok=True)
            (tmp_dir / "labels" / split).mkdir(parents=True, exist_ok=True)
        (tmp_dir / "data.yaml").write_text(render_data_yaml(), encoding="utf-8", newline="\n")

        class_counts = {f"{COLOR_NAMES[c]}_{VEHICLE_NAMES[v]}": 0 for c in range(3) for v in range(7)}
        flags_counts = {"LOW_RES": 0, "HIGH_RES": 0, "EXTREME_ASPECT": 0}
        resolution_histogram: dict[str, int] = {}
        aspect_histogram: dict[str, int] = {}
        files: list[dict[str, Any]] = []
        manifest_items: list[dict[str, Any]] = []
        objects_total = 0
        small_objects = 0
        empty_exported = 0
        for sel in selected:
            item = sel["item"]
            rev = sel["revision"]
            resolved = sel["objects"]
            split = item["split"]
            iid = item["item_id"]
            flags = json.loads(item["flags_json"])
            for flag in flags:
                flags_counts[flag] = flags_counts.get(flag, 0) + 1
            res_key = f"{item['width']}x{item['height']}"
            resolution_histogram[res_key] = resolution_histogram.get(res_key, 0) + 1
            ar_key = f"{max(item['width'], item['height']) / min(item['width'], item['height']):.2f}"
            aspect_histogram[ar_key] = aspect_histogram.get(ar_key, 0) + 1

            img_rel = f"images/{split}/at_{iid}.jpg"
            lbl_rel = f"labels/{split}/at_{iid}.txt"
            dst_img = tmp_dir / img_rel
            shutil.copyfile(project.image_path(item["rel_path"]), dst_img)
            label_text = "".join(format_label_line(obj) + "\n" for obj in resolved)
            dst_lbl = tmp_dir / lbl_rel
            dst_lbl.write_text(label_text, encoding="utf-8", newline="\n")
            for rel, path in ((img_rel, dst_img), (lbl_rel, dst_lbl)):
                files.append({"path": rel, "sha256": _sha256_file(path), "bytes": path.stat().st_size})
            objects_total += len(resolved)
            if not resolved:
                empty_exported += 1
            for obj in resolved:
                class_counts[f"{COLOR_NAMES[obj.color_id]}_{VEHICLE_NAMES[obj.vehicle_id]}"] += 1
                if max(obj.w * item["width"], obj.h * item["height"]) < cfg.small_object_px:
                    small_objects += 1
            review = sel["accepted_review"]
            manifest_items.append(
                {
                    "item_id": iid,
                    "split": split,
                    "image": img_rel,
                    "label": lbl_rel,
                    "width": item["width"],
                    "height": item["height"],
                    "flags": flags,
                    "object_count": len(resolved),
                    "objects_digest": rev["objects_digest"],
                    "revision_no": rev["revision_no"],
                    "revision_hash": rev["content_hash"],
                    "warnings": [w["code"] for w in json.loads(rev["warnings_json"])],
                    "notes": rev["notes"],
                    "group_key": item["group_key"],
                    "split_basis": item["split_basis"],
                    "sources": sel["sources"],
                    "accepted_at": review["created_at"] if review else None,
                    "accepted_by": review["reviewer"] if review else None,
                }
            )

        basis_counts = {"group_ranges": 0, "file_hash": 0}
        for item in all_items:
            basis_counts[item["split_basis"]] = basis_counts.get(item["split_basis"], 0) + 1
        fallback_count = basis_counts.get("file_hash", 0)
        if not cfg.split.group_ranges:
            leakage_risk = True
            leakage_note = (
                "文件级切分（按 item_id 哈希）：未消除同场景/近帧跨 train/val 的泄漏风险；"
                "配置 split.group_ranges 后对新摄入数据分组切分，未配置前不能宣称已消除近帧泄漏。"
            )
        elif fallback_count > 0:
            leakage_risk = True
            leakage_note = (
                f"分组切分：{fallback_count} 个条目按 item_id 哈希回退（未匹配 group_ranges 或规则配置前摄入），"
                "未消除近帧泄漏风险；编号分段也不等于逐帧视频分组，需抽查。"
            )
        else:
            leakage_risk = False
            leakage_note = "按配置的 split.group_ranges 分组切分；编号分段不等于逐帧视频分组，仍需抽查。"
        split_policy = {
            "configured_basis": "group_ranges" if cfg.split.group_ranges else "file_hash",
            "group_ranges": [r.model_dump(mode="json") for r in cfg.split.group_ranges],
            "id_regex": cfg.split.id_regex,
            "val_ratio": cfg.split.val_ratio,
            "seed": cfg.split.seed,
            "basis_counts": basis_counts,
            "leakage_risk": leakage_risk,
            "leakage_note": leakage_note,
        }
        excluded = {
            "by_status": {k: v for k, v in sorted(status_counts.items()) if k != "accepted" and v > 0},
            "accepted_total": int(status_counts.get("accepted", 0)),
            "accepted_revision_mismatch": int(accepted_mismatch),
            "accepted_empty_excluded": int(empty_excluded),
            "exported": len(selected),
        }
        manifest = {
            "export_id": export_id,
            "created_at": utc_iso(),
            "contract_version": CONTRACT_VERSION,
            "upstream": {"repo": UPSTREAM_REPO, "commit": UPSTREAM_COMMIT},
            "guideline_version": cfg.guideline_version,
            "db_snapshot": snapshot,
            "split_policy": split_policy,
            "include_empty": bool(include_empty),
            "counts": {
                "exported_total": len(selected),
                "train": len(train_sel),
                "val": len(val_sel),
                "objects_total": objects_total,
                "empty_exported": empty_exported,
                "small_objects": small_objects,
                "class_counts": class_counts,
                "excluded": excluded,
            },
            "flags_counts": flags_counts,
            "resolution_histogram": resolution_histogram,
            "aspect_ratio_histogram": aspect_histogram,
            "files": files,
            "items": manifest_items,
            "statistics": statistics(project),
        }
        (tmp_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")

        validation = validate_export(tmp_dir, allow_empty=include_empty)
        if not validation["ok"]:
            raise AppError(
                "EXPORT_INVALID", "export failed independent validation", {"errors": validation["errors"], "error_count": validation["error_count"]},
                fix="按 details.errors 修复数据后重新导出到新的 export_id",
            )
        tmp_dir.rename(final_dir)
    except BaseException:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise

    conn = project.db()
    try:
        with transaction(conn):
            conn.execute(
                "INSERT INTO exports(export_id, rel_path, created_at, contract_version, guideline_version, total, train_count, val_count, manifest_json) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (export_id, f"exports/{export_id}", manifest["created_at"], CONTRACT_VERSION, cfg.guideline_version,
                 len(selected), len(train_sel), len(val_sel), json.dumps(manifest, ensure_ascii=False)),
            )
            record_event(conn, "exported", payload={"export_id": export_id, "total": len(selected), "train": len(train_sel), "val": len(val_sel)})
    finally:
        conn.close()

    return {
        "ok": True,
        "export_id": export_id,
        "path": str(final_dir),
        "rel_path": f"exports/{export_id}",
        "counts": manifest["counts"],
        "flags_counts": flags_counts,
        "split_policy": split_policy,
        "validation": validation,
        "manifest_files": len(files),
    }
