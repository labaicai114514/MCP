#!/usr/bin/env python
"""Fixed-benchmark-set and baseline timing/byte script for atlabel.

Subcommands:
  freeze  deterministically select a benchmark subset from an initialized project
  run     run a strict server-side protocol against a dedicated fresh project

Notes:
- run mutates the project (claims, views, previews, submissions). Point it at a
  scratch project whose queued image sha256 set equals the manifest.
- batch protocol merges pending views across the claimed group (<=12 requests per
  call) and issues ONE preview_batch + ONE submit_batch for the whole group (<=8
  items per call) instead of per-item calls; single protocol keeps strict per-item
  tool calls.
- Client token counts and prices are unavailable here and are recorded as null,
  never as zero.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from atlabel import workflow  # noqa: E402
from atlabel.project import Project, load_project, utc_iso  # noqa: E402
from atlabel.scan import build_scan_plan  # noqa: E402


def _now_iso() -> str:
    return utc_iso()


def _git_commit() -> str | None:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=str(ROOT), check=True, capture_output=True, text=True, timeout=10
        )
        return out.stdout.strip() or None
    except Exception:
        return None


def _planned_images(width: int, height: int, cfg) -> int:
    plan = build_scan_plan(width, height, cfg)
    full_px = [0, 0, width, height]
    return 1 + sum(1 for t in plan.tiles if list(t.px_region) != full_px)


def _rows(project: Project, sql: str, args: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    conn = project.db()
    try:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


def _percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    pos = (len(ordered) - 1) * p
    low, high = math.floor(pos), math.ceil(pos)
    if low == high:
        return round(ordered[low], 3)
    return round(ordered[low] + (ordered[high] - ordered[low]) * (pos - low), 3)


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")


def cmd_freeze(args: argparse.Namespace) -> int:
    project = load_project(args.project)
    cfg = project.config
    rows = _rows(
        project,
        "SELECT item_id, sha256, width, height, flags_json, status FROM items WHERE status IN ('queued', 'rework')",
    )
    seed = args.seed
    for row in rows:
        row["flags"] = json.loads(row["flags_json"])
        row["preset"] = build_scan_plan(row["width"], row["height"], cfg).preset.name
        row["planned_images"] = _planned_images(row["width"], row["height"], cfg)
    rows.sort(key=lambda r: hashlib.sha256(f"{seed}:{r['sha256']}".encode("utf-8")).hexdigest())
    limit = int(args.limit or 0)
    selected = rows[:limit] if limit > 0 else rows
    if not selected:
        raise SystemExit("no queued/rework items available to freeze")
    manifest = {
        "manifest_version": 1,
        "created_at": _now_iso(),
        "project": cfg.name,
        "guideline_version": cfg.guideline_version,
        "contract_version": cfg.contract_version,
        "seed": seed,
        "selection": "sha256(seed + ':' + item.sha256) ascending; status in queued/rework",
        "limit": limit or "all",
        "count": len(selected),
        "distribution": {
            "by_preset": _counts(r["preset"] for r in selected),
            "by_resolution": _counts(f"{r['width']}x{r['height']}" for r in selected),
        },
        "items": [
            {
                "item_id": r["item_id"], "sha256": r["sha256"], "width": r["width"], "height": r["height"],
                "flags": r["flags"], "preset": r["preset"], "planned_images": r["planned_images"],
            }
            for r in selected
        ],
    }
    out = Path(args.manifest)
    _write_json(out, manifest)
    print(json.dumps({"ok": True, "manifest": str(out.resolve()), "count": len(selected), "distribution": manifest["distribution"]}, ensure_ascii=False, indent=2))
    return 0


def _counts(values: Any) -> dict[str, int]:
    out: dict[str, int] = {}
    for value in values:
        out[str(value)] = out.get(str(value), 0) + 1
    return dict(sorted(out.items()))


def _payload_bytes(payload: Any) -> int:
    return len(json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8"))


def _event_summary(project: Project, item_ids: list[str]) -> dict[str, Any]:
    if not item_ids:
        return {}
    placeholders = ",".join("?" for _ in item_ids)
    rows = _rows(
        project,
        f"SELECT event_type, payload_json FROM events WHERE item_id IN ({placeholders})",
        tuple(item_ids),
    )
    by_type: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        try:
            payload = json.loads(row["payload_json"])
        except ValueError:
            payload = {}
        by_type.setdefault(row["event_type"], []).append(payload)
    summary: dict[str, Any] = {}
    for event_type, payloads in sorted(by_type.items()):
        render_vals = [float(p["render_ms"]) for p in payloads if isinstance(p.get("render_ms"), (int, float))]
        total_vals = [float(p["total_ms"]) for p in payloads if isinstance(p.get("total_ms"), (int, float))]
        byte_vals = [float(p["image_bytes"]) for p in payloads if isinstance(p.get("image_bytes"), (int, float))]
        summary[event_type] = {
            "count": len(payloads),
            "render_ms_p50": _percentile(render_vals, 0.5),
            "render_ms_p95": _percentile(render_vals, 0.95),
            "total_ms_p50": _percentile(total_vals, 0.5),
            "total_ms_p95": _percentile(total_vals, 0.95),
            "image_bytes_sum": int(sum(byte_vals)) if byte_vals else None,
        }
    return summary


def cmd_run(args: argparse.Namespace) -> int:
    project = load_project(args.project)
    cfg = project.config
    manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
    manifest_hashes = {str(item["sha256"]) for item in manifest.get("items", [])}
    if not manifest_hashes:
        raise SystemExit("manifest has no items")
    queued = _rows(project, "SELECT sha256 FROM items WHERE status IN ('queued', 'rework')")
    queued_hashes = {str(r["sha256"]) for r in queued}
    if queued_hashes != manifest_hashes:
        raise SystemExit(
            "project queued/rework sha256 set does not equal manifest set; use a dedicated fresh project matching the manifest. "
            f"queued={len(queued_hashes)} manifest={len(manifest_hashes)}"
        )
    run_id = args.run_id or "benchmark-" + time.strftime("%Y%m%d-%H%M%S")
    out_dir = Path(args.run_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    calls: list[dict[str, Any]] = []
    item_results: list[dict[str, Any]] = []
    total_started = time.perf_counter()

    def record(call: str, started: float, payload: Any, image_bytes: int | None = None, item_id: str | None = None, extra: dict[str, Any] | None = None) -> None:
        entry: dict[str, Any] = {
            "call": call, "item_id": item_id, "wall_ms": round((time.perf_counter() - started) * 1000.0, 3),
            "payload_bytes": _payload_bytes(payload), "image_bytes": int(image_bytes or 0),
        }
        if extra:
            entry.update(extra)
        calls.append(entry)

    def run_single() -> None:
        while True:
            started = time.perf_counter()
            claimed = workflow.claim_items(project, kind="auto", limit=1)
            record("claim_items", started, claimed)
            if not claimed["claims"]:
                break
            claim = claimed["claims"][0]
            item_id, claim_id = claim["item_id"], claim["claim_id"]
            item_started = time.perf_counter()
            images_count = 0
            image_bytes = 0
            preview_bytes = 0

            started = time.perf_counter()
            plan = workflow.get_scan_plan(project, item_id)
            record("scan_plan", started, plan, item_id=item_id)

            started = time.perf_counter()
            full_payload, full_bytes = workflow.view_image(project, item_id, claim_id)
            images_count += 1
            image_bytes += len(full_bytes)
            record("view_image", started, full_payload, len(full_bytes), item_id=item_id, extra={"purpose": "full"})
            coverage = full_payload["coverage"]
            for tile in plan["tiles"]:
                if tile["index"] not in coverage["tiles_missing"]:
                    continue
                native = max(tile["px_region"][2] - tile["px_region"][0], tile["px_region"][3] - tile["px_region"][1])
                side = min(plan["preset"]["return_long_side"], native)
                if side < cfg.view_min_side:
                    side = None
                started = time.perf_counter()
                view_payload, data = workflow.view_image(
                    project, item_id, claim_id, region=tile["region"], max_side=side
                )
                images_count += 1
                image_bytes += len(data)
                record(
                    "view_image", started, view_payload, len(data), item_id=item_id,
                    extra={"purpose": "tile", "tile_index": tile["index"]},
                )
                coverage = view_payload["coverage"]
            if not coverage.get("coverage_complete"):
                raise RuntimeError(f"coverage incomplete for {item_id}: {coverage.get('low_resolution_views')}")

            started = time.perf_counter()
            preview_payload, preview_data = workflow.preview_annotation(
                project, item_id, claim_id, [], include_image=bool(args.preview_image)
            )
            preview_bytes = len(preview_data) if preview_data is not None else 0
            record(
                "preview_annotation", started, preview_payload, preview_bytes, item_id=item_id,
                extra={"out": [preview_payload.get("out_width"), preview_payload.get("out_height")]},
            )
            if not preview_payload.get("can_submit"):
                raise RuntimeError(f"preview cannot submit for {item_id}: {preview_payload.get('evidence')}")

            started = time.perf_counter()
            submitted = workflow.submit_annotation(
                project, item_id, claim_id, claim["current_revision"],
                f"{run_id}-{item_id}-0", [], notes="benchmark baseline",
            )
            record("submit_annotation", started, submitted, item_id=item_id)
            item_results.append({
                "item_id": item_id, "width": claim["width"], "height": claim["height"],
                "wall_ms": round((time.perf_counter() - item_started) * 1000.0, 3),
                "calls": 4 + images_count, "images": images_count, "image_bytes": image_bytes,
                "preview_bytes": preview_bytes, "revision_no": submitted["revision_no"],
            })

    batch_groups = 0

    def run_batch() -> None:
        nonlocal batch_groups
        batch_size = max(1, min(4, int(args.batch_size)))
        while True:
            group_call_start = len(calls)
            started = time.perf_counter()
            claimed, images = workflow.get_annotation_batch(
                project, strategy="auto", limit=batch_size, max_images=int(args.max_images),
                max_bytes=int(args.max_bytes), model=args.model or None, run_id=run_id,
            )
            record(
                "get_annotation_batch", started, claimed, sum(len(b) for b in images),
                extra={"images": len(images), "claimed": claimed.get("claimed")},
            )
            if not claimed["items"]:
                break
            batch_groups += 1
            group_started = time.perf_counter()
            claimed_items = claimed["items"]
            states: dict[str, dict[str, Any]] = {}
            for entry in claimed_items:
                item_id = entry["item_id"]
                states[item_id] = {
                    "entry": entry,
                    "images": len(entry.get("images", [])),
                    "image_bytes": sum(
                        int(meta.get("image_bytes", 0))
                        for meta in claimed.get("images", [])
                        if meta.get("item_id") == item_id
                    ),
                    "pending": list(entry.get("pending_images", [])),
                    "preview_bytes": 0,
                    "revision_no": None,
                }

            # 1) pending_images 跨条目合并补取：每次最多 12 个区域请求。
            pending_queue: list[dict[str, Any]] = []
            for entry in claimed_items:
                item_id = entry["item_id"]
                for p in states[item_id]["pending"]:
                    pending_queue.append({
                        "item_id": item_id,
                        "claim_id": entry["claim_id"],
                        "region": p["region"],
                        "max_side": p.get("max_side"),
                        "grid": False,
                    })
            while pending_queue:
                chunk, pending_queue = pending_queue[:12], pending_queue[12:]
                started = time.perf_counter()
                viewed, vimages = workflow.view_regions_batch(project, chunk, max_bytes=int(args.max_bytes))
                record(
                    "view_regions_batch", started, viewed, sum(len(b) for b in vimages),
                    extra={
                        "item_ids": sorted({req["item_id"] for req in chunk}),
                        "requested": len(chunk), "returned": len(vimages),
                    },
                )
                for meta in viewed.get("images", []):
                    iid = meta.get("item_id")
                    raw_idx = meta.get("image_index")
                    idx = int(raw_idx) if isinstance(raw_idx, int) else -1
                    if iid in states and 0 <= idx < len(vimages):
                        states[iid]["images"] += 1
                        states[iid]["image_bytes"] += len(vimages[idx])
                for res in viewed["results"]:
                    if res.get("ok"):
                        continue
                    code = (res.get("error") or {}).get("code")
                    if code == "BUDGET_EXCEEDED":
                        retry_req = chunk[res["index"]]
                        started = time.perf_counter()
                        retry_payload, retry_images = workflow.view_regions_batch(
                            project, [retry_req], max_bytes=min(64_000_000, max(int(args.max_bytes), 8_000_000))
                        )
                        record(
                            "view_regions_batch_retry", started, retry_payload,
                            sum(len(b) for b in retry_images),
                            extra={"item_ids": [retry_req["item_id"]]},
                        )
                        retry_res = retry_payload["results"][0]
                        if not retry_res.get("ok"):
                            raise RuntimeError(
                                f"view retry failed for {retry_req['item_id']}: {retry_res.get('error')}"
                            )
                        states[retry_req["item_id"]]["images"] += len(retry_images)
                        states[retry_req["item_id"]]["image_bytes"] += sum(len(b) for b in retry_images)
                        continue
                    raise RuntimeError(
                        f"view_regions_batch failed for {res.get('item_id')}: {res.get('error')}"
                    )

            # 2) 整组一次 preview_batch（1-8 项；组宽 <= batch_size <= 4）。
            preview_requests = [
                {
                    "item_id": entry["item_id"], "claim_id": entry["claim_id"],
                    "objects": [], "include_image": bool(args.preview_image),
                }
                for entry in claimed_items
            ]
            started = time.perf_counter()
            prev_payload, prev_images = workflow.preview_batch(
                project, preview_requests, include_image=bool(args.preview_image), max_bytes=int(args.max_bytes)
            )
            record(
                "preview_batch", started, prev_payload, sum(len(b) for b in prev_images),
                extra={
                    "item_ids": [entry["item_id"] for entry in claimed_items],
                    "requested": len(preview_requests), "returned": len(prev_images),
                },
            )
            for meta in prev_payload.get("images", []):
                iid = meta.get("item_id")
                idx = meta.get("image_index")
                if iid in states and isinstance(idx, int) and 0 <= idx < len(prev_images):
                    states[iid]["preview_bytes"] += len(prev_images[idx])
            for res in prev_payload["results"]:
                iid = res.get("item_id")
                if not res.get("ok"):
                    raise RuntimeError(f"preview failed for {iid}: {res.get('error')}")
                evidence = res.get("evidence") or {}
                if not evidence.get("coverage_complete"):
                    raise RuntimeError(
                        f"coverage incomplete for {iid}: {evidence.get('low_resolution_views')}"
                    )
                if not res.get("can_submit"):
                    raise RuntimeError(f"preview cannot submit for {iid}: {evidence}")

            # 3) 整组一次 submit_batch（1-8 项）。
            submit_requests = [
                {
                    "item_id": entry["item_id"], "claim_id": entry["claim_id"],
                    "expected_revision": entry["current_revision"],
                    "submission_id": f"{run_id}-{entry['item_id']}-0",
                    "objects": [], "notes": "benchmark baseline",
                }
                for entry in claimed_items
            ]
            started = time.perf_counter()
            submitted = workflow.submit_batch(project, submit_requests)
            record(
                "submit_batch", started, submitted,
                extra={
                    "item_ids": [entry["item_id"] for entry in claimed_items],
                    "requested": len(submit_requests), "succeeded": submitted.get("succeeded"),
                },
            )
            for res in submitted["results"]:
                iid = res.get("item_id")
                if not res.get("ok"):
                    raise RuntimeError(f"submit failed for {iid}: {res.get('error')}")
                if iid in states:
                    states[iid]["revision_no"] = res["revision_no"]
            group_wall_ms = round((time.perf_counter() - group_started) * 1000.0, 3)
            group_calls = len(calls) - group_call_start
            for entry in claimed_items:
                item_id = entry["item_id"]
                state = states[item_id]
                item_results.append({
                    "item_id": item_id, "width": entry["width"], "height": entry["height"],
                    "wall_ms": group_wall_ms, "calls": group_calls, "calls_attribution": "shared_group",
                    "images": state["images"], "image_bytes": state["image_bytes"],
                    "preview_bytes": state["preview_bytes"], "revision_no": state["revision_no"],
                })

    if args.protocol == "batch":
        run_batch()
    else:
        run_single()
    total_wall_ms = round((time.perf_counter() - total_started) * 1000.0, 3)
    item_ids = [r["item_id"] for r in item_results]
    call_walls = [float(c["wall_ms"]) for c in calls]
    item_walls = [float(r["wall_ms"]) for r in item_results]
    total_image_bytes = sum(int(r["image_bytes"]) for r in item_results)
    summary = {
        "ok": True,
        "run_id": run_id,
        "protocol": args.protocol,
        "batch_size": int(args.batch_size) if args.protocol == "batch" else 1,
        "model": args.model or None,
        "prompt_version": args.prompt_version or None,
        "items_processed": len(item_results),
        "total_wall_ms": total_wall_ms,
        "total_calls": len(calls),
        "call_counts": _counts(c["call"] for c in calls),
        "batch_groups": batch_groups if args.protocol == "batch" else None,
        "total_images": sum(int(r["images"]) for r in item_results),
        "total_image_bytes": total_image_bytes,
        "total_preview_bytes": sum(int(r.get("preview_bytes", 0)) for r in item_results),
        "avg_calls_per_item": round(len(calls) / len(item_results), 3) if item_results else None,
        "avg_images_per_item": round(sum(int(r["images"]) for r in item_results) / len(item_results), 3) if item_results else None,
        "avg_image_bytes_per_item": round(total_image_bytes / len(item_results), 1) if item_results else None,
        "item_wall_ms": {
            "p50": _percentile(item_walls, 0.5), "p95": _percentile(item_walls, 0.95),
            "mean": round(sum(item_walls) / len(item_walls), 3) if item_walls else None,
        },
        "call_wall_ms": {
            "p50": _percentile(call_walls, 0.5), "p95": _percentile(call_walls, 0.95),
            "mean": round(sum(call_walls) / len(call_walls), 3) if call_walls else None,
        },
        "server_events": _event_summary(project, item_ids),
        "client_metrics": {
            "model_input_tokens": None,
            "model_output_tokens": None,
            "estimated_cost_usd": None,
            "note": "客户端 Token/费用在脚本中拿不到，按方案记为 null，不能记零或按像素估算。",
        },
    }
    manifest_hash = hashlib.sha256(Path(args.manifest).read_bytes()).hexdigest()
    run_meta = {
        "run_id": run_id,
        "created_at": _now_iso(),
        "project": cfg.name,
        "guideline_version": cfg.guideline_version,
        "contract_version": cfg.contract_version,
        "git_commit": _git_commit(),
        "manifest": str(Path(args.manifest).resolve()),
        "manifest_sha256": manifest_hash,
        "protocol": args.protocol,
        "batch_size": int(args.batch_size) if args.protocol == "batch" else 1,
        "max_images": int(args.max_images),
        "max_bytes": int(args.max_bytes),
        "preview_image": bool(args.preview_image),
        "batch_merge": args.protocol == "batch",
        "model": args.model or None,
        "prompt_version": args.prompt_version or None,
        "config": cfg.model_dump(mode="json"),
        "token_counts_available": False,
        "cost_available": False,
    }
    _write_jsonl(out_dir / "calls.jsonl", calls)
    _write_jsonl(out_dir / "items.jsonl", item_results)
    _write_json(out_dir / "run.json", run_meta)
    _write_json(out_dir / "summary.json", summary)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="benchmark_baseline", description="atlabel fixed benchmark set and baseline runner")
    sub = parser.add_subparsers(dest="command", required=True)
    p_freeze = sub.add_parser("freeze", help="write a deterministic manifest from a project's queued/rework items")
    p_freeze.add_argument("--project", required=True)
    p_freeze.add_argument("--manifest", required=True)
    p_freeze.add_argument("--limit", type=int, default=0, help="0 = all queued/rework items")
    p_freeze.add_argument("--seed", default="atlabel-benchmark-v1")
    p_freeze.set_defaults(func=cmd_freeze)

    p_run = sub.add_parser("run", help="run the strict benchmark protocol on a dedicated fresh project matching the manifest")
    p_run.add_argument("--project", required=True)
    p_run.add_argument("--manifest", required=True)
    p_run.add_argument("--run-dir", required=True)
    p_run.add_argument("--protocol", choices=["single", "batch"], default="single")
    p_run.add_argument("--batch-size", type=int, default=4)
    p_run.add_argument("--max-images", type=int, default=16)
    p_run.add_argument("--max-bytes", type=int, default=6_000_000)
    p_run.add_argument("--preview-image", action=argparse.BooleanOptionalAction, default=True)
    p_run.add_argument("--model", default="")
    p_run.add_argument("--prompt-version", default="")
    p_run.add_argument("--run-id", default="")
    p_run.set_defaults(func=cmd_run)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
