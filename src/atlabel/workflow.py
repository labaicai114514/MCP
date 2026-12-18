from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence
from uuid import uuid4

from .config import ProjectConfig
from .contracts import (
    COLOR_NAMES,
    COLOR_NAMES_ZH,
    CORNER_NAMES,
    DISCARD_REASONS,
    REVIEW_REASONS,
    VEHICLE_NAMES,
    VEHICLE_NAMES_ZH,
    ContractError,
    ResolvedObject,
    format_label_file,
    objects_digest,
    resolve_objects,
    validate_geometry,
)
from .errors import AppError
from .imaging import open_canonical, output_size, region_norm_to_px, region_px_to_norm, render_preview, render_region
from .project import Project, record_event, transaction, utc_iso
from .scan import build_scan_plan

STATUSES = (
    "queued", "in_progress", "pending_review", "rework",
    "in_progress_rework", "accepted", "discarded", "parked",
)
IMAGE_UNUSABLE_SUBREASONS = ("BLURRY", "DUPLICATE", "NO_ARMOR", "NOT_TARGET")

BATCH_VIEW_MAX_REQUESTS = 12
BATCH_PREVIEW_MAX_REQUESTS = 8
BATCH_SUBMIT_MAX_REQUESTS = 8
DEFAULT_BATCH_MAX_IMAGES = 16
DEFAULT_BATCH_MAX_BYTES = 6_000_000
MAX_BATCH_MAX_IMAGES = 64
MAX_BATCH_MAX_BYTES = 64_000_000
MAX_BATCH_REQUEST_BYTES = 2_000_000
_BATCH_RENDER_WORKERS = 4


def _now() -> float:
    return time.time()


def _ms_since(start: float) -> float:
    return round((time.perf_counter() - start) * 1000.0, 3)


def _iso_to_ts(value: str) -> float | None:
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except (TypeError, ValueError):
        return None


def _int_in_range(value: Any, name: str, lo: int, hi: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not (lo <= value <= hi):
        raise AppError(
            "INVALID_ARGUMENT",
            f"{name} must be an integer in [{lo}, {hi}]",
            {name: value},
            fix=f"use {name} between {lo} and {hi}",
        )
    return value


def _check_request_bytes(payload: Any, max_bytes: int = MAX_BATCH_REQUEST_BYTES) -> None:
    size = len(json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8"))
    if size > max_bytes:
        raise AppError(
            "BUDGET_EXCEEDED",
            "batch request body is too large",
            {"request_bytes": size, "max_request_bytes": max_bytes},
            fix="把批量请求拆成更小的批次",
        )


def _status_counts(conn: sqlite3.Connection) -> dict[str, int]:
    counts = {s: 0 for s in STATUSES}
    for row in conn.execute("SELECT status, COUNT(*) AS n FROM items GROUP BY status"):
        counts[row["status"]] = int(row["n"])
    return counts


def _item_or_404(conn: sqlite3.Connection, item_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM items WHERE item_id = ?", (item_id,)).fetchone()
    if row is None:
        raise AppError("NOT_FOUND", f"item {item_id!r} not found")
    return row


def _claim_row(conn: sqlite3.Connection, item_id: str, claim_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM claims WHERE claim_id = ?", (claim_id,)).fetchone()
    if row is None or row["item_id"] != item_id:
        raise AppError(
            "CLAIM_LOST",
            f"claim {claim_id!r} is unknown for item {item_id!r}; call claim_items again",
            {"item_id": item_id, "claim_id": claim_id},
        )
    return row


def _expire_leases(conn: sqlite3.Connection, now: float) -> int:
    rows = conn.execute(
        "SELECT * FROM claims WHERE status = 'active' AND lease_expires_at <= ?", (now,)
    ).fetchall()
    expired = 0
    for claim in rows:
        cur = conn.execute(
            "UPDATE claims SET status = 'expired', closed_at = ? WHERE claim_id = ? AND status = 'active'",
            (utc_iso(now), claim["claim_id"]),
        )
        if cur.rowcount == 0:
            continue
        item = conn.execute("SELECT status FROM items WHERE item_id = ?", (claim["item_id"],)).fetchone()
        new_status = None
        if item is not None:
            if claim["task_type"] == "first" and item["status"] == "in_progress":
                new_status = "queued"
            elif claim["task_type"] == "rework" and item["status"] == "in_progress_rework":
                new_status = "rework"
        if new_status:
            conn.execute(
                "UPDATE items SET status = ?, updated_at = ? WHERE item_id = ?",
                (new_status, utc_iso(now), claim["item_id"]),
            )
        record_event(
            conn, "lease_expired", item_id=claim["item_id"], claim_id=claim["claim_id"],
            payload={"task_type": claim["task_type"], "returned_to": new_status}, ts=now,
        )
        expired += 1
    return expired


def _require_claim(conn: sqlite3.Connection, item_id: str, claim_id: str, now: float) -> sqlite3.Row:
    claim = _claim_row(conn, item_id, claim_id)
    if claim["status"] == "expired":
        raise AppError(
            "LEASE_EXPIRED",
            f"claim {claim_id!r} lease expired; call claim_items again",
            {"item_id": item_id, "claim_id": claim_id},
        )
    if claim["status"] != "active":
        raise AppError(
            "CLAIM_LOST",
            f"claim {claim_id!r} is closed ({claim['status']})",
            {"item_id": item_id, "claim_id": claim_id, "claim_status": claim["status"]},
        )
    if claim["lease_expires_at"] <= now:
        raise AppError(
            "LEASE_EXPIRED",
            f"claim {claim_id!r} lease expired; call claim_items again",
            {"item_id": item_id, "claim_id": claim_id},
        )
    return claim


def _claim_views(conn: sqlite3.Connection, claim_id: str, item_id: str | None = None) -> list[dict[str, Any]]:
    sql = "SELECT * FROM views WHERE claim_id = ?"
    args: list[Any] = [claim_id]
    if item_id is not None:
        sql += " AND item_id = ?"
        args.append(item_id)
    sql += " ORDER BY rowid"
    out: list[dict[str, Any]] = []
    for r in conn.execute(sql, args).fetchall():
        out.append(
            {
                "view_id": r["view_id"],
                "item_id": r["item_id"],
                "claim_id": r["claim_id"],
                "region": json.loads(r["region_norm_json"]),
                "region_px": json.loads(r["region_px_json"]),
                "out_width": r["out_width"],
                "out_height": r["out_height"],
                "scale": r["scale"],
                "is_full": bool(r["is_full"]),
                "grid": bool(r["grid"]),
                "max_side": r["max_side"],
                "created_at": r["created_at"],
            }
        )
    return out


def _coverage(conn: sqlite3.Connection, item_id: str, claim_id: str, width: int, height: int, project: Project) -> dict[str, Any]:
    cfg = project.config
    plan = build_scan_plan(width, height, cfg)
    views = _claim_views(conn, claim_id, item_id)
    # 每个原图像素区域记录本 claim 历次视图中最大的实际输出长边；低清请求不覆盖高质量记录。
    best: dict[tuple[int, int, int, int], int] = {}
    for v in views:
        key = tuple(int(x) for x in v["region_px"])
        actual = max(int(v["out_width"]), int(v["out_height"]))
        if actual > best.get(key, 0):
            best[key] = actual
    full_px = (0, 0, width, height)
    full_required = min(max(width, height), cfg.view_default_max_side)
    tile_target = plan.preset.return_long_side
    tile_by_px = {tuple(int(x) for x in t.px_region): t for t in plan.tiles}
    full_tile = tile_by_px.get(full_px)
    full_threshold = max(full_required, min(max(width, height), tile_target)) if full_tile is not None else full_required
    full_actual = best.get(full_px, 0)
    full_viewed = full_actual >= full_threshold
    tiles_covered: list[int] = []
    tiles_missing: list[int] = []
    missing_tiles: list[dict[str, Any]] = []
    low_resolution_views: list[dict[str, Any]] = []
    for t in plan.tiles:
        key = tuple(int(x) for x in t.px_region)
        native = max(key[2] - key[0], key[3] - key[1])
        # 阈值不超过区域原生长边，避免为了“达标”做无信息上采样；预设 return_long_side 是目标清晰度上限。
        required = min(tile_target, native)
        if key == full_px:
            required = max(required, full_required)
        actual = best.get(key, 0)
        if actual >= required:
            tiles_covered.append(t.index)
            continue
        tiles_missing.append(t.index)
        missing_tiles.append({"index": t.index, "label": t.label, "region": t.region, "px_region": t.px_region})
        if actual > 0:
            low_resolution_views.append({
                "tile_index": t.index,
                "is_full": key == full_px,
                "label": t.label,
                "region": region_px_to_norm(list(key), width, height),
                "px_region": list(key),
                "actual_long_side": actual,
                "required_long_side": required,
                "retry_max_side": min(cfg.view_max_side, max(required, cfg.view_min_side)),
            })
    if full_tile is None and 0 < full_actual < full_threshold:
        low_resolution_views.append({
            "tile_index": None,
            "is_full": True,
            "label": "full",
            "region": [0.0, 0.0, 1.0, 1.0],
            "px_region": [0, 0, width, height],
            "actual_long_side": full_actual,
            "required_long_side": full_threshold,
            "retry_max_side": min(cfg.view_max_side, max(full_threshold, cfg.view_min_side)),
        })
    low_resolution_views.sort(key=lambda e: (-1 if e["tile_index"] is None else e["tile_index"]))
    return {
        "full_viewed": full_viewed,
        "full_required_long_side": full_threshold,
        "tiles_total": plan.tile_count,
        "tiles_covered": tiles_covered,
        "tiles_missing": tiles_missing,
        "missing_tiles": missing_tiles,
        "low_resolution_views": low_resolution_views,
        "coverage_complete": full_viewed and not tiles_missing,
    }


def _reviews_for_item(conn: sqlite3.Connection, item_id: str) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM reviews WHERE item_id = ? ORDER BY id", (item_id,)).fetchall()
    return [
        {
            "id": r["id"],
            "item_id": r["item_id"],
            "revision_no": r["revision_no"],
            "revision_hash": r["revision_hash"],
            "decision": r["decision"],
            "reason_code": r["reason_code"],
            "sub_reasons": json.loads(r["sub_reasons_json"]),
            "note": r["note"],
            "reviewer": r["reviewer"],
            "created_at": r["created_at"],
        }
        for r in rows
    ]


def _revision_dict(row: sqlite3.Row) -> dict[str, Any]:
    objects = json.loads(row["objects_json"])
    return {
        "revision_no": row["revision_no"],
        "object_count": len(objects),
        "objects": objects,
        "objects_digest": row["objects_digest"],
        "warnings": json.loads(row["warnings_json"]),
        "notes": row["notes"],
        "guideline_version": row["guideline_version"],
        "parent_revision": row["parent_revision"],
        "content_hash": row["content_hash"],
        "actor": row["actor"],
        "model": row["model"],
        "run_id": row["run_id"],
        "created_at": row["created_at"],
    }


def _claim_payload(conn: sqlite3.Connection, item: sqlite3.Row, claim: sqlite3.Row, guideline_version: str) -> dict[str, Any]:
    reviews = _reviews_for_item(conn, item["item_id"])
    rejections = [r for r in reviews if r["decision"] == "rejected"]
    active_revision = None
    if item["current_revision"] > 0:
        rev = conn.execute(
            "SELECT * FROM revisions WHERE item_id = ? AND revision_no = ?",
            (item["item_id"], item["current_revision"]),
        ).fetchone()
        if rev is not None:
            active_revision = _revision_dict(rev)
    return {
        "claim_id": claim["claim_id"],
        "item_id": item["item_id"],
        "task_type": claim["task_type"],
        "status": item["status"],
        "width": item["width"],
        "height": item["height"],
        "flags": json.loads(item["flags_json"]),
        "split": item["split"],
        "current_revision": item["current_revision"],
        "rejection_count": item["rejection_count"],
        "lease_expires_at": claim["lease_expires_at"],
        "lease_expires_at_iso": utc_iso(claim["lease_expires_at"]),
        "active_revision": active_revision,
        "rejections": rejections,
        "last_rejection": rejections[-1] if rejections else None,
        "guideline_version": guideline_version,
    }


def project_status(project: Project) -> dict[str, Any]:
    conn = project.db()
    try:
        now = _now()
        counts = _status_counts(conn)
        active = conn.execute(
            "SELECT COUNT(*) FROM claims WHERE status = 'active' AND lease_expires_at > ?", (now,)
        ).fetchone()[0]
        stale = conn.execute(
            "SELECT COUNT(*) FROM claims WHERE status = 'active' AND lease_expires_at <= ?", (now,)
        ).fetchone()[0]
        items_total = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
        last_export = conn.execute(
            "SELECT export_id, created_at FROM exports ORDER BY created_at DESC, export_id DESC LIMIT 1"
        ).fetchone()
    finally:
        conn.close()
    cfg = project.config
    return {
        "ok": True,
        "project": cfg.name,
        "contract_version": cfg.contract_version,
        "guideline_version": cfg.guideline_version,
        "items_total": items_total,
        "counts": counts,
        "claimable": {"first": counts["queued"], "rework": counts["rework"]},
        "active_claims": int(active),
        "stale_claims": int(stale),
        "rework_limit": cfg.rework_limit,
        "view": {"min_side": cfg.view_min_side, "default_max_side": cfg.view_default_max_side, "max_side": cfg.view_max_side},
        "small_object": {"px": cfg.small_object_px, "min_view_px": cfg.small_object_min_view_px, "margin": cfg.small_object_margin},
        "scan": cfg.scan.model_dump(mode="json"),
        "last_export": dict(last_export) if last_export else None,
        "next_step": "认领任务用 claim_items；每条按 全图→全部分块→局部放大→预览→提交 完成；没有可认领任务时停止。",
    }


def _validate_claim_args(kind: str, limit: int, lease_seconds: int | None, default_lease: int) -> int:
    if kind not in ("auto", "first", "rework"):
        raise AppError("INVALID_ARGUMENT", "kind must be one of auto, first, rework", {"kind": kind})
    if not isinstance(limit, int) or isinstance(limit, bool) or not (1 <= limit <= 4):
        raise AppError("INVALID_ARGUMENT", "limit must be an integer in [1, 4]", {"limit": limit})
    lease = default_lease if lease_seconds is None else lease_seconds
    if not isinstance(lease, int) or isinstance(lease, bool) or not (1 <= lease <= 86400):
        raise AppError("INVALID_ARGUMENT", "lease_seconds must be an integer in [1, 86400]", {"lease_seconds": lease_seconds})
    return lease


def _select_claimable(conn: sqlite3.Connection, kind: str, limit: int) -> list[tuple[str, sqlite3.Row]]:
    tasks: list[tuple[str, sqlite3.Row]] = []
    if kind in ("auto", "rework"):
        rows = conn.execute(
            "SELECT * FROM items WHERE status = 'rework' ORDER BY updated_at ASC, item_id ASC LIMIT ?", (limit,)
        ).fetchall()
        tasks.extend(("rework", r) for r in rows)
    if kind in ("auto", "first") and len(tasks) < limit:
        rows = conn.execute(
            "SELECT * FROM items WHERE status = 'queued' ORDER BY updated_at ASC, item_id ASC LIMIT ?",
            (limit - len(tasks),),
        ).fetchall()
        tasks.extend(("first", r) for r in rows)
    return tasks


def _create_claims(
    conn: sqlite3.Connection,
    project: Project,
    tasks: Sequence[tuple[str, sqlite3.Row]],
    lease: int,
    actor: str | None,
    model: str | None,
    run_id: str | None,
    now: float,
    batch_id: str | None = None,
) -> list[dict[str, Any]]:
    claims: list[dict[str, Any]] = []
    started = time.perf_counter()
    for task_type, item in tasks:
        claim_id = uuid4().hex
        new_status = "in_progress" if task_type == "first" else "in_progress_rework"
        conn.execute(
            "UPDATE items SET status = ?, updated_at = ? WHERE item_id = ?",
            (new_status, utc_iso(now), item["item_id"]),
        )
        conn.execute(
            "INSERT INTO claims(claim_id, item_id, task_type, actor, model, run_id, lease_seconds, "
            "lease_expires_at, status, created_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?, 'active', ?)",
            (claim_id, item["item_id"], task_type, actor, model, run_id, lease, now + lease, utc_iso(now)),
        )
        claim = conn.execute("SELECT * FROM claims WHERE claim_id = ?", (claim_id,)).fetchone()
        fresh_item = conn.execute("SELECT * FROM items WHERE item_id = ?", (item["item_id"],)).fetchone()
        event_payload: dict[str, Any] = {
            "task_type": task_type, "actor": actor, "model": model, "run_id": run_id,
            "lease_seconds": lease, "claim_ms": _ms_since(started),
        }
        if batch_id is not None:
            event_payload["batch_id"] = batch_id
        record_event(
            conn, "claimed", item_id=item["item_id"], claim_id=claim_id,
            payload=event_payload, ts=now,
        )
        claims.append(_claim_payload(conn, fresh_item, claim, project.config.guideline_version))
    return claims


def claim_items(
    project: Project,
    kind: str = "auto",
    limit: int = 1,
    lease_seconds: int | None = None,
    actor: str | None = None,
    model: str | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    lease = _validate_claim_args(kind, limit, lease_seconds, project.config.lease_seconds)
    conn = project.db()
    try:
        with transaction(conn):
            now = _now()
            _expire_leases(conn, now)
            tasks = _select_claimable(conn, kind, limit)
            claims = _create_claims(conn, project, tasks, lease, actor, model, run_id, now)
            counts = _status_counts(conn)
        payload: dict[str, Any] = {
            "ok": True,
            "claims": claims,
            "queue": counts,
            "guideline_version": project.config.guideline_version,
        }
        if claims:
            payload["next_step"] = (
                "先读取 atlabel://guideline 与 atlabel://schema；对每条任务调用 scan_plan(item_id)，"
                "再按 全图 view_image → 全部分块 view_image → 候选局部放大 → preview_annotation → submit_annotation 执行。"
                "多图可用 get_annotation_batch 一次领取并取图；preview 只在最终检查时调用。"
            )
        else:
            payload["next_step"] = "当前没有可认领任务。停止，或等待人工复核后再调用 claim_items。"
        return payload
    finally:
        conn.close()


def get_item(project: Project, item_id: str) -> dict[str, Any]:
    conn = project.db()
    try:
        item = _item_or_404(conn, item_id)
        sources = [
            dict(r) for r in conn.execute(
                "SELECT source_name, member_path, original_name, created_at FROM item_sources WHERE item_id = ? ORDER BY id",
                (item_id,),
            ).fetchall()
        ]
        revisions = [
            _revision_dict(r)
            for r in conn.execute("SELECT * FROM revisions WHERE item_id = ? ORDER BY revision_no", (item_id,)).fetchall()
        ]
        active_revision = next((r for r in revisions if r["revision_no"] == item["current_revision"]), None)
        revisions_summary = [{k: v for k, v in r.items() if k != "objects"} for r in revisions]
        reviews = _reviews_for_item(conn, item_id)
        claims = [
            {
                "claim_id": c["claim_id"],
                "task_type": c["task_type"],
                "status": c["status"],
                "actor": c["actor"],
                "model": c["model"],
                "run_id": c["run_id"],
                "lease_expires_at_iso": utc_iso(c["lease_expires_at"]),
                "created_at": c["created_at"],
                "closed_at": c["closed_at"],
            }
            for c in conn.execute("SELECT * FROM claims WHERE item_id = ? ORDER BY rowid", (item_id,)).fetchall()
        ]
        events = [
            {"id": e["id"], "event_type": e["event_type"], "created_at": e["created_at"], "payload": json.loads(e["payload_json"])}
            for e in conn.execute("SELECT * FROM events WHERE item_id = ? ORDER BY id", (item_id,)).fetchall()
        ]
    finally:
        conn.close()
    item_dict = {
        "item_id": item["item_id"],
        "sha256": item["sha256"],
        "rel_path": item["rel_path"],
        "width": item["width"],
        "height": item["height"],
        "split": item["split"],
        "group_key": item["group_key"],
        "split_basis": item["split_basis"],
        "flags": json.loads(item["flags_json"]),
        "status": item["status"],
        "current_revision": item["current_revision"],
        "accepted_revision": item["accepted_revision"],
        "rejection_count": item["rejection_count"],
        "discard_reason": item["discard_reason"],
        "discard_note": item["discard_note"],
        "created_at": item["created_at"],
        "updated_at": item["updated_at"],
    }
    return {
        "ok": True,
        "item": item_dict,
        "sources": sources,
        "active_revision": active_revision,
        "revisions": revisions_summary,
        "reviews": reviews,
        "claims": claims,
        "events": events,
        "contract_version": project.config.contract_version,
        "guideline_version": project.config.guideline_version,
    }


def _scan_payload_fields(item_id: str, width: int, height: int, flags: list[str], cfg: ProjectConfig) -> dict[str, Any]:
    plan = build_scan_plan(width, height, cfg)
    payload = plan.model_dump(mode="json")
    full_px = (0, 0, width, height)
    full_is_tile = any(tuple(int(x) for x in t.px_region) == full_px for t in plan.tiles)
    full_native_required = min(max(width, height), cfg.view_default_max_side)
    full_required = max(full_native_required, min(max(width, height), plan.preset.return_long_side)) if full_is_tile else full_native_required
    payload.update(
        {
            "ok": True,
            "item_id": item_id,
            "width": width,
            "height": height,
            "flags": flags,
            "required_long_side": {
                "full": full_required,
                "tile_target": plan.preset.return_long_side,
                "tile_rule": "每块实际阈值 = min(tile_target, 该分块原生长边)；全图与分块同区域时取较高值",
            },
            "usage": (
                "先 view_image(region 省略) 看全图；省略 max_side 时取 min(view_default_max_side, 请求区域原生长边)，"
                "不做无信息上采样。再对 tiles 中每个分块以相同 region 调用 view_image，max_side 可用 preset.return_long_side；"
                "每块实际清晰度阈值=min(return_long_side, 该块原生长边)。全图与分块区域相同时，一次足够清晰的请求同时满足两者；"
                "全图不能替代其他分块覆盖；分块由原图宽高动态计算。"
            ),
        }
    )
    return payload


def _scan_plan_payload(item: sqlite3.Row, project: Project) -> dict[str, Any]:
    return _scan_payload_fields(item["item_id"], item["width"], item["height"], json.loads(item["flags_json"]), project.config)


def get_scan_plan(project: Project, item_id: str) -> dict[str, Any]:
    conn = project.db()
    try:
        item = _item_or_404(conn, item_id)
    finally:
        conn.close()
    return _scan_plan_payload(item, project)


def _view_plan(
    project: Project, item: sqlite3.Row, region: Sequence[float] | None, max_side: int | None, grid: bool
) -> dict[str, Any]:
    cfg = project.config
    requested: int | None
    if max_side is None:
        requested = None
    else:
        if not isinstance(max_side, int) or isinstance(max_side, bool) or not (cfg.view_min_side <= max_side <= cfg.view_max_side):
            raise AppError(
                "INVALID_ARGUMENT",
                f"max_side must be an integer in [{cfg.view_min_side}, {cfg.view_max_side}]",
                {"max_side": max_side},
                fix=f"use max_side between {cfg.view_min_side} and {cfg.view_max_side}",
            )
        requested = max_side
    if region is None:
        request_region = [0.0, 0.0, 1.0, 1.0]
    else:
        if isinstance(region, (str, bytes)):
            raise AppError("VIEW_INVALID", "region must be [x0, y0, x1, y1]", {"region": region})
        try:
            request_region = [float(v) for v in region]
        except (TypeError, ValueError) as exc:
            raise AppError("VIEW_INVALID", "region must be [x0, y0, x1, y1]", {"region": region}) from exc
        if len(request_region) != 4 or not all(math.isfinite(v) for v in request_region):
            raise AppError("VIEW_INVALID", "region must contain four finite numbers", {"region": region})
        x0, y0, x1, y1 = request_region
        if not (0.0 <= x0 < x1 <= 1.0 and 0.0 <= y0 < y1 <= 1.0):
            raise AppError(
                "VIEW_INVALID",
                "region must satisfy 0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1 (full-image normalized coordinates)",
                {"region": request_region},
            )
    width, height = item["width"], item["height"]
    px_box = region_norm_to_px(request_region, width, height)
    native_long = max(px_box[2] - px_box[0], px_box[3] - px_box[1])
    # 省略 max_side 时不上采样：取默认上限与请求区域原生长边的较小值；显式 max_side 仍可放大。
    side = requested if requested is not None else max(1, min(cfg.view_default_max_side, native_long))
    region_norm = region_px_to_norm(px_box, width, height)
    return {
        "region_norm": region_norm,
        "px_box": px_box,
        "side": side,
        "requested_max_side": requested,
        "grid": bool(grid),
        "is_full": px_box == [0, 0, width, height],
        "width": width,
        "height": height,
        "native_long": native_long,
    }


def _render_view_file(path: Any, px_box: Sequence[int], side: int, grid: bool) -> tuple[Any, float]:
    img = open_canonical(path)
    started = time.perf_counter()
    rendered = render_region(img, px_box, side, grid=grid)
    return rendered, _ms_since(started)


def _insert_view(
    conn: sqlite3.Connection,
    project: Project,
    item_id: str,
    claim_id: str,
    plan: dict[str, Any],
    rendered: Any,
    render_ms: float,
    started: float,
) -> dict[str, Any]:
    width, height = plan["width"], plan["height"]
    px_box = plan["px_box"]
    region_norm = plan["region_norm"]
    side = plan["side"]
    is_full = plan["is_full"]
    view_id = uuid4().hex
    image_bytes = len(rendered.data)
    with transaction(conn):
        now = _now()
        _expire_leases(conn, now)
        claim = _require_claim(conn, item_id, claim_id, now)
        item = _item_or_404(conn, item_id)
        if item["width"] != width or item["height"] != height:  # pragma: no cover - 规范图不可变
            raise AppError("INTERNAL", "item dimensions changed during view rendering")
        scale = rendered.width / (px_box[2] - px_box[0])
        conn.execute(
            "INSERT INTO views(view_id, item_id, claim_id, region_norm_json, region_px_json, out_width, out_height, "
            "scale, is_full, grid, max_side, created_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                view_id, item_id, claim_id, json.dumps(region_norm), json.dumps(px_box),
                rendered.width, rendered.height, scale, int(is_full), int(plan["grid"]), side, utc_iso(now),
            ),
        )
        conn.execute("UPDATE claims SET lease_expires_at = ? WHERE claim_id = ?", (now + claim["lease_seconds"], claim_id))
        total_ms = _ms_since(started)
        record_event(
            conn, "view_created", item_id=item_id, claim_id=claim_id,
            payload={
                "view_id": view_id, "region_px": px_box, "out": [rendered.width, rendered.height],
                "is_full": is_full, "grid": plan["grid"], "max_side": side,
                "requested_max_side": plan["requested_max_side"], "image_bytes": image_bytes,
                "render_ms": render_ms, "total_ms": total_ms,
            },
            ts=now,
        )
        coverage = _coverage(conn, item_id, claim_id, width, height, project)
    return {
        "ok": True,
        "view_id": view_id,
        "item_id": item_id,
        "claim_id": claim_id,
        "region": region_norm,
        "region_px": px_box,
        "out_width": rendered.width,
        "out_height": rendered.height,
        "scale": scale,
        "is_full": is_full,
        "grid": plan["grid"],
        "max_side": side,
        "requested_max_side": plan["requested_max_side"],
        "image_bytes": image_bytes,
        "coverage": coverage,
        "note": (
            "对象带该 view_id 时，角点 x,y 按本返回图的 [0,1] 归一化坐标提交，服务端线性映射回整图；"
            "不带 view_id 时按整图归一化坐标解释。region 始终是整图归一化坐标。"
            "省略 max_side 时不会上采样；放大目标需显式给 max_side，小目标用所需最小 max_side 即可。"
        ),
    }


def view_image(
    project: Project,
    item_id: str,
    claim_id: str,
    region: Sequence[float] | None = None,
    max_side: int | None = None,
    grid: bool = False,
) -> tuple[dict[str, Any], bytes]:
    conn = project.db()
    try:
        item = _item_or_404(conn, item_id)
        _require_claim(conn, item_id, claim_id, _now())
        plan = _view_plan(project, item, region, max_side, grid)
        started = time.perf_counter()
        rendered, render_ms = _render_view_file(project.image_path(item["rel_path"]), plan["px_box"], plan["side"], plan["grid"])
        payload = _insert_view(conn, project, item_id, claim_id, plan, rendered, render_ms, started)
        return payload, rendered.data
    finally:
        conn.close()


def _review_dict(r: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": r["id"],
        "item_id": r["item_id"],
        "revision_no": r["revision_no"],
        "revision_hash": r["revision_hash"],
        "decision": r["decision"],
        "reason_code": r["reason_code"],
        "sub_reasons": json.loads(r["sub_reasons_json"]),
        "note": r["note"],
        "reviewer": r["reviewer"],
        "created_at": r["created_at"],
    }


def _resolve_or_error(
    raw_objects: Sequence[Mapping[str, Any]] | None,
    views: Mapping[str, tuple[float, float, float, float]],
) -> list[ResolvedObject]:
    if raw_objects is None:
        return []
    if not isinstance(raw_objects, (list, tuple)):
        raise AppError("OBJECT_INVALID", "objects must be a list of armor objects", {})
    try:
        return resolve_objects(raw_objects, views)
    except ContractError as exc:
        raise AppError(exc.code, exc.message, exc.details) from exc


def _object_long_px(obj: ResolvedObject, width: int, height: int) -> float:
    return max(obj.w * width, obj.h * height)


def _zoom_status(
    obj: ResolvedObject, width: int, height: int, views: Sequence[dict[str, Any]], config: ProjectConfig
) -> dict[str, Any]:
    long_px = _object_long_px(obj, width, height)
    margin_px = config.small_object_margin * long_px
    x0 = max(0.0, obj.bbox[0] * width - margin_px)
    y0 = max(0.0, obj.bbox[1] * height - margin_px)
    x1 = min(float(width), obj.bbox[2] * width + margin_px)
    y1 = min(float(height), obj.bbox[3] * height + margin_px)
    required = long_px < config.small_object_px
    # min_region 会按整数像素取整后再渲染；建议 max_side 必须按取整后的区域计算，否则可能差 1px 不过闸。
    raw_region = [x0 / width, y0 / height, x1 / width, y1 / height]
    px_box = region_norm_to_px(raw_region, width, height)
    min_region = region_px_to_norm(px_box, width, height)
    region_long_px = float(max(px_box[2] - px_box[0], px_box[3] - px_box[1]))
    if long_px > 0:
        needed_side = config.small_object_min_view_px * region_long_px / long_px
        suggested = int(math.ceil(needed_side - 1e-9))
    else:
        suggested = config.view_max_side
    suggested = min(config.view_max_side, max(config.view_min_side, suggested))
    info: dict[str, Any] = {
        "object_long_px": round(long_px, 3),
        "required": required,
        "ok": True,
        "min_view_px": config.small_object_min_view_px,
        "min_region": min_region,
        "min_region_px": px_box,
        "min_region_long_px": round(region_long_px, 3),
        "suggested_max_side": suggested,
        "best_view_long_px": 0.0,
        "qualifying_view_ids": [],
    }
    if not required:
        return info
    tol = 1.0  # 区域按整数像素请求，允许 1px 取整误差
    qualifying: list[str] = []
    best = 0.0
    for v in views:
        vx0, vy0, vx1, vy1 = v["region_px"]
        if not (vx0 <= x0 + tol and vy0 <= y0 + tol and vx1 >= x1 - tol and vy1 >= y1 - tol):
            continue
        sx = v["out_width"] / float(vx1 - vx0)
        sy = v["out_height"] / float(vy1 - vy0)
        view_long = max(obj.w * width * sx, obj.h * height * sy)
        best = max(best, view_long)
        if view_long >= config.small_object_min_view_px - 1e-6:
            qualifying.append(v["view_id"])
    info["best_view_long_px"] = round(best, 3)
    info["qualifying_view_ids"] = qualifying
    info["ok"] = bool(qualifying)
    return info


def _zoom_report(
    objects: Sequence[ResolvedObject], width: int, height: int,
    views: Sequence[dict[str, Any]], config: ProjectConfig,
) -> list[dict[str, Any]]:
    report = []
    for idx, obj in enumerate(objects):
        info = _zoom_status(obj, width, height, views, config)
        info["object_index"] = idx
        report.append(info)
    return report


def _preview_gate(conn: sqlite3.Connection, claim_id: str, digest: str) -> tuple[bool, dict[str, Any]]:
    row = conn.execute("SELECT * FROM previews WHERE claim_id = ? ORDER BY id DESC LIMIT 1", (claim_id,)).fetchone()
    if row is None:
        return False, {"reason": "NO_PREVIEW", "preview_digest": None, "ok": False}
    info = {
        "reason": None,
        "preview_digest": row["objects_digest"],
        "ok": bool(row["ok"]),
        "created_at": row["created_at"],
        "last_preview_errors": json.loads(row["result_json"]).get("errors", []),
    }
    if not row["ok"]:
        info["reason"] = "LAST_PREVIEW_HAD_ERRORS"
        return False, info
    if row["objects_digest"] != digest:
        info["reason"] = "OBJECTS_CHANGED_SINCE_PREVIEW"
        return False, info
    return True, info


def _request_digest(item_id: str, claim_id: str, expected_revision: int, objects: Any, notes: str | None) -> str:
    payload = {
        "item_id": item_id,
        "claim_id": claim_id,
        "expected_revision": expected_revision,
        "objects": objects,
        "notes": notes,
    }
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _validate_geometry(resolved: Sequence[ResolvedObject], width: int, height: int, cfg: ProjectConfig):
    return validate_geometry(
        resolved, width, height,
        corner_min_vector_px=cfg.corner_order_min_vector_px,
        corner_axis_min_cos=cfg.corner_order_axis_min_cos,
        edge_pairing_suspect_ratio=cfg.edge_pairing_suspect_ratio,
    )


def preview_annotation(
    project: Project,
    item_id: str,
    claim_id: str,
    objects: Sequence[Mapping[str, Any]] | None,
    include_image: bool = True,
) -> tuple[dict[str, Any], bytes | None]:
    if not isinstance(include_image, bool):
        raise AppError("INVALID_ARGUMENT", "include_image must be a boolean", {"include_image": include_image})
    cfg = project.config
    started = time.perf_counter()
    conn = project.db()
    try:
        item = _item_or_404(conn, item_id)
        _require_claim(conn, item_id, claim_id, _now())
        width, height = item["width"], item["height"]
        views = _claim_views(conn, claim_id, item_id)
        view_map = {v["view_id"]: tuple(v["region"]) for v in views}
        resolved = _resolve_or_error(objects, view_map)
        errors, warnings = _validate_geometry(resolved, width, height, cfg)
        digest = objects_digest(resolved)
        zoom = _zoom_report(resolved, width, height, views, cfg)
        small_failures = [z for z in zoom if z["required"] and not z["ok"]]
        render_side = min(cfg.view_default_max_side, max(width, height))
        out_w, out_h = output_size(width, height, render_side)
        rendered_data: bytes | None = None
        image_bytes = 0
        render_ms = 0.0
        if include_image:
            img = open_canonical(project.image_path(item["rel_path"]))
            render_started = time.perf_counter()
            rendered = render_preview(img, resolved, render_side, width, height)
            render_ms = _ms_since(render_started)
            rendered_data = rendered.data
            image_bytes = len(rendered_data)
            out_w, out_h = rendered.width, rendered.height
        ok = not errors
        obj_dump = [o.model_dump(mode="json") for o in resolved]
        result_meta = {"objects_digest": digest, "errors": errors, "warnings": warnings, "include_image": include_image}
        with transaction(conn):
            now = _now()
            _expire_leases(conn, now)
            claim = _require_claim(conn, item_id, claim_id, now)
            conn.execute(
                "INSERT INTO previews(item_id, claim_id, objects_json, objects_digest, ok, result_json, created_at) "
                "VALUES(?, ?, ?, ?, ?, ?, ?)",
                (item_id, claim_id, json.dumps(obj_dump, ensure_ascii=False), digest, int(ok),
                 json.dumps(result_meta, ensure_ascii=False), utc_iso(now)),
            )
            conn.execute("UPDATE claims SET lease_expires_at = ? WHERE claim_id = ?", (now + claim["lease_seconds"], claim_id))
            record_event(
                conn, "preview_rendered", item_id=item_id, claim_id=claim_id,
                payload={
                    "objects_digest": digest, "ok": ok, "errors": len(errors), "warnings": len(warnings),
                    "include_image": include_image, "image_bytes": image_bytes, "render_ms": render_ms,
                    "total_ms": _ms_since(started), "out": [out_w, out_h],
                },
                ts=now,
            )
            coverage = _coverage(conn, item_id, claim_id, width, height, project)
        can_submit = ok and coverage["coverage_complete"] and not small_failures
        payload = {
            "ok": True,
            "item_id": item_id,
            "claim_id": claim_id,
            "preview_digest": digest,
            "objects_digest": digest,
            "objects": obj_dump,
            "pixel_size": [width, height],
            "out_width": out_w,
            "out_height": out_h,
            "image_included": include_image,
            "image_bytes": image_bytes,
            "errors": errors,
            "warnings": warnings,
            "evidence": {
                "full_viewed": coverage["full_viewed"],
                "full_required_long_side": coverage["full_required_long_side"],
                "coverage_complete": coverage["coverage_complete"],
                "tiles_missing": coverage["tiles_missing"],
                "low_resolution_views": coverage["low_resolution_views"],
                "small_objects_ok": not small_failures,
                "insufficient_zoom": small_failures,
                "preview_ok": ok,
                "can_submit": can_submit,
            },
            "can_submit": can_submit,
            "note": (
                "整图坐标叠加预览（长边封顶为 min(view_default_max_side, 原图长边)）：核对对象编号、颜色/车型文字、"
                "LT/LB/RB/RT 与框。create/预览只在最终检查时调用；提交对象必须与 preview_digest 一致，改动任何对象后重新预览。"
                "若只需摘要可传 include_image=false。"
            ),
        }
        return payload, rendered_data
    finally:
        conn.close()


def submit_annotation(
    project: Project,
    item_id: str,
    claim_id: str,
    expected_revision: int,
    submission_id: str,
    objects: Sequence[Mapping[str, Any]] | None,
    notes: str | None = None,
) -> dict[str, Any]:
    cfg = project.config
    started = time.perf_counter()
    if not isinstance(submission_id, str) or not (1 <= len(submission_id) <= 128):
        raise AppError("INVALID_ARGUMENT", "submission_id must be a non-empty string of at most 128 chars", {"submission_id": submission_id}, fix="use a fresh unique submission_id per submit attempt")
    if not isinstance(expected_revision, int) or isinstance(expected_revision, bool) or expected_revision < 0:
        raise AppError("INVALID_ARGUMENT", "expected_revision must be a non-negative integer", {"expected_revision": expected_revision}, fix="use item.current_revision (0 for the first submission)")
    if notes is not None and not isinstance(notes, str):
        raise AppError("INVALID_ARGUMENT", "notes must be a string or null", {})
    if notes is not None and len(notes) > 4000:
        raise AppError("INVALID_ARGUMENT", "notes must be at most 4000 chars", {})
    raw = [] if objects is None else objects
    if not isinstance(raw, (list, tuple)):
        raise AppError("OBJECT_INVALID", "objects must be a list of armor objects", {})
    request_digest = _request_digest(item_id, claim_id, expected_revision, raw, notes)
    conn = project.db()
    try:
        with transaction(conn):
            existing = conn.execute("SELECT * FROM submissions WHERE submission_id = ?", (submission_id,)).fetchone()
            if existing is not None:
                if existing["claim_id"] == claim_id and existing["request_digest"] == request_digest:
                    return json.loads(existing["response_json"])
                raise AppError(
                    "SUBMISSION_CONFLICT",
                    f"submission_id {submission_id!r} was already used for different content",
                    {"submission_id": submission_id},
                )
            now = _now()
            _expire_leases(conn, now)
            item = _item_or_404(conn, item_id)
            claim = _require_claim(conn, item_id, claim_id, now)
            expected_status = "in_progress" if claim["task_type"] == "first" else "in_progress_rework"
            if item["status"] != expected_status:
                raise AppError(
                    "CLAIM_LOST",
                    f"item {item_id!r} status {item['status']!r} no longer matches claim task {claim['task_type']!r}",
                    {"item_id": item_id, "status": item["status"], "task_type": claim["task_type"]},
                )
            if expected_revision != item["current_revision"]:
                raise AppError(
                    "STALE_REVISION",
                    f"expected_revision {expected_revision} != current_revision {item['current_revision']}",
                    {"expected_revision": expected_revision, "current_revision": item["current_revision"]},
                )
            views = _claim_views(conn, claim_id, item_id)
            view_map = {v["view_id"]: tuple(v["region"]) for v in views}
            resolved = _resolve_or_error(raw, view_map)
            width, height = item["width"], item["height"]
            errors, warnings = _validate_geometry(resolved, width, height, cfg)
            if errors:
                raise AppError("GEOMETRY_INVALID", "annotation geometry validation failed", {"errors": errors})
            coverage = _coverage(conn, item_id, claim_id, width, height, project)
            if not coverage["coverage_complete"]:
                raise AppError(
                    "COVERAGE_INCOMPLETE",
                    "view the full image and every required tile for this claim before submitting",
                    {
                        "full_viewed": coverage["full_viewed"],
                        "tiles_missing": coverage["tiles_missing"],
                        "missing_tiles": coverage["missing_tiles"],
                        "low_resolution_views": coverage["low_resolution_views"],
                    },
                    fix=(
                        "按 details.missing_tiles 补看缺失分块；若 low_resolution_views 非空，"
                        "对其中每个区域用 view_image(region=region, max_side=retry_max_side) 补看（低清视图不计覆盖）"
                    ),
                )
            zoom = _zoom_report(resolved, width, height, views, cfg)
            failures = [z for z in zoom if z["required"] and not z["ok"]]
            if failures:
                margin_pct = int(round(cfg.small_object_margin * 100))
                suggested = max(int(z["suggested_max_side"]) for z in failures)
                raise AppError(
                    "INSUFFICIENT_ZOOM",
                    "small object(s) require a qualifying zoomed view of this claim before submitting",
                    {
                        "objects": failures,
                        "suggested_max_side": suggested,
                        "small_object_px": cfg.small_object_px,
                        "min_view_px": cfg.small_object_min_view_px,
                        "margin": cfg.small_object_margin,
                    },
                    fix=(
                        f"对 details.objects 中每个对象，用 view_image 请求 min_region（或更大并仍满足四边 >= {margin_pct}% 对象长边边距的区域），"
                        f"max_side 用该对象的 suggested_max_side（对象在返回图中长边需 >= {cfg.small_object_min_view_px:g}px；"
                        f"本次最大建议 max_side={suggested}，范围 {cfg.view_min_side}-{cfg.view_max_side}），再用新 view_id 提交角点；"
                        "不要为了读取 min_region 提前调用 preview"
                    ),
                )
            digest = objects_digest(resolved)
            preview_ok, preview_info = _preview_gate(conn, claim_id, digest)
            if not preview_ok:
                raise AppError(
                    "PREVIEW_REQUIRED",
                    "the last successful preview_annotation does not match the objects being submitted",
                    {"preview": preview_info, "submitted_digest": digest},
                    fix="调用 preview_annotation(objects=当前对象) 并确认 errors 为空后再提交",
                )
            revision_no = item["current_revision"] + 1
            obj_dump = [o.model_dump(mode="json") for o in resolved]
            label_text = format_label_file(resolved)
            created = utc_iso(now)
            parent = item["current_revision"] or None
            content_hash = hashlib.sha256(
                json.dumps(
                    {
                        "item_id": item_id,
                        "revision_no": revision_no,
                        "objects_digest": digest,
                        "notes": notes or "",
                        "guideline_version": cfg.guideline_version,
                        "parent_revision": parent,
                    },
                    sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                ).encode("utf-8")
            ).hexdigest()
            conn.execute(
                "INSERT INTO revisions(item_id, revision_no, objects_json, objects_digest, label_text, warnings_json, "
                "notes, guideline_version, parent_revision, content_hash, actor, model, run_id, created_at) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    item_id, revision_no, json.dumps(obj_dump, ensure_ascii=False), digest, label_text,
                    json.dumps(warnings, ensure_ascii=False), notes, cfg.guideline_version, parent, content_hash,
                    claim["actor"], claim["model"], claim["run_id"], created,
                ),
            )
            conn.execute(
                "UPDATE items SET status = 'pending_review', current_revision = ?, updated_at = ? WHERE item_id = ?",
                (revision_no, created, item_id),
            )
            conn.execute(
                "UPDATE claims SET status = 'submitted', closed_at = ? WHERE claim_id = ?", (created, claim_id)
            )
            response = {
                "ok": True,
                "item_id": item_id,
                "claim_id": claim_id,
                "revision_no": revision_no,
                "status": "pending_review",
                "objects_digest": digest,
                "objects": obj_dump,
                "warnings": warnings,
                "label_lines": label_text.splitlines(),
                "revision_hash": content_hash,
                "notes": notes,
                "submitted_at": created,
            }
            conn.execute(
                "INSERT INTO submissions(submission_id, item_id, claim_id, request_digest, response_json, revision_no, created_at) "
                "VALUES(?, ?, ?, ?, ?, ?, ?)",
                (submission_id, item_id, claim_id, request_digest, json.dumps(response, ensure_ascii=False), revision_no, created),
            )
            claim_ts = _iso_to_ts(claim["created_at"])
            record_event(
                conn, "submitted", item_id=item_id, claim_id=claim_id,
                payload={
                    "revision_no": revision_no, "objects_digest": digest, "object_count": len(resolved),
                    "warnings": len(warnings), "submission_id": submission_id,
                    "label_bytes": len(label_text.encode("utf-8")),
                    "total_ms": _ms_since(started),
                    "since_claim_ms": round(max(0.0, (now - claim_ts) * 1000.0), 3) if claim_ts is not None else None,
                },
                ts=now,
            )
            return response
    finally:
        conn.close()


def confirm_discard(
    project: Project, item_id: str, claim_id: str, reason_code: str, note: str | None = None
) -> dict[str, Any]:
    started = time.perf_counter()
    if reason_code not in DISCARD_REASONS:
        raise AppError("INVALID_ARGUMENT", f"reason_code must be one of {list(DISCARD_REASONS)}", {"reason_code": reason_code}, fix="choose one of " + ", ".join(DISCARD_REASONS))
    if note is not None and (not isinstance(note, str) or len(note) > 2000):
        raise AppError("INVALID_ARGUMENT", "note must be a string of at most 2000 chars", {})
    if reason_code == "OTHER" and not (note and note.strip()):
        raise AppError("INVALID_ARGUMENT", "note is required when reason_code is OTHER", {"reason_code": reason_code})
    conn = project.db()
    try:
        with transaction(conn):
            now = _now()
            _expire_leases(conn, now)
            item = _item_or_404(conn, item_id)
            claim = _require_claim(conn, item_id, claim_id, now)
            if claim["task_type"] != "rework" or item["status"] != "in_progress_rework":
                raise AppError(
                    "DISCARD_NOT_ALLOWED",
                    "confirm_discard is only available on a rework claim of an item rejected by a human",
                    {"task_type": claim["task_type"], "status": item["status"]},
                    fix="first-pass items must submit an annotation (objects=[] if empty); discard is decided after human rejection",
                )
            latest = conn.execute(
                "SELECT * FROM reviews WHERE item_id = ? AND decision = 'rejected' ORDER BY id DESC LIMIT 1", (item_id,)
            ).fetchone()
            if latest is None or latest["reason_code"] != "IMAGE_UNUSABLE":
                raise AppError(
                    "DISCARD_NOT_ALLOWED",
                    "latest human rejection does not include IMAGE_UNUSABLE (图片不可用); submit a corrected revision instead",
                    {"latest_rejection": _review_dict(latest) if latest is not None else None},
                    fix="若二次审查新发现图片缺陷，请在 submit_annotation 的 notes 中说明并交回人工按图片不可用重新判定",
                )
            coverage = _coverage(conn, item_id, claim_id, item["width"], item["height"], project)
            if not coverage["coverage_complete"]:
                raise AppError(
                    "COVERAGE_INCOMPLETE",
                    "rework discard requires viewing the full image and every required tile again for this claim",
                    {
                        "full_viewed": coverage["full_viewed"],
                        "tiles_missing": coverage["tiles_missing"],
                        "missing_tiles": coverage["missing_tiles"],
                        "low_resolution_views": coverage["low_resolution_views"],
                    },
                    fix="按 details.missing_tiles 补看缺失分块；若 low_resolution_views 非空，用 retry_max_side 补看后再确认丢弃",
                )
            created = utc_iso(now)
            conn.execute(
                "UPDATE items SET status = 'discarded', discard_reason = ?, discard_note = ?, updated_at = ? WHERE item_id = ?",
                (reason_code, note, created, item_id),
            )
            conn.execute("UPDATE claims SET status = 'discarded', closed_at = ? WHERE claim_id = ?", (created, claim_id))
            record_event(
                conn, "discarded", item_id=item_id, claim_id=claim_id,
                payload={"reason_code": reason_code, "note": note, "latest_review_id": latest["id"], "total_ms": _ms_since(started)}, ts=now,
            )
            return {
                "ok": True,
                "item_id": item_id,
                "claim_id": claim_id,
                "status": "discarded",
                "reason_code": reason_code,
                "note": note,
                "discarded_at": created,
            }
    finally:
        conn.close()


def _next_review_item(conn: sqlite3.Connection) -> str | None:
    row = conn.execute(
        "SELECT item_id FROM items WHERE status = 'pending_review' "
        "ORDER BY (CASE WHEN rejection_count > 0 THEN 0 ELSE 1 END) ASC, updated_at ASC, item_id ASC LIMIT 1"
    ).fetchone()
    return row["item_id"] if row is not None else None


def review_item(
    project: Project,
    item_id: str,
    decision: str,
    reason_code: str | None = None,
    sub_reasons: Sequence[str] | None = None,
    note: str | None = None,
    reviewer: str = "local",
    expected_revision: int | None = None,
) -> dict[str, Any]:
    started = time.perf_counter()
    if decision not in ("accepted", "rejected"):
        raise AppError("INVALID_REVIEW", "decision must be accepted or rejected", {"decision": decision})
    if not isinstance(reviewer, str) or not reviewer.strip():
        raise AppError("INVALID_REVIEW", "reviewer name is required", {"reviewer": reviewer})
    reviewer = reviewer.strip()[:80]
    if note is not None and (not isinstance(note, str) or len(note) > 1000):
        raise AppError("INVALID_REVIEW", "note must be a string of at most 1000 chars", {})
    subs = list(sub_reasons or [])
    if decision == "accepted":
        reason_code = None
        subs = []
    else:
        if reason_code not in REVIEW_REASONS:
            raise AppError(
                "INVALID_REVIEW", f"reason_code must be one of {list(REVIEW_REASONS)}",
                {"reason_code": reason_code}, fix="choose a rejection reason from the guideline",
            )
        for s in subs:
            if s not in IMAGE_UNUSABLE_SUBREASONS:
                raise AppError("INVALID_REVIEW", f"unknown sub_reason {s!r}", {"sub_reasons": subs})
        if subs and reason_code != "IMAGE_UNUSABLE":
            raise AppError("INVALID_REVIEW", "sub_reasons are only allowed with IMAGE_UNUSABLE", {"reason_code": reason_code, "sub_reasons": subs})
        subs = list(dict.fromkeys(subs))
    conn = project.db()
    try:
        with transaction(conn):
            now = _now()
            _expire_leases(conn, now)
            item = _item_or_404(conn, item_id)
            if item["status"] != "pending_review":
                raise AppError(
                    "REVIEW_CONFLICT", f"item is {item['status']!r}, not pending_review; refresh the queue and item",
                    {"item_id": item_id, "status": item["status"]},
                )
            if expected_revision is not None and expected_revision != item["current_revision"]:
                raise AppError(
                    "REVIEW_CONFLICT", "revision changed since the page loaded; refresh and review the latest revision",
                    {"expected_revision": expected_revision, "current_revision": item["current_revision"]},
                )
            rev = conn.execute(
                "SELECT * FROM revisions WHERE item_id = ? AND revision_no = ?", (item_id, item["current_revision"])
            ).fetchone()
            if rev is None:
                raise AppError("INTERNAL", "current revision is missing for pending_review item")
            created = utc_iso(now)
            cur = conn.execute(
                "INSERT INTO reviews(item_id, revision_no, revision_hash, decision, reason_code, sub_reasons_json, "
                "note, reviewer, created_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (item_id, rev["revision_no"], rev["content_hash"], decision, reason_code,
                 json.dumps(subs, ensure_ascii=False), note, reviewer, created),
            )
            review_id = int(cur.lastrowid)
            rejection_count = int(item["rejection_count"])
            if decision == "accepted":
                new_status = "accepted"
                conn.execute(
                    "UPDATE items SET status = 'accepted', accepted_revision = ?, updated_at = ? WHERE item_id = ?",
                    (rev["revision_no"], created, item_id),
                )
                record_event(
                    conn, "accepted", item_id=item_id,
                    payload={"review_id": review_id, "revision_no": rev["revision_no"],
                             "revision_hash": rev["content_hash"], "reviewer": reviewer,
                             "review_ms": _ms_since(started)},
                    ts=now,
                )
            else:
                rejection_count += 1
                new_status = "parked" if rejection_count > project.config.rework_limit else "rework"
                conn.execute(
                    "UPDATE items SET status = ?, rejection_count = ?, updated_at = ? WHERE item_id = ?",
                    (new_status, rejection_count, created, item_id),
                )
                record_event(
                    conn, "rejected", item_id=item_id,
                    payload={"review_id": review_id, "revision_no": rev["revision_no"],
                             "revision_hash": rev["content_hash"], "reason_code": reason_code,
                             "sub_reasons": subs, "note": note, "reviewer": reviewer,
                             "rejection_count": rejection_count, "next_status": new_status,
                             "review_ms": _ms_since(started)},
                    ts=now,
                )
                if new_status == "parked":
                    record_event(
                        conn, "parked", item_id=item_id,
                        payload={"rejection_count": rejection_count, "rework_limit": project.config.rework_limit},
                        ts=now,
                    )
            next_item = _next_review_item(conn)
        return {
            "ok": True,
            "review_id": review_id,
            "item_id": item_id,
            "decision": decision,
            "status": new_status,
            "revision_no": rev["revision_no"],
            "revision_hash": rev["content_hash"],
            "reason_code": reason_code,
            "sub_reasons": subs,
            "note": note,
            "reviewer": reviewer,
            "rejection_count": rejection_count,
            "next_item_id": next_item,
            "reviewed_at": created,
        }
    finally:
        conn.close()


def _item_listing(conn: sqlite3.Connection, item: sqlite3.Row) -> dict[str, Any]:
    flags = json.loads(item["flags_json"])
    sources = [
        {"source_name": s["source_name"], "member_path": s["member_path"], "original_name": s["original_name"]}
        for s in conn.execute(
            "SELECT source_name, member_path, original_name FROM item_sources WHERE item_id = ? ORDER BY id",
            (item["item_id"],),
        ).fetchall()
    ]
    rev = None
    if item["current_revision"] > 0:
        rev = conn.execute(
            "SELECT * FROM revisions WHERE item_id = ? AND revision_no = ?",
            (item["item_id"], item["current_revision"]),
        ).fetchone()
    objects = json.loads(rev["objects_json"]) if rev is not None else []
    warnings = json.loads(rev["warnings_json"]) if rev is not None else []
    latest_rejection = conn.execute(
        "SELECT * FROM reviews WHERE item_id = ? AND decision = 'rejected' ORDER BY id DESC LIMIT 1",
        (item["item_id"],),
    ).fetchone()
    return {
        "item_id": item["item_id"],
        "status": item["status"],
        "width": item["width"],
        "height": item["height"],
        "flags": flags,
        "split": item["split"],
        "group_key": item["group_key"],
        "split_basis": item["split_basis"],
        "current_revision": item["current_revision"],
        "accepted_revision": item["accepted_revision"],
        "rejection_count": item["rejection_count"],
        "is_rework": item["rejection_count"] > 0,
        "object_count": len(objects),
        "is_empty": len(objects) == 0,
        "warnings_count": len(warnings),
        "warnings": warnings,
        "notes": rev["notes"] if rev is not None else None,
        "latest_rejection": _review_dict(latest_rejection) if latest_rejection is not None else None,
        "sources": sources,
        "original_name": sources[0]["original_name"] if sources else "",
        "discard_reason": item["discard_reason"],
        "created_at": item["created_at"],
        "updated_at": item["updated_at"],
    }


def list_items(
    project: Project,
    status: str | None = None,
    limit: int = 50,
    offset: int = 0,
    flag: str | None = None,
    source: str | None = None,
    round_filter: str | None = None,
    has_warnings: bool | None = None,
    is_empty: bool | None = None,
) -> dict[str, Any]:
    if status is not None and status not in STATUSES:
        raise AppError("INVALID_ARGUMENT", f"status must be one of {list(STATUSES)}", {"status": status})
    if not isinstance(limit, int) or isinstance(limit, bool) or not (1 <= limit <= 200):
        raise AppError("INVALID_ARGUMENT", "limit must be an integer in [1, 200]", {"limit": limit})
    if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
        raise AppError("INVALID_ARGUMENT", "offset must be a non-negative integer", {"offset": offset})
    if flag not in (None, "LOW_RES", "HIGH_RES", "EXTREME_ASPECT"):
        raise AppError("INVALID_ARGUMENT", "flag must be LOW_RES, HIGH_RES or EXTREME_ASPECT", {"flag": flag})
    if round_filter not in (None, "first", "rework"):
        raise AppError("INVALID_ARGUMENT", "round must be first or rework", {"round": round_filter})
    conn = project.db()
    try:
        sql = "SELECT * FROM items"
        args: list[Any] = []
        if status is not None:
            sql += " WHERE status = ?"
            args.append(status)
        sql += (
            " ORDER BY (CASE WHEN status = 'pending_review' AND rejection_count > 0 THEN 0 "
            "WHEN status = 'pending_review' THEN 1 ELSE 2 END) ASC, updated_at ASC, item_id ASC"
        )
        raw_items = conn.execute(sql, args).fetchall()
        entries = [_item_listing(conn, item) for item in raw_items]
        needle = source.strip().lower() if isinstance(source, str) and source.strip() else None
        filtered: list[dict[str, Any]] = []
        for entry in entries:
            if flag is not None and flag not in entry["flags"]:
                continue
            if round_filter == "first" and entry["is_rework"]:
                continue
            if round_filter == "rework" and not entry["is_rework"]:
                continue
            if has_warnings is not None and (entry["warnings_count"] > 0) != has_warnings:
                continue
            if is_empty is not None and entry["is_empty"] != is_empty:
                continue
            if needle is not None:
                haystack = " ".join(
                    [entry["original_name"]] + [f"{s['source_name']} {s['member_path']} {s['original_name']}" for s in entry["sources"]]
                ).lower()
                if needle not in haystack:
                    continue
            filtered.append(entry)
        page = filtered[offset: offset + limit]
        counts = _status_counts(conn)
    finally:
        conn.close()
    return {
        "ok": True,
        "total": len(filtered),
        "limit": limit,
        "offset": offset,
        "counts": counts,
        "items": page,
        "filters": {
            "status": status, "flag": flag, "source": source, "round": round_filter,
            "has_warnings": has_warnings, "is_empty": is_empty,
        },
    }


def queue_stats(project: Project) -> dict[str, Any]:
    conn = project.db()
    try:
        counts = _status_counts(conn)
        active = conn.execute(
            "SELECT COUNT(*) FROM claims WHERE status = 'active' AND lease_expires_at > ?", (_now(),)
        ).fetchone()[0]
    finally:
        conn.close()
    return {
        "ok": True,
        "total": sum(counts.values()),
        "counts": counts,
        "pending_review": counts["pending_review"],
        "rework_waiting": counts["rework"],
        "claimable_first": counts["queued"],
        "claimed": counts["in_progress"] + counts["in_progress_rework"],
        "active_claims": int(active),
    }


def statistics(project: Project) -> dict[str, Any]:
    conn = project.db()
    try:
        by_status = _status_counts(conn)
        by_split = {"train": 0, "val": 0}
        for r in conn.execute("SELECT split, COUNT(*) AS n FROM items GROUP BY split"):
            by_split[r["split"]] = int(r["n"])
        by_flags = {"LOW_RES": 0, "HIGH_RES": 0, "EXTREME_ASPECT": 0}
        by_basis = {"group_ranges": 0, "file_hash": 0}
        for r in conn.execute("SELECT flags_json, split_basis FROM items"):
            for f in json.loads(r["flags_json"]):
                by_flags[f] = by_flags.get(f, 0) + 1
            by_basis[r["split_basis"]] = by_basis.get(r["split_basis"], 0) + 1
        revisions_total = int(conn.execute("SELECT COUNT(*) FROM revisions").fetchone()[0])
        rev_first = int(conn.execute("SELECT COUNT(*) FROM revisions WHERE revision_no = 1").fetchone()[0])
        rev_rework = int(conn.execute("SELECT COUNT(*) FROM revisions WHERE revision_no > 1").fetchone()[0])
        reviews_total = int(conn.execute("SELECT COUNT(*) FROM reviews").fetchone()[0])
        accepted_reviews = int(conn.execute("SELECT COUNT(*) FROM reviews WHERE decision = 'accepted'").fetchone()[0])
        rejected_reviews = int(conn.execute("SELECT COUNT(*) FROM reviews WHERE decision = 'rejected'").fetchone()[0])
        decided_items = int(conn.execute("SELECT COUNT(DISTINCT item_id) FROM reviews").fetchone()[0])
        rej_by_reason = {code: 0 for code in REVIEW_REASONS}
        sub_counts: dict[str, int] = {}
        for r in conn.execute("SELECT reason_code, sub_reasons_json FROM reviews WHERE decision = 'rejected'"):
            rej_by_reason[r["reason_code"]] = rej_by_reason.get(r["reason_code"], 0) + 1
            for s in json.loads(r["sub_reasons_json"]):
                sub_counts[s] = sub_counts.get(s, 0) + 1
        discards = {code: 0 for code in DISCARD_REASONS}
        for r in conn.execute(
            "SELECT discard_reason, COUNT(*) AS n FROM items WHERE discard_reason IS NOT NULL GROUP BY discard_reason"
        ):
            discards[r["discard_reason"]] = int(r["n"])
        accepted_first = int(
            conn.execute("SELECT COUNT(*) FROM items WHERE status = 'accepted' AND rejection_count = 0").fetchone()[0]
        )
        accepted_rework = int(
            conn.execute("SELECT COUNT(*) FROM items WHERE status = 'accepted' AND rejection_count > 0").fetchone()[0]
        )
        rework_items = int(conn.execute("SELECT COUNT(*) FROM items WHERE rejection_count > 0").fetchone()[0])
        views_total = int(conn.execute("SELECT COUNT(*) FROM views").fetchone()[0])
        previews_total = int(conn.execute("SELECT COUNT(*) FROM previews").fetchone()[0])
    finally:
        conn.close()
    return {
        "ok": True,
        "items": {
            "total": sum(by_status.values()),
            "by_status": by_status,
            "by_split": by_split,
            "by_flags": by_flags,
            "by_split_basis": by_basis,
        },
        "revisions": {"total": revisions_total, "first_pass": rev_first, "rework": rev_rework},
        "reviews": {
            "total": reviews_total,
            "accepted": accepted_reviews,
            "rejected": rejected_reviews,
            "decided_items": decided_items,
            "rejections_by_reason": rej_by_reason,
            "image_unusable_sub_reasons": sub_counts,
        },
        "items_with_rejection": rework_items,
        "accepted_first_pass": accepted_first,
        "accepted_after_rework": accepted_rework,
        "first_pass_accept_rate": (accepted_first / decided_items) if decided_items else None,
        "post_rework_accept_rate": (accepted_rework / rework_items) if rework_items else None,
        "discarded_by_reason": discards,
        "cost": {"views_total": views_total, "previews_total": previews_total},
        "notes": {
            "first_pass_accept_rate": "accepted_first_pass / distinct items that received at least one human review",
            "post_rework_accept_rate": "accepted_after_rework / items ever rejected by a human",
        },
    }


def _record_batch_event(project: Project, event_type: str, payload: dict[str, Any]) -> None:
    conn = project.db()
    try:
        with transaction(conn):
            record_event(conn, event_type, item_id=None, claim_id=None, payload=payload)
    finally:
        conn.close()


def _validate_max_bytes(max_bytes: Any) -> int:
    if not isinstance(max_bytes, int) or isinstance(max_bytes, bool) or not (1 <= max_bytes <= MAX_BATCH_MAX_BYTES):
        raise AppError(
            "INVALID_ARGUMENT",
            f"max_bytes must be an integer in [1, {MAX_BATCH_MAX_BYTES}]",
            {"max_bytes": max_bytes},
            fix=f"use max_bytes between 1 and {MAX_BATCH_MAX_BYTES}",
        )
    return max_bytes


def _planned_image_jobs(width: int, height: int, cfg: ProjectConfig) -> list[dict[str, Any]]:
    plan = build_scan_plan(width, height, cfg)
    full_px = [0, 0, width, height]
    native_full = max(width, height)
    full_required = min(native_full, cfg.view_default_max_side)
    full_tile = next((t for t in plan.tiles if list(t.px_region) == full_px), None)
    if full_tile is not None:
        full_required = max(full_required, min(plan.preset.return_long_side, native_full))
    default_full = min(cfg.view_default_max_side, native_full)
    full_max_side: int | None
    if full_required <= default_full:
        full_max_side = None
    else:
        full_max_side = min(cfg.view_max_side, max(cfg.view_min_side, full_required))
    jobs: list[dict[str, Any]] = [{
        "purpose": "full",
        "tile_index": None,
        "region": [0.0, 0.0, 1.0, 1.0],
        "px_region": full_px,
        "max_side": full_max_side,
        "render_side": full_max_side if full_max_side is not None else default_full,
        "grid": False,
    }]
    for t in plan.tiles:
        if list(t.px_region) == full_px:
            continue
        native_tile = max(t.px_region[2] - t.px_region[0], t.px_region[3] - t.px_region[1])
        tile_max = min(plan.preset.return_long_side, native_tile)
        request_max: int | None = tile_max if tile_max >= cfg.view_min_side else None
        jobs.append({
            "purpose": "tile",
            "tile_index": t.index,
            "region": list(t.region),
            "px_region": list(t.px_region),
            "max_side": request_max,
            "render_side": request_max if request_max is not None else min(cfg.view_default_max_side, native_tile),
            "grid": False,
        })
    return jobs


def _pending_descriptor(job: dict[str, Any], reason: str) -> dict[str, Any]:
    return {
        "purpose": job["purpose"],
        "tile_index": job["tile_index"],
        "region": job["region"],
        "px_region": job["px_region"],
        "max_side": job["max_side"],
        "reason": reason,
    }


def _batch_error(
    index: int, item_id: Any, claim_id: Any, error: dict[str, Any], image_index: int | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "ok": False, "index": index, "image_index": image_index,
        "item_id": item_id, "claim_id": claim_id, "error": error,
    }
    if extra:
        out.update(extra)
    return out


def _budget_error(
    index: int, item_id: Any, claim_id: Any, image_bytes: int | None, bytes_used: int, max_bytes: int,
) -> dict[str, Any]:
    return _batch_error(
        index, item_id, claim_id,
        {
            "code": "BUDGET_EXCEEDED",
            "message": "image exceeds the remaining batch byte budget; this view was not recorded as coverage",
            "fix": "拆成更小的批量、减少区域数量或提高 max_bytes 后重发",
            "details": {"image_bytes": image_bytes, "bytes_used": bytes_used, "max_bytes": max_bytes},
        },
        extra={"budget_limited": True},
    )


def _member_id(req: Any, key: str) -> Any:
    return req.get(key) if isinstance(req, dict) else None


def get_annotation_batch(
    project: Project,
    strategy: str = "auto",
    limit: int = 1,
    lease_seconds: int | None = None,
    max_images: int = DEFAULT_BATCH_MAX_IMAGES,
    max_bytes: int = DEFAULT_BATCH_MAX_BYTES,
    actor: str | None = None,
    model: str | None = None,
    run_id: str | None = None,
) -> tuple[dict[str, Any], list[bytes]]:
    """短事务认领后在事务外有界并行渲染；只把真正返回的图片写成 view 覆盖证据。"""
    started = time.perf_counter()
    cfg = project.config
    lease = _validate_claim_args(strategy, limit, lease_seconds, cfg.lease_seconds)
    _int_in_range(max_images, "max_images", 1, MAX_BATCH_MAX_IMAGES)
    _validate_max_bytes(max_bytes)
    batch_id = uuid4().hex
    conn = project.db()
    try:
        with transaction(conn):
            now = _now()
            _expire_leases(conn, now)
            candidates = _select_claimable(conn, strategy, limit)
            chosen: list[tuple[str, sqlite3.Row]] = []
            planned_images = 0
            for task_type, item in candidates:
                count = len(_planned_image_jobs(item["width"], item["height"], cfg))
                if chosen and planned_images + count > max_images:
                    break
                chosen.append((task_type, item))
                planned_images += count
                if planned_images >= max_images:
                    break
            rel_paths = {item["item_id"]: project.image_path(item["rel_path"]) for _task, item in chosen}
            claims = _create_claims(conn, project, chosen, lease, actor, model, run_id, now, batch_id=batch_id)
            queue = _status_counts(conn)
        if not claims:
            payload = {
                "ok": True,
                "batch_id": batch_id,
                "strategy": strategy,
                "claimed": 0,
                "items": [],
                "images": [],
                "budget": {
                    "max_images": max_images, "max_bytes": max_bytes, "returned_images": 0,
                    "returned_bytes": 0, "remaining_images": 0, "truncated": False,
                },
                "timing": {"total_ms": _ms_since(started), "render_ms": 0.0},
                "queue": queue,
                "guideline_version": cfg.guideline_version,
                "next_step": "当前没有可认领任务。停止，或等待人工复核后再调用 get_annotation_batch。",
            }
            return payload, []

        entries: dict[str, dict[str, Any]] = {}
        jobs: list[dict[str, Any]] = []
        for claim in claims:
            item_id = claim["item_id"]
            width, height = int(claim["width"]), int(claim["height"])
            plan_payload = _scan_payload_fields(item_id, width, height, list(claim.get("flags") or []), cfg)
            entry = dict(claim)
            entry.update({
                "scan_plan": plan_payload,
                "images": [],
                "pending_images": [],
                "coverage": None,
                "error": None,
                "image_budget_complete": True,
            })
            entries[item_id] = entry
            for job in _planned_image_jobs(width, height, cfg):
                jobs.append({"item_id": item_id, "claim_id": claim["claim_id"], **job})

        images_meta: list[dict[str, Any]] = []
        image_bytes_list: list[bytes] = []
        bytes_used = 0
        render_ms_total = 0.0
        pending_count = 0
        budget_stopped = False
        failed_items: set[str] = set()

        def add_pending(job: dict[str, Any], reason: str) -> None:
            nonlocal pending_count
            entries[job["item_id"]]["pending_images"].append(_pending_descriptor(job, reason))
            pending_count += 1

        pos = 0
        while pos < len(jobs):
            chunk = jobs[pos:pos + _BATCH_RENDER_WORKERS]
            pos += len(chunk)
            if budget_stopped:
                for job in chunk:
                    add_pending(job, "byte_budget")
                continue
            runnable: list[dict[str, Any]] = []
            for job in chunk:
                if job["item_id"] in failed_items:
                    add_pending(job, "claim_error")
                elif len(images_meta) + len(runnable) >= max_images:
                    add_pending(job, "image_count_budget")
                else:
                    runnable.append(job)
            if not runnable:
                continue
            with ThreadPoolExecutor(max_workers=min(_BATCH_RENDER_WORKERS, len(runnable))) as pool:
                futures = [
                    pool.submit(
                        _render_view_file, rel_paths[job["item_id"]], job["px_region"], job["render_side"], job["grid"]
                    )
                    for job in runnable
                ]
                rendered_chunk = []
                for job, future in zip(runnable, futures):
                    try:
                        rendered, render_ms = future.result()
                        rendered_chunk.append((job, rendered, render_ms))
                    except Exception as exc:  # noqa: BLE001 - isolate rendering failure to this image
                        entries[job["item_id"]]["error"] = {
                            "code": "INTERNAL", "message": f"render failed: {type(exc).__name__}: {exc}",
                            "fix": "重试或检查原图是否可读", "details": {},
                        }
                        failed_items.add(job["item_id"])
                        add_pending(job, "render_error")
            for job, rendered, render_ms in rendered_chunk:
                render_ms_total += render_ms
                if budget_stopped:
                    add_pending(job, "byte_budget")
                    continue
                size = len(rendered.data)
                if bytes_used + size > max_bytes:
                    add_pending(job, "byte_budget")
                    budget_stopped = True
                    continue
                entry = entries[job["item_id"]]
                width, height = int(entry["width"]), int(entry["height"])
                plan = {
                    "region_norm": job["region"], "px_box": job["px_region"], "side": job["render_side"],
                    "requested_max_side": job["max_side"], "grid": job["grid"],
                    "is_full": job["purpose"] == "full", "width": width, "height": height,
                }
                try:
                    view_payload = _insert_view(conn, project, job["item_id"], job["claim_id"], plan, rendered, render_ms, started)
                except AppError as exc:
                    entry["error"] = exc.to_dict()["error"]
                    failed_items.add(job["item_id"])
                    add_pending(job, "claim_error")
                    continue
                image_index = len(images_meta)
                entry["images"].append(image_index)
                entry["coverage"] = view_payload["coverage"]
                images_meta.append({
                    "image_index": image_index,
                    "item_id": job["item_id"],
                    "claim_id": job["claim_id"],
                    "view_id": view_payload["view_id"],
                    "purpose": job["purpose"],
                    "tile_index": job["tile_index"],
                    "region": view_payload["region"],
                    "region_px": view_payload["region_px"],
                    "out_width": view_payload["out_width"],
                    "out_height": view_payload["out_height"],
                    "max_side": view_payload["max_side"],
                    "image_bytes": view_payload["image_bytes"],
                })
                image_bytes_list.append(rendered.data)
                bytes_used += size

        items_out = []
        for claim in claims:
            entry = entries[claim["item_id"]]
            entry["image_budget_complete"] = entry["error"] is None and not entry["pending_images"]
            # 只保留紧凑的覆盖摘要，避免把大对象重复放进批量清单。
            cov = entry.get("coverage")
            entry["coverage_complete"] = bool(cov["coverage_complete"]) if cov else False
            entry["low_resolution_views"] = cov["low_resolution_views"] if cov else []
            items_out.append(entry)

        total_ms = _ms_since(started)
        payload = {
            "ok": True,
            "batch_id": batch_id,
            "strategy": strategy,
            "claimed": len(items_out),
            "items": items_out,
            "images": images_meta,
            "budget": {
                "max_images": max_images,
                "max_bytes": max_bytes,
                "returned_images": len(images_meta),
                "returned_bytes": bytes_used,
                "remaining_images": pending_count,
                "truncated": pending_count > 0,
            },
            "timing": {"total_ms": total_ms, "render_ms": round(render_ms_total, 3)},
            "queue": queue,
            "guideline_version": cfg.guideline_version,
            "guide": (
                "返回的图片内容块按 images[].image_index 从 0 起顺序排列，紧随其后的文本是本清单。"
                "pending_images 未计入覆盖；用 view_regions_batch 按 item_id/claim_id/region/max_side 补取，"
                "再 preview_batch 做最终检查，最后 submit_batch 提交。"
            ),
            "next_step": (
                "逐项查看返回图片并记录候选；对 pending_images 用 view_regions_batch 补图；"
                "全部看完后调用 preview_batch（最终检查，不必为读取 min_region 提前预览）；can_submit 为真后 submit_batch。"
            ),
        }
        _record_batch_event(project, "batch_claimed", {
            "batch_id": batch_id, "strategy": strategy, "item_ids": [e["item_id"] for e in items_out],
            "claim_ids": [e["claim_id"] for e in items_out], "returned_images": len(images_meta),
            "returned_bytes": bytes_used, "pending_images": pending_count, "max_images": max_images,
            "max_bytes": max_bytes, "total_ms": total_ms, "render_ms": round(render_ms_total, 3),
        })
        return payload, image_bytes_list
    finally:
        conn.close()


def view_regions_batch(
    project: Project,
    requests: Sequence[Mapping[str, Any]],
    max_bytes: int = DEFAULT_BATCH_MAX_BYTES,
) -> tuple[dict[str, Any], list[bytes]]:
    started = time.perf_counter()
    if not isinstance(requests, (list, tuple)) or not (1 <= len(requests) <= BATCH_VIEW_MAX_REQUESTS):
        raise AppError(
            "INVALID_ARGUMENT",
            f"requests must be a list of 1-{BATCH_VIEW_MAX_REQUESTS} items",
            {"count": len(requests) if isinstance(requests, (list, tuple)) else None},
        )
    _validate_max_bytes(max_bytes)
    _check_request_bytes(requests)
    cfg = project.config
    batch_id = uuid4().hex
    conn = project.db()
    results: list[dict[str, Any] | None] = [None] * len(requests)
    prepared: list[dict[str, Any]] = []
    images_meta: list[dict[str, Any]] = []
    image_bytes_list: list[bytes] = []
    bytes_used = 0
    render_ms_total = 0.0
    try:
        for idx, req in enumerate(requests):
            item_id = _member_id(req, "item_id")
            claim_id = _member_id(req, "claim_id")
            try:
                if not isinstance(req, dict):
                    raise AppError("INVALID_ARGUMENT", "each request must be an object", {"request_index": idx})
                unknown = set(req) - {"item_id", "claim_id", "region", "max_side", "grid"}
                if unknown:
                    raise AppError("INVALID_ARGUMENT", "unknown request field(s)", {"request_index": idx, "unknown": sorted(unknown)})
                if not isinstance(item_id, str) or not item_id or not isinstance(claim_id, str) or not claim_id:
                    raise AppError("INVALID_ARGUMENT", "item_id and claim_id are required strings", {"request_index": idx})
                grid = req.get("grid", False)
                if not isinstance(grid, bool):
                    raise AppError("INVALID_ARGUMENT", "grid must be a boolean", {"request_index": idx, "grid": grid})
                item = _item_or_404(conn, item_id)
                _require_claim(conn, item_id, claim_id, _now())
                plan = _view_plan(project, item, req.get("region"), req.get("max_side"), grid)
                prepared.append({
                    "ok": True, "index": idx, "item_id": item_id, "claim_id": claim_id,
                    "plan": plan, "path": project.image_path(item["rel_path"]),
                })
            except AppError as exc:
                results[idx] = _batch_error(idx, item_id, claim_id, exc.to_dict()["error"])

        jobs = [p for p in prepared if p["ok"]]
        stopped = False
        pos = 0
        while pos < len(jobs):
            chunk = jobs[pos:pos + _BATCH_RENDER_WORKERS]
            pos += len(chunk)
            if stopped:
                for p in chunk:
                    results[p["index"]] = _budget_error(p["index"], p["item_id"], p["claim_id"], None, bytes_used, max_bytes)
                continue
            with ThreadPoolExecutor(max_workers=min(_BATCH_RENDER_WORKERS, len(chunk))) as pool:
                futures = [
                    pool.submit(_render_view_file, p["path"], p["plan"]["px_box"], p["plan"]["side"], p["plan"]["grid"])
                    for p in chunk
                ]
                rendered_chunk: list[tuple[dict[str, Any], Any, float] | tuple[dict[str, Any], None, float]] = []
                for p, future in zip(chunk, futures):
                    try:
                        rendered, render_ms = future.result()
                        rendered_chunk.append((p, rendered, render_ms))
                    except Exception as exc:  # noqa: BLE001 - isolate per-request rendering failure
                        results[p["index"]] = _batch_error(p["index"], p["item_id"], p["claim_id"], {
                            "code": "INTERNAL", "message": f"render failed: {type(exc).__name__}: {exc}",
                            "fix": "重试或检查原图是否可读", "details": {},
                        })
                        rendered_chunk.append((p, None, 0.0))
            for p, rendered, render_ms in rendered_chunk:
                if rendered is None:
                    continue
                render_ms_total += render_ms
                if stopped:
                    results[p["index"]] = _budget_error(p["index"], p["item_id"], p["claim_id"], len(rendered.data), bytes_used, max_bytes)
                    continue
                size = len(rendered.data)
                if bytes_used + size > max_bytes:
                    stopped = True
                    results[p["index"]] = _budget_error(p["index"], p["item_id"], p["claim_id"], size, bytes_used, max_bytes)
                    continue
                try:
                    view_payload = _insert_view(conn, project, p["item_id"], p["claim_id"], p["plan"], rendered, render_ms, started)
                except AppError as exc:
                    results[p["index"]] = _batch_error(p["index"], p["item_id"], p["claim_id"], exc.to_dict()["error"])
                    continue
                image_index = len(image_bytes_list)
                view_payload["index"] = p["index"]
                view_payload["image_index"] = image_index
                results[p["index"]] = view_payload
                image_bytes_list.append(rendered.data)
                bytes_used += size
                images_meta.append({
                    "image_index": image_index,
                    "request_index": p["index"],
                    "item_id": p["item_id"],
                    "claim_id": p["claim_id"],
                    "view_id": view_payload["view_id"],
                    "region": view_payload["region"],
                    "region_px": view_payload["region_px"],
                    "out_width": view_payload["out_width"],
                    "out_height": view_payload["out_height"],
                    "max_side": view_payload["max_side"],
                    "image_bytes": size,
                })
    finally:
        conn.close()

    for i, item in enumerate(results):
        if item is None:
            results[i] = _batch_error(i, _member_id(requests[i], "item_id"), _member_id(requests[i], "claim_id"), {
                "code": "INTERNAL", "message": "request was not processed", "fix": "重试该请求", "details": {},
            })
    succeeded = sum(1 for r in results if r and r.get("ok"))
    budget_limited = sum(1 for r in results if r and r.get("budget_limited"))
    total_ms = _ms_since(started)
    payload = {
        "ok": True,
        "batch_id": batch_id,
        "results": results,
        "images": images_meta,
        "succeeded": succeeded,
        "failed": len(results) - succeeded,
        "budget": {
            "max_bytes": max_bytes, "returned_images": len(images_meta), "returned_bytes": bytes_used,
            "remaining_requests": budget_limited, "truncated": budget_limited > 0,
        },
        "timing": {"total_ms": total_ms, "render_ms": round(render_ms_total, 3)},
        "guide": (
            "images[].image_index 对应紧随本清单前的图片内容块顺序；失败项保留 error.code/fix。"
            "超过字节预算的请求不渲染、不记录覆盖，缩小批次或提高 max_bytes 后重发。"
        ),
    }
    _record_batch_event(project, "batch_viewed", {
        "batch_id": batch_id, "requested": len(requests), "succeeded": succeeded,
        "returned_images": len(images_meta), "returned_bytes": bytes_used,
        "budget_limited": budget_limited, "max_bytes": max_bytes,
        "total_ms": total_ms, "render_ms": round(render_ms_total, 3),
    })
    return payload, image_bytes_list


def preview_batch(
    project: Project,
    requests: Sequence[Mapping[str, Any]],
    include_image: bool = True,
    max_bytes: int = DEFAULT_BATCH_MAX_BYTES,
) -> tuple[dict[str, Any], list[bytes]]:
    started = time.perf_counter()
    if not isinstance(requests, (list, tuple)) or not (1 <= len(requests) <= BATCH_PREVIEW_MAX_REQUESTS):
        raise AppError(
            "INVALID_ARGUMENT",
            f"requests must be a list of 1-{BATCH_PREVIEW_MAX_REQUESTS} items",
            {"count": len(requests) if isinstance(requests, (list, tuple)) else None},
        )
    if not isinstance(include_image, bool):
        raise AppError("INVALID_ARGUMENT", "include_image must be a boolean", {"include_image": include_image})
    _validate_max_bytes(max_bytes)
    _check_request_bytes(requests)
    batch_id = uuid4().hex
    results: list[dict[str, Any]] = []
    images_meta: list[dict[str, Any]] = []
    image_bytes_list: list[bytes] = []
    bytes_used = 0
    omitted_for_budget = 0
    for idx, req in enumerate(requests):
        item_id = _member_id(req, "item_id")
        claim_id = _member_id(req, "claim_id")
        try:
            if not isinstance(req, dict):
                raise AppError("INVALID_ARGUMENT", "each request must be an object", {"request_index": idx})
            unknown = set(req) - {"item_id", "claim_id", "objects", "include_image"}
            if unknown:
                raise AppError("INVALID_ARGUMENT", "unknown request field(s)", {"request_index": idx, "unknown": sorted(unknown)})
            if not isinstance(item_id, str) or not item_id or not isinstance(claim_id, str) or not claim_id:
                raise AppError("INVALID_ARGUMENT", "item_id and claim_id are required strings", {"request_index": idx})
            objects = req.get("objects")
            if objects is not None and not isinstance(objects, list):
                raise AppError("OBJECT_INVALID", "objects must be a list of armor objects", {"request_index": idx})
            want_image = req.get("include_image", include_image)
            if not isinstance(want_image, bool):
                raise AppError("INVALID_ARGUMENT", "include_image must be a boolean", {"request_index": idx})
            payload, data = preview_annotation(project, item_id, claim_id, objects, include_image=want_image)
        except AppError as exc:
            results.append(_batch_error(idx, item_id, claim_id, exc.to_dict()["error"]))
            continue
        except Exception as exc:  # noqa: BLE001 - isolate per-item preview failure
            results.append(_batch_error(idx, item_id, claim_id, {
                "code": "INTERNAL", "message": f"unexpected preview failure: {type(exc).__name__}: {exc}",
                "fix": "重试或改为逐条 preview_annotation", "details": {},
            }))
            continue
        payload = dict(payload)
        payload["index"] = idx
        if data is None:
            payload["image_index"] = None
            results.append(payload)
            continue
        size = len(data)
        if bytes_used + size <= max_bytes:
            image_index = len(image_bytes_list)
            payload["image_index"] = image_index
            image_bytes_list.append(data)
            bytes_used += size
            images_meta.append({
                "image_index": image_index,
                "request_index": idx,
                "item_id": item_id,
                "claim_id": claim_id,
                "out_width": payload.get("out_width"),
                "out_height": payload.get("out_height"),
                "image_bytes": size,
            })
        else:
            omitted_for_budget += 1
            payload["image_index"] = None
            payload["image_included"] = False
            payload["rendered_image_bytes"] = size
            payload["image_bytes"] = 0
            payload["image_omitted_reason"] = "byte_budget"
        results.append(payload)

    succeeded = sum(1 for r in results if r.get("ok"))
    total_ms = _ms_since(started)
    payload = {
        "ok": True,
        "batch_id": batch_id,
        "results": results,
        "images": images_meta,
        "succeeded": succeeded,
        "failed": len(results) - succeeded,
        "budget": {
            "max_bytes": max_bytes, "returned_images": len(images_meta), "returned_bytes": bytes_used,
            "images_omitted_for_budget": omitted_for_budget, "truncated": omitted_for_budget > 0,
        },
        "timing": {"total_ms": total_ms},
        "guide": (
            "images[].image_index 对应紧随本清单前的图片内容块顺序。预览已记录 objects_digest（即使图片因预算未返回或 include_image=false），"
            "提交对象必须与最近一次成功预览摘要一致；改动任何字段后重新预览。"
        ),
    }
    _record_batch_event(project, "batch_previewed", {
        "batch_id": batch_id, "requested": len(requests), "succeeded": succeeded,
        "include_image": include_image, "returned_images": len(images_meta), "returned_bytes": bytes_used,
        "images_omitted_for_budget": omitted_for_budget, "max_bytes": max_bytes, "total_ms": total_ms,
    })
    return payload, image_bytes_list


def submit_batch(project: Project, requests: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    started = time.perf_counter()
    if not isinstance(requests, (list, tuple)) or not (1 <= len(requests) <= BATCH_SUBMIT_MAX_REQUESTS):
        raise AppError(
            "INVALID_ARGUMENT",
            f"requests must be a list of 1-{BATCH_SUBMIT_MAX_REQUESTS} items",
            {"count": len(requests) if isinstance(requests, (list, tuple)) else None},
        )
    _check_request_bytes(requests)
    batch_id = uuid4().hex
    results: list[dict[str, Any]] = []
    for idx, req in enumerate(requests):
        item_id = _member_id(req, "item_id")
        claim_id = _member_id(req, "claim_id")
        submission_id = _member_id(req, "submission_id")
        try:
            if not isinstance(req, dict):
                raise AppError("INVALID_ARGUMENT", "each request must be an object", {"request_index": idx})
            unknown = set(req) - {"item_id", "claim_id", "expected_revision", "submission_id", "objects", "notes"}
            if unknown:
                raise AppError("INVALID_ARGUMENT", "unknown request field(s)", {"request_index": idx, "unknown": sorted(unknown)})
            if not isinstance(item_id, str) or not item_id or not isinstance(claim_id, str) or not claim_id:
                raise AppError("INVALID_ARGUMENT", "item_id and claim_id are required strings", {"request_index": idx})
            objects = req.get("objects")
            if objects is not None and not isinstance(objects, list):
                raise AppError("OBJECT_INVALID", "objects must be a list of armor objects", {"request_index": idx})
            response = submit_annotation(
                project, item_id, claim_id, req.get("expected_revision"), req.get("submission_id"),
                objects, notes=req.get("notes"),
            )
            out = dict(response)
            out["index"] = idx
            results.append(out)
        except AppError as exc:
            results.append(_batch_error(
                idx, item_id, claim_id, exc.to_dict()["error"], extra={"submission_id": submission_id},
            ))
        except Exception as exc:  # noqa: BLE001 - isolate per-item submit failure
            results.append(_batch_error(idx, item_id, claim_id, {
                "code": "INTERNAL", "message": f"unexpected submit failure: {type(exc).__name__}: {exc}",
                "fix": "重试或改为逐条 submit_annotation", "details": {},
            }, extra={"submission_id": submission_id}))
    succeeded = sum(1 for r in results if r.get("ok"))
    total_ms = _ms_since(started)
    payload = {
        "ok": True,
        "batch_id": batch_id,
        "results": results,
        "succeeded": succeeded,
        "failed": len(results) - succeeded,
        "timing": {"total_ms": total_ms},
        "guide": (
            "逐项隔离失败；相同 submission_id 与相同请求内容重放返回首次成功响应，不会产生重复修订；"
            "内容变化则必须重新 preview_batch 并换用新的 submission_id。"
        ),
    }
    _record_batch_event(project, "batch_submitted", {
        "batch_id": batch_id, "requested": len(requests), "succeeded": succeeded,
        "failed": len(results) - succeeded, "submission_ids": [_member_id(r, "submission_id") for r in requests],
        "total_ms": total_ms,
    })
    return payload
