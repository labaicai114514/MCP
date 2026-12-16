from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import time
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
from .imaging import open_canonical, region_norm_to_px, region_px_to_norm, render_preview, render_region
from .project import Project, record_event, transaction, utc_iso
from .scan import build_scan_plan

STATUSES = (
    "queued", "in_progress", "pending_review", "rework",
    "in_progress_rework", "accepted", "discarded", "parked",
)
IMAGE_UNUSABLE_SUBREASONS = ("BLURRY", "DUPLICATE", "NO_ARMOR", "NOT_TARGET")


def _now() -> float:
    return time.time()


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
    plan = build_scan_plan(width, height, project.config)
    viewed = {tuple(v["region_px"]) for v in _claim_views(conn, claim_id, item_id)}
    full_px = (0, 0, width, height)
    full_viewed = full_px in viewed
    missing = [t for t in plan.tiles if tuple(t.px_region) not in viewed]
    covered = [t.index for t in plan.tiles if tuple(t.px_region) in viewed]
    return {
        "full_viewed": full_viewed,
        "tiles_total": plan.tile_count,
        "tiles_covered": covered,
        "tiles_missing": [t.index for t in missing],
        "missing_tiles": [
            {"index": t.index, "label": t.label, "region": t.region, "px_region": t.px_region} for t in missing
        ],
        "coverage_complete": full_viewed and not missing,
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


def claim_items(
    project: Project,
    kind: str = "auto",
    limit: int = 1,
    lease_seconds: int | None = None,
    actor: str | None = None,
    model: str | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    if kind not in ("auto", "first", "rework"):
        raise AppError("INVALID_ARGUMENT", "kind must be one of auto, first, rework", {"kind": kind})
    if not isinstance(limit, int) or isinstance(limit, bool) or not (1 <= limit <= 4):
        raise AppError("INVALID_ARGUMENT", "limit must be an integer in [1, 4]", {"limit": limit})
    lease = project.config.lease_seconds if lease_seconds is None else lease_seconds
    if not isinstance(lease, int) or isinstance(lease, bool) or not (1 <= lease <= 86400):
        raise AppError("INVALID_ARGUMENT", "lease_seconds must be an integer in [1, 86400]", {"lease_seconds": lease_seconds})
    conn = project.db()
    try:
        with transaction(conn):
            now = _now()
            _expire_leases(conn, now)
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
            claims: list[dict[str, Any]] = []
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
                record_event(
                    conn, "claimed", item_id=item["item_id"], claim_id=claim_id,
                    payload={"task_type": task_type, "actor": actor, "model": model, "run_id": run_id, "lease_seconds": lease},
                    ts=now,
                )
                claims.append(_claim_payload(conn, fresh_item, claim, project.config.guideline_version))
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


def get_scan_plan(project: Project, item_id: str) -> dict[str, Any]:
    conn = project.db()
    try:
        item = _item_or_404(conn, item_id)
    finally:
        conn.close()
    plan = build_scan_plan(item["width"], item["height"], project.config)
    payload = plan.model_dump(mode="json")
    payload.update(
        {
            "ok": True,
            "item_id": item_id,
            "width": item["width"],
            "height": item["height"],
            "flags": json.loads(item["flags_json"]),
            "usage": (
                "先 view_image(region 省略) 看全图；再对 tiles 中每个分块以相同 region 调用 view_image，"
                "max_side 用 preset.return_long_side。全图不能替代分块覆盖；分块由原图宽高动态计算。"
            ),
        }
    )
    return payload


def view_image(
    project: Project,
    item_id: str,
    claim_id: str,
    region: Sequence[float] | None = None,
    max_side: int | None = None,
    grid: bool = False,
) -> tuple[dict[str, Any], bytes]:
    cfg = project.config
    side = cfg.view_default_max_side if max_side is None else max_side
    if not isinstance(side, int) or isinstance(side, bool) or not (cfg.view_min_side <= side <= cfg.view_max_side):
        raise AppError(
            "INVALID_ARGUMENT",
            f"max_side must be an integer in [{cfg.view_min_side}, {cfg.view_max_side}]",
            {"max_side": max_side},
            fix=f"use max_side between {cfg.view_min_side} and {cfg.view_max_side}",
        )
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
    conn = project.db()
    try:
        item = _item_or_404(conn, item_id)
        _require_claim(conn, item_id, claim_id, _now())
        width, height = item["width"], item["height"]
        px_box = region_norm_to_px(request_region, width, height)
        img = open_canonical(project.image_path(item["rel_path"]))
        rendered = render_region(img, px_box, side, grid=grid)
        region_norm = region_px_to_norm(px_box, width, height)
        is_full = px_box == [0, 0, width, height]
        view_id = uuid4().hex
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
                    rendered.width, rendered.height, scale, int(is_full), int(bool(grid)), side, utc_iso(now),
                ),
            )
            conn.execute("UPDATE claims SET lease_expires_at = ? WHERE claim_id = ?", (now + claim["lease_seconds"], claim_id))
            record_event(
                conn, "view_created", item_id=item_id, claim_id=claim_id,
                payload={"view_id": view_id, "region_px": px_box, "out": [rendered.width, rendered.height],
                         "is_full": is_full, "grid": bool(grid)},
                ts=now,
            )
            coverage = _coverage(conn, item_id, claim_id, width, height, project)
        payload = {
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
            "grid": bool(grid),
            "max_side": side,
            "coverage": coverage,
            "note": (
                "对象带该 view_id 时，角点 x,y 按本返回图的 [0,1] 归一化坐标提交，服务端线性映射回整图；"
                "不带 view_id 时按整图归一化坐标解释。region 始终是整图归一化坐标。"
            ),
        }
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
    info: dict[str, Any] = {
        "object_long_px": round(long_px, 3),
        "required": required,
        "ok": True,
        "min_view_px": config.small_object_min_view_px,
        "min_region": [x0 / width, y0 / height, x1 / width, y1 / height],
        "min_region_px": [round(x0, 3), round(y0, 3), round(x1, 3), round(y1, 3)],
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


def preview_annotation(
    project: Project, item_id: str, claim_id: str, objects: Sequence[Mapping[str, Any]] | None
) -> tuple[dict[str, Any], bytes]:
    cfg = project.config
    conn = project.db()
    try:
        item = _item_or_404(conn, item_id)
        _require_claim(conn, item_id, claim_id, _now())
        width, height = item["width"], item["height"]
        views = _claim_views(conn, claim_id, item_id)
        view_map = {v["view_id"]: tuple(v["region"]) for v in views}
        resolved = _resolve_or_error(objects, view_map)
        errors, warnings = validate_geometry(resolved, width, height)
        digest = objects_digest(resolved)
        zoom = _zoom_report(resolved, width, height, views, cfg)
        small_failures = [z for z in zoom if z["required"] and not z["ok"]]
        img = open_canonical(project.image_path(item["rel_path"]))
        rendered = render_preview(img, resolved, cfg.view_default_max_side, width, height)
        ok = not errors
        obj_dump = [o.model_dump(mode="json") for o in resolved]
        result_meta = {"objects_digest": digest, "errors": errors, "warnings": warnings}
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
                payload={"objects_digest": digest, "ok": ok, "errors": len(errors), "warnings": len(warnings)}, ts=now,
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
            "out_width": rendered.width,
            "out_height": rendered.height,
            "errors": errors,
            "warnings": warnings,
            "evidence": {
                "coverage_complete": coverage["coverage_complete"],
                "tiles_missing": coverage["tiles_missing"],
                "small_objects_ok": not small_failures,
                "insufficient_zoom": small_failures,
                "preview_ok": ok,
                "can_submit": can_submit,
            },
            "can_submit": can_submit,
            "note": "整图坐标叠加预览：核对对象编号、颜色/车型文字、LT/LB/RB/RT 与框。提交对象必须与 preview_digest 一致；改动任何对象后重新预览。",
        }
        return payload, rendered.data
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
            errors, warnings = validate_geometry(resolved, width, height)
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
                    },
                )
            zoom = _zoom_report(resolved, width, height, views, cfg)
            failures = [z for z in zoom if z["required"] and not z["ok"]]
            if failures:
                margin_pct = int(round(cfg.small_object_margin * 100))
                raise AppError(
                    "INSUFFICIENT_ZOOM",
                    "small object(s) require a qualifying zoomed view of this claim before submitting",
                    {
                        "objects": failures,
                        "small_object_px": cfg.small_object_px,
                        "min_view_px": cfg.small_object_min_view_px,
                        "margin": cfg.small_object_margin,
                    },
                    fix=(
                        f"对 details.objects 中每个对象，用 view_image 请求 min_region（或更大并仍满足四边 >= {margin_pct}% 对象长边边距的区域）"
                        f"与 max_side={cfg.view_max_side}（对象在返回图中长边需 >= {cfg.small_object_min_view_px:g}px），然后用新 view_id 提交角点"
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
            record_event(
                conn, "submitted", item_id=item_id, claim_id=claim_id,
                payload={"revision_no": revision_no, "objects_digest": digest, "object_count": len(resolved),
                         "warnings": len(warnings), "submission_id": submission_id},
                ts=now,
            )
            return response
    finally:
        conn.close()


def confirm_discard(
    project: Project, item_id: str, claim_id: str, reason_code: str, note: str | None = None
) -> dict[str, Any]:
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
                    },
                )
            created = utc_iso(now)
            conn.execute(
                "UPDATE items SET status = 'discarded', discard_reason = ?, discard_note = ?, updated_at = ? WHERE item_id = ?",
                (reason_code, note, created, item_id),
            )
            conn.execute("UPDATE claims SET status = 'discarded', closed_at = ? WHERE claim_id = ?", (created, claim_id))
            record_event(
                conn, "discarded", item_id=item_id, claim_id=claim_id,
                payload={"reason_code": reason_code, "note": note, "latest_review_id": latest["id"]}, ts=now,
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
                             "revision_hash": rev["content_hash"], "reviewer": reviewer},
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
                             "rejection_count": rejection_count, "next_status": new_status},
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
