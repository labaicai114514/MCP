from __future__ import annotations

import hashlib
import io
import json
import re
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any, Iterator, Sequence
from uuid import uuid4

from PIL import Image, ImageOps, UnidentifiedImageError

from .config import ImageLimits, ProjectConfig
from .errors import AppError
from .project import Project, record_event, transaction, utc_iso

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".bmp", ".webp", ".tif", ".tiff"}
JPEG_SAVE_KW = {"format": "JPEG", "quality": 95, "subsampling": 0, "optimize": False}
RANGE_RE = re.compile(r"(\d+)\s*[-–—~至到]\s*(\d+)\s*([^\r\n]*?)(?=\s*\d+\s*[-–—~至到]\s*\d+|\s*$)")


class _Rejected(Exception):
    def __init__(self, reason: str, detail: str = ""):
        self.reason = reason
        self.detail = detail
        super().__init__(f"{reason}: {detail}")


def image_flags(width: int, height: int) -> list[str]:
    flags: list[str] = []
    long_side, short_side = max(width, height), min(width, height)
    if long_side < 480 or short_side < 240:
        flags.append("LOW_RES")
    if width * height > 9_000_000:
        flags.append("HIGH_RES")
    if short_side > 0 and long_side / short_side > 4.0:
        flags.append("EXTREME_ASPECT")
    return flags


def split_for_group(config: ProjectConfig, group_key: str) -> str:
    digest = hashlib.sha256(f"{config.split.seed}:{group_key}".encode("utf-8")).hexdigest()
    bucket = int(digest[:8], 16) / float(0xFFFFFFFF)
    return "val" if bucket < config.split.val_ratio else "train"


def _group_for_item(config: ProjectConfig, original_name: str, item_id: str) -> tuple[str, str, bool]:
    if config.split.group_ranges:
        stem = Path(original_name).stem
        match = re.search(config.split.id_regex, stem)
        if match:
            try:
                number = int(match.group(1))
            except (IndexError, ValueError):
                number = None
            if number is not None:
                for rng in config.split.group_ranges:
                    if rng.start <= number <= rng.end:
                        return f"range:{rng.group}", "group_ranges", True
        return f"item:{item_id}", "file_hash", False
    return f"item:{item_id}", "file_hash", False


def _decode_text(data: bytes) -> str:
    for enc in ("utf-8-sig", "gb18030"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1", errors="replace")


def suggest_group_ranges(text: str, source: str = "") -> list[dict[str, Any]]:
    hints: list[dict[str, Any]] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        for match in RANGE_RE.finditer(line):
            start, end = int(match.group(1)), int(match.group(2))
            group = match.group(3).strip(" \t:：,，;；|/")[:60] or f"range-{start}-{end}"
            hints.append(
                {
                    "source": source,
                    "line": lineno,
                    "group": group,
                    "start": start,
                    "end": end,
                    "ambiguous": end <= start,
                    "raw": line.strip()[:160],
                }
            )
    return hints


def collect_readme_hints(paths: Sequence[Path]) -> list[dict[str, Any]]:
    hints: list[dict[str, Any]] = []
    for path in paths:
        if path.is_dir():
            for f in sorted(path.rglob("*")):
                if f.is_file() and f.name.lower() == "readme.txt":
                    try:
                        text = _decode_text(f.read_bytes())
                    except OSError:
                        continue
                    rel = f.relative_to(path).as_posix()
                    hints.extend(suggest_group_ranges(text, source=f"{path.name}/{rel}"))
        elif path.suffix.lower() == ".zip":
            try:
                with zipfile.ZipFile(path) as zf:
                    for info in sorted(zf.infolist(), key=lambda i: i.filename):
                        name = PurePosixPath(info.filename.replace("\\", "/")).name.lower()
                        if info.is_dir() or name != "readme.txt" or info.file_size > 2_000_000:
                            continue
                        try:
                            text = _decode_text(zf.read(info))
                        except (OSError, RuntimeError, zipfile.BadZipFile):
                            continue
                        hints.extend(suggest_group_ranges(text, source=f"{path.name}/{info.filename}"))
            except (zipfile.BadZipFile, OSError):
                continue
    return hints


def _iter_files(path: Path, limits: ImageLimits) -> Iterator[dict[str, Any]]:
    source_name = path.name
    if path.is_dir():
        files = sorted((f for f in path.rglob("*") if f.is_file()), key=lambda f: f.relative_to(path).as_posix())
        for f in files:
            rel = f.relative_to(path).as_posix()
            parts = Path(rel).parts
            if any(part.startswith(".") or part == "__MACOSX" for part in parts):
                continue
            if f.suffix.lower() not in IMAGE_EXTS:
                continue
            base = {"source_name": source_name, "member_path": rel, "original_name": f.name}
            try:
                size = f.stat().st_size
                if size > limits.max_source_bytes:
                    yield {**base, "ok": False, "reason": "FILE_TOO_LARGE", "detail": f"{size} bytes"}
                    continue
                data = f.read_bytes()
            except OSError as exc:
                yield {**base, "ok": False, "reason": "READ_ERROR", "detail": str(exc)}
                continue
            yield {**base, "ok": True, "data": data}
        return

    try:
        zf = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError) as exc:
        raise AppError("INPUT_INVALID", f"cannot open zip {path}: {exc}") from exc
    with zf:
        for info in sorted(zf.infolist(), key=lambda i: i.filename):
            if info.is_dir():
                continue
            rel = info.filename.replace("\\", "/")
            parts = PurePosixPath(rel).parts
            if any(part.startswith(".") or part == "__MACOSX" for part in parts):
                continue
            if PurePosixPath(rel).suffix.lower() not in IMAGE_EXTS:
                continue
            base = {"source_name": source_name, "member_path": rel, "original_name": PurePosixPath(rel).name}
            if info.file_size > limits.max_source_bytes:
                yield {**base, "ok": False, "reason": "FILE_TOO_LARGE", "detail": f"{info.file_size} bytes"}
                continue
            try:
                data = zf.read(info)
            except Exception as exc:  # noqa: BLE001 - 坏 zip 条目只记录拒绝原因
                yield {**base, "ok": False, "reason": "READ_ERROR", "detail": str(exc)}
                continue
            yield {**base, "ok": True, "data": data}


def _canonicalize(data: bytes, limits: ImageLimits) -> tuple[bytes, int, int]:
    if len(data) > limits.max_source_bytes:
        raise _Rejected("FILE_TOO_LARGE", f"{len(data)} bytes")
    try:
        img = Image.open(io.BytesIO(data))
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise _Rejected("CORRUPT_IMAGE", str(exc)) from exc
    with img:
        w0, h0 = img.size
        if w0 * h0 > limits.max_image_pixels or max(w0, h0) > limits.max_image_side:
            raise _Rejected("IMAGE_TOO_LARGE", f"{w0}x{h0} exceeds configured limits")
        try:
            img.load()
        except (OSError, ValueError, SyntaxError) as exc:
            raise _Rejected("CORRUPT_IMAGE", str(exc)) from exc
        try:
            orientation = int(img.getexif().get(274, 1) or 1)
        except Exception:  # noqa: BLE001 - 损坏的 EXIF 视为无方向
            orientation = 1
        if (img.format or "").upper() == "JPEG" and orientation == 1 and img.mode == "RGB":
            return data, img.width, img.height
        try:
            upright = ImageOps.exif_transpose(img)
        except Exception as exc:  # noqa: BLE001
            raise _Rejected("CORRUPT_IMAGE", f"exif transpose failed: {exc}") from exc
        if upright.mode in ("RGBA", "LA", "PA") or (upright.mode == "P" and "transparency" in upright.info):
            rgba = upright.convert("RGBA")
            background = Image.new("RGB", rgba.size, (255, 255, 255))
            background.paste(rgba, mask=rgba.getchannel("A"))
            rgb = background
        elif upright.mode != "RGB":
            rgb = upright.convert("RGB")
        else:
            rgb = upright
        buf = io.BytesIO()
        rgb.save(buf, **JPEG_SAVE_KW)
        return buf.getvalue(), rgb.width, rgb.height


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp-{uuid4().hex[:8]}")
    tmp.write_bytes(data)
    tmp.replace(path)


def validate_inputs(inputs: Sequence[str | Path]) -> list[Path]:
    """校验摄入输入：必须存在且为目录或 .zip；cmd_init 在创建项目前复用同一校验。"""
    input_paths = [Path(p) for p in inputs]
    if not input_paths:
        raise AppError("INPUT_INVALID", "no ingest inputs given")
    for p in input_paths:
        if not p.exists():
            raise AppError("INPUT_INVALID", f"input not found: {p}")
        if not (p.is_dir() or (p.is_file() and p.suffix.lower() == ".zip")):
            raise AppError("INPUT_INVALID", f"input must be a directory or .zip: {p}")
    return input_paths


def ingest(project: Project, inputs: Sequence[str | Path]) -> dict[str, Any]:
    input_paths = validate_inputs(inputs)

    cfg = project.config
    hints = collect_readme_hints(input_paths)
    configured_basis = "group_ranges" if cfg.split.group_ranges else "file_hash"
    report: dict[str, Any] = {
        "new_items": 0,
        "duplicate_sources": 0,
        "new_aliases": 0,
        "rejected": [],
        "by_split": {"train": 0, "val": 0},
        "flags": {"LOW_RES": 0, "HIGH_RES": 0, "EXTREME_ASPECT": 0},
        "split_basis": configured_basis,
        "unmatched_files": 0,
        "fallback_items": 0,
        "leakage_risk": True,
        "leakage_note": "",
        "suggested_ranges": hints,
    }
    now = utc_iso()
    conn = project.db()
    try:
        for src in input_paths:
            for entry in _iter_files(src, cfg.limits):
                if not entry["ok"]:
                    report["rejected"].append(
                        {k: entry[k] for k in ("source_name", "member_path", "original_name", "reason", "detail")}
                    )
                    continue
                try:
                    canonical, width, height = _canonicalize(entry["data"], cfg.limits)
                except _Rejected as rej:
                    report["rejected"].append(
                        {
                            "source_name": entry["source_name"],
                            "member_path": entry["member_path"],
                            "original_name": entry["original_name"],
                            "reason": rej.reason,
                            "detail": rej.detail,
                        }
                    )
                    continue
                sha = hashlib.sha256(canonical).hexdigest()
                item_id = sha[:16]
                rel_path = f"images/{item_id}.jpg"
                with transaction(conn):
                    existing = conn.execute("SELECT item_id FROM items WHERE sha256 = ?", (sha,)).fetchone()
                    if existing is not None:
                        cur = conn.execute(
                            "INSERT OR IGNORE INTO item_sources(item_id, source_name, member_path, original_name, created_at) "
                            "VALUES(?, ?, ?, ?, ?)",
                            (existing["item_id"], entry["source_name"], entry["member_path"], entry["original_name"], now),
                        )
                        created, alias_added = False, cur.rowcount > 0
                        created_info = None
                    else:
                        _atomic_write(project.image_path(rel_path), canonical)
                        group_key, basis, matched = _group_for_item(cfg, entry["original_name"], item_id)
                        split = split_for_group(cfg, group_key)
                        flags = image_flags(width, height)
                        conn.execute(
                            "INSERT INTO items(item_id, sha256, rel_path, width, height, split, group_key, split_basis, "
                            "flags_json, status, current_revision, rejection_count, created_at, updated_at) "
                            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', 0, 0, ?, ?)",
                            (
                                item_id, sha, rel_path, width, height, split, group_key, basis,
                                json.dumps(flags, ensure_ascii=False), now, now,
                            ),
                        )
                        conn.execute(
                            "INSERT INTO item_sources(item_id, source_name, member_path, original_name, created_at) "
                            "VALUES(?, ?, ?, ?, ?)",
                            (item_id, entry["source_name"], entry["member_path"], entry["original_name"], now),
                        )
                        record_event(
                            conn, "item_ingested", item_id=item_id,
                            payload={"width": width, "height": height, "split": split, "flags": flags,
                                     "group_key": group_key, "split_basis": basis, "matched": matched},
                        )
                        created, alias_added = True, True
                        created_info = (split, flags, basis, matched)
                if not created:
                    report["duplicate_sources"] += 1
                    if alias_added:
                        report["new_aliases"] += 1
                    continue
                split, flags, basis, matched = created_info
                report["new_items"] += 1
                report["new_aliases"] += 1
                report["by_split"][split] += 1
                for flag in flags:
                    report["flags"][flag] += 1
                if configured_basis == "group_ranges" and (not matched or basis == "file_hash"):
                    report["unmatched_files"] += 1

        fallback_total = conn.execute("SELECT COUNT(*) FROM items WHERE split_basis = 'file_hash'").fetchone()[0]
        report["fallback_items"] = int(fallback_total)
        if fallback_total > 0:
            report["leakage_risk"] = True
            if configured_basis == "group_ranges":
                report["leakage_note"] = (
                    f"分组切分：项目中有 {fallback_total} 个条目按 item_id 哈希回退（未匹配 group_ranges 或规则配置前摄入），"
                    "未消除近帧泄漏风险；补齐规则并对新数据重新摄入后仍需抽查。"
                )
            else:
                report["leakage_note"] = (
                    "文件级切分（按 item_id 哈希）：未消除同场景/近帧跨 train/val 的泄漏风险；"
                    "确认压缩包 readme 编号分段后配置 split.group_ranges 并重新摄入可分组切分。"
                )
        else:
            report["leakage_risk"] = False
            report["leakage_note"] = "按配置的 split.group_ranges 分组切分；编号分段不等于逐帧视频分组，仍需抽查。"
        with transaction(conn):
            record_event(
                conn, "ingest_completed",
                payload={k: report[k] for k in ("new_items", "duplicate_sources", "new_aliases", "by_split", "flags",
                                                "split_basis", "unmatched_files", "fallback_items", "leakage_risk")},
            )
    finally:
        conn.close()
    report["suggested_ranges"] = hints
    return report
