from __future__ import annotations

import json
import math
import sqlite3
import time
from typing import Any, Mapping, Sequence
from uuid import uuid4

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
