import base64
import io
import json

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from atlabel import workflow
from atlabel.api import create_app
from atlabel.contracts import resolve_objects, validate_geometry
from atlabel.errors import AppError
from atlabel.project import create_project

from helpers import box_object, ingest_named, rows, view_all


def raw_with_corners(points, color=0, vehicle=1):
    return {
        "color_id": color,
        "vehicle_id": vehicle,
        "corners": [{"x": x, "y": y, "v": v} for x, y, v in points],
    }


def resolve_one(obj):
    (resolved,) = resolve_objects([obj], {})
    return resolved


def payloads_for(project, event_type):
    evs = rows(project, "SELECT payload_json FROM events WHERE event_type = ? ORDER BY id", event_type)
    return [json.loads(e["payload_json"]) for e in evs]


def test_corner_order_conflict_and_ambiguous_warnings_use_pixel_space():
    good = box_object(0.2, 0.2, 0.6, 0.5, color=1, vehicle=1)
    errs, warns = validate_geometry([resolve_one(good)], 1280, 1024)
    assert errs == [] and warns == []

    # 四角可见但整体旋转 180 度：right 指向 -x 且 down 指向 -y -> 硬错误 CORNER_ORDER_CONFLICT
    rotated = raw_with_corners([(0.6, 0.5, 2), (0.6, 0.2, 2), (0.2, 0.2, 2), (0.2, 0.5, 2)])
    errs, warns = validate_geometry([resolve_one(rotated)], 1280, 1024)
    assert [e["code"] for e in errs] == ["CORNER_ORDER_CONFLICT"]
    assert errs[0]["right"] == [-512.0, 0.0] and errs[0]["down"] == [0.0, -307.2]
    assert "CORNER_ORDER_AMBIGUOUS" not in {w["code"] for w in warns}

    # 明显倾斜：方向向量轴占比低于阈值 -> 告警而非错误
    tilted = raw_with_corners([(0.5, 0.3, 2), (0.2, 0.5, 2), (0.5, 0.7, 2), (0.8, 0.5, 2)])
    errs, warns = validate_geometry([resolve_one(tilted)], 1280, 1024)
    assert errs == []
    amb = [w for w in warns if w["code"] == "CORNER_ORDER_AMBIGUOUS"]
    assert len(amb) == 1 and amb[0]["down_y_cos"] < 0.7

    partial = box_object(0.2, 0.2, 0.6, 0.5, color=1, vehicle=1, v=(0, 2, 2, 2))
    errs, warns = validate_geometry([resolve_one(partial)], 1280, 1024)
    assert errs == []
    assert "CORNER_ORDER_AMBIGUOUS" in {w["code"] for w in warns}

    # 阈值可配置：提高最小方向向量后，正常尺寸也无法验证方向 -> 告警
    errs, warns = validate_geometry([resolve_one(good)], 1280, 1024, corner_min_vector_px=1000.0)
    assert errs == []
    assert "CORNER_ORDER_AMBIGUOUS" in {w["code"] for w in warns}


def test_label_conflict_exact_and_suspect_and_pixel_edge_pairing():
    a = box_object(0.2, 0.2, 0.6, 0.5, color=0, vehicle=5)
    same = box_object(0.2, 0.2, 0.6, 0.5, color=0, vehicle=5)
    conflict = box_object(0.2, 0.2, 0.6, 0.5, color=1, vehicle=5)
    errs, _ = validate_geometry([resolve_one(a), resolve_one(same)], 1280, 1024)
    assert [e["code"] for e in errs] == ["DUPLICATE_OBJECT"]
    errs, warns = validate_geometry([resolve_one(a), resolve_one(conflict)], 1280, 1024)
    assert [e["code"] for e in errs] == ["LABEL_CONFLICT"]
    assert errs[0]["object_index"] == 1 and errs[0]["conflict_index"] == 0
    assert errs[0]["label"] == {"color_id": 1, "vehicle_id": 5}
    assert errs[0]["conflicting_label"] == {"color_id": 0, "vehicle_id": 5}
    assert "LABEL_CONFLICT_SUSPECT" not in {w["code"] for w in warns}

    near = box_object(0.2, 0.2, 0.6 + 2 / 1280, 0.5, color=1, vehicle=5)
    errs, warns = validate_geometry([resolve_one(a), resolve_one(near)], 1280, 1024)
    assert errs == []
    suspect = [w for w in warns if w["code"] == "LABEL_CONFLICT_SUSPECT"]
    assert len(suspect) == 1 and suspect[0]["conflict_index"] == 0
    assert suspect[0]["polygon_iou"] >= 0.9
    assert suspect[0]["mean_corner_distance_px"] <= suspect[0]["short_edge_px"] * 0.10

    # 像素空间：1000x500 图上归一化 0.1 x 0.2 实际是 100x100 像素正方形，不应误报边长配对
    square = box_object(0.4, 0.2, 0.5, 0.4, color=0, vehicle=1)
    errs, warns = validate_geometry([resolve_one(square)], 1000, 500)
    assert errs == []
    assert "EDGE_PAIRING_SUSPECT" not in {w["code"] for w in warns}

    tall = box_object(0.45, 0.45, 0.47, 0.55, color=0, vehicle=1)
    errs, warns = validate_geometry([resolve_one(tall)], 1280, 1024)
    assert errs == []
    pairing = [w for w in warns if w["code"] == "EDGE_PAIRING_SUSPECT"]
    assert len(pairing) == 1 and pairing[0]["left_right_px"] > pairing[0]["top_bottom_px"]
    assert pairing[0]["top_bottom_px"] <= pairing[0]["left_right_px"] * 0.75
    errs, warns = validate_geometry([resolve_one(square)], 1000, 500, edge_pairing_suspect_ratio=2.0)
    assert "EDGE_PAIRING_SUSPECT" in {w["code"] for w in warns}


@pytest.mark.parametrize("w,h", [(640, 480), (1280, 1024)])
def test_view_default_does_not_upsample_and_explicit_max_side_still_zooms(project, tmp_path, w, h):
    ids = ingest_named(project, tmp_path, {"v.jpg": (w, h, (30, 40, 50))})
    item_id = ids["v.jpg"]
    claim = workflow.claim_items(project, kind="first", limit=1)["claims"][0]
    claim_id = claim["claim_id"]

    full, _ = workflow.view_image(project, item_id, claim_id)
    assert (full["out_width"], full["out_height"]) == (w, h)
    assert full["max_side"] == max(w, h) and full["requested_max_side"] is None

    crop, _ = workflow.view_image(project, item_id, claim_id, region=[0.25, 0.25, 0.5, 0.5])
    cw, ch = int(round(w * 0.25)), int(round(h * 0.25))
    assert (crop["out_width"], crop["out_height"]) == (cw, ch)
    assert crop["max_side"] == max(cw, ch) and crop["requested_max_side"] is None

    zoom, _ = workflow.view_image(project, item_id, claim_id, region=[0.25, 0.25, 0.5, 0.5], max_side=1280)
    assert zoom["max_side"] == 1280 and zoom["requested_max_side"] == 1280
    assert max(zoom["out_width"], zoom["out_height"]) == 1280
    assert (zoom["out_width"], zoom["out_height"]) != (cw, ch)


@pytest.mark.parametrize("w,h", [(1280, 1024), (1920, 1080)])
def test_preview_caps_long_side_and_include_image_false_keeps_gate(project, tmp_path, w, h):
    ids = ingest_named(project, tmp_path, {"p.jpg": (w, h, (20, 30, 40))})
    item_id = ids["p.jpg"]
    claim = workflow.claim_items(project, kind="first", limit=1)["claims"][0]
    claim_id = claim["claim_id"]
    view_all(project, item_id, claim_id)
    obj = box_object(0.2, 0.2, 0.6, 0.5, color=1, vehicle=1)

    with_image, data = workflow.preview_annotation(project, item_id, claim_id, [obj])
    assert data is not None
    expected_w = min(1280, w)
    expected_h = int(round(h * expected_w / w))
    assert (with_image["out_width"], with_image["out_height"]) == (expected_w, expected_h)
    assert Image.open(io.BytesIO(data)).size == (expected_w, expected_h)
    assert with_image["image_included"] is True and with_image["image_bytes"] == len(data) > 0
    assert with_image["can_submit"] is True

    summary, no_data = workflow.preview_annotation(project, item_id, claim_id, [obj], include_image=False)
    assert no_data is None
    assert summary["image_included"] is False and summary["image_bytes"] == 0
    assert (summary["out_width"], summary["out_height"]) == (expected_w, expected_h)
    assert summary["objects_digest"] == with_image["objects_digest"]
    assert summary["can_submit"] is True and summary["errors"] == []

    previews = rows(project, "SELECT * FROM previews WHERE claim_id = ? ORDER BY id", claim_id)
    assert len(previews) == 2 and previews[-1]["objects_digest"] == summary["objects_digest"]
    payloads = payloads_for(project, "preview_rendered")
    assert payloads[0]["include_image"] is True and payloads[0]["image_bytes"] == len(data)
    assert payloads[1]["include_image"] is False and payloads[1]["image_bytes"] == 0
    assert all("render_ms" in p and "total_ms" in p and "out" in p for p in payloads)

    res = workflow.submit_annotation(project, item_id, claim_id, 0, "p0-prev-1", [obj])
    assert res["ok"] is True and res["revision_no"] == 1


def test_low_resolution_views_do_not_count_and_report_retry(project, tmp_path):
    ids = ingest_named(project, tmp_path, {"lr.jpg": (1280, 1024, (50, 60, 70))})
    item_id = ids["lr.jpg"]
    claim = workflow.claim_items(project, kind="first", limit=1)["claims"][0]
    claim_id = claim["claim_id"]
    plan = workflow.get_scan_plan(project, item_id)
    assert plan["required_long_side"]["full"] == 1280 and plan["required_long_side"]["tile_target"] == 800

    full_low, _ = workflow.view_image(project, item_id, claim_id, max_side=800)
    cov = full_low["coverage"]
    assert cov["full_viewed"] is False and cov["full_required_long_side"] == 1280
    assert cov["tiles_missing"] == [0, 1, 2, 3]
    assert len(cov["low_resolution_views"]) == 1
    low_full = cov["low_resolution_views"][0]
    assert low_full["tile_index"] is None and low_full["is_full"] is True
    assert low_full["actual_long_side"] == 800 and low_full["required_long_side"] == 1280
    assert low_full["retry_max_side"] == 1280
    assert (full_low["out_width"], full_low["out_height"]) == (800, 640)

    for tile in plan["tiles"]:
        payload, _ = workflow.view_image(project, item_id, claim_id, region=tile["region"], max_side=400)
        assert (payload["out_width"], payload["out_height"]) == (400, 400)
    cov = payload["coverage"]
    assert cov["coverage_complete"] is False and cov["tiles_missing"] == [0, 1, 2, 3]
    assert len(cov["low_resolution_views"]) == 5
    assert cov["low_resolution_views"][0]["tile_index"] is None
    for entry in cov["low_resolution_views"][1:]:
        assert entry["is_full"] is False
        assert entry["actual_long_side"] == 400 and entry["required_long_side"] == 800
        assert entry["retry_max_side"] == 800
        assert entry["region"] == plan["tiles"][entry["tile_index"]]["region"]

    obj = box_object(0.2, 0.2, 0.6, 0.5, color=1, vehicle=1)
    preview, _ = workflow.preview_annotation(project, item_id, claim_id, [obj])
    assert preview["errors"] == [] and preview["can_submit"] is False
    assert preview["evidence"]["coverage_complete"] is False
    assert len(preview["evidence"]["low_resolution_views"]) == 5

    with pytest.raises(AppError) as cov_err:
        workflow.submit_annotation(project, item_id, claim_id, 0, "lr-1", [obj])
    assert cov_err.value.code == "COVERAGE_INCOMPLETE"
    assert len(cov_err.value.details["low_resolution_views"]) == 5
    assert "retry_max_side" in cov_err.value.fix

    # 只补 tile0，更低清晰度记录被更高记录替代，tile0 从 missing/low 中消失
    retry0, _ = workflow.view_image(project, item_id, claim_id, region=plan["tiles"][0]["region"], max_side=800)
    cov = retry0["coverage"]
    assert cov["tiles_missing"] == [1, 2, 3]
    assert [e["tile_index"] for e in cov["low_resolution_views"]] == [None, 1, 2, 3]

    for tile in plan["tiles"][1:]:
        workflow.view_image(project, item_id, claim_id, region=tile["region"], max_side=800)
    full_ok, _ = workflow.view_image(project, item_id, claim_id)
    cov = full_ok["coverage"]
    assert cov["coverage_complete"] is True and cov["tiles_missing"] == []
    assert cov["low_resolution_views"] == [] and cov["full_viewed"] is True

    res = workflow.submit_annotation(project, item_id, claim_id, 0, "lr-1", [obj])
    assert res["ok"] is True and res["revision_no"] == 1


def test_events_record_timing_and_byte_metrics(project, tmp_path):
    ids = ingest_named(project, tmp_path, {"m.jpg": (640, 480, (60, 70, 80))})
    item_id = ids["m.jpg"]
    claim = workflow.claim_items(project, kind="first", limit=1)["claims"][0]
    claim_id = claim["claim_id"]
    view, img = workflow.view_image(project, item_id, claim_id)
    obj = box_object(0.2, 0.2, 0.6, 0.5, color=1, vehicle=1)
    workflow.preview_annotation(project, item_id, claim_id, [obj])
    workflow.submit_annotation(project, item_id, claim_id, 0, "metrics-1", [obj])

    claimed = payloads_for(project, "claimed")[0]
    assert claimed["claim_ms"] >= 0
    view_ev = payloads_for(project, "view_created")[0]
    assert view_ev["view_id"] == view["view_id"] and view_ev["image_bytes"] == len(img)
    assert view_ev["render_ms"] >= 0 and view_ev["total_ms"] >= view_ev["render_ms"]
    assert view_ev["max_side"] == 640 and view_ev["requested_max_side"] is None
    prev_ev = payloads_for(project, "preview_rendered")[0]
    assert prev_ev["image_bytes"] > 0 and prev_ev["render_ms"] >= 0 and prev_ev["total_ms"] >= 0
    sub_ev = payloads_for(project, "submitted")[0]
    assert sub_ev["label_bytes"] > 0 and sub_ev["total_ms"] >= 0 and sub_ev["since_claim_ms"] >= 0


def test_get_annotation_batch_image_count_budget_and_events(project, tmp_path):
    ids = ingest_named(project, tmp_path, {"big.jpg": (1280, 1024, (70, 80, 90))})
    payload, images = workflow.get_annotation_batch(
        project, strategy="first", limit=1, max_images=3, max_bytes=6_000_000,
        actor="batch-agent", model="m", run_id="r",
    )
    assert payload["ok"] is True and payload["claimed"] == 1
    assert payload["batch_id"]
    item = payload["items"][0]
    assert item["item_id"] == ids["big.jpg"] and item["error"] is None
    assert item["scan_plan"]["tile_count"] == 4 and item["scan_plan"]["required_long_side"]["tile_target"] == 800
    assert len(payload["images"]) == len(images) == 3
    assert [m["image_index"] for m in payload["images"]] == [0, 1, 2]
    assert [im[:2] for im in images] == [b"\xff\xd8"] * 3
    assert len(item["images"]) == 3 and len(item["pending_images"]) == 2
    assert {p["reason"] for p in item["pending_images"]} == {"image_count_budget"}
    assert item["coverage_complete"] is False and item["image_budget_complete"] is False
    assert payload["budget"]["returned_images"] == 3 and payload["budget"]["truncated"] is True
    assert payload["budget"]["remaining_images"] == 2
    assert payload["timing"]["total_ms"] >= 0 and payload["timing"]["render_ms"] >= 0
    events = payloads_for(project, "batch_claimed")
    assert len(events) == 1 and events[0]["batch_id"] == payload["batch_id"]
    assert events[0]["returned_images"] == 3 and events[0]["pending_images"] == 2
    assert events[0]["returned_bytes"] == sum(len(im) for im in images)
    assert payloads_for(project, "claimed")[0]["batch_id"] == payload["batch_id"]
    detail = workflow.get_item(project, item["item_id"])
    assert detail["claims"][0]["actor"] == "batch-agent" and detail["claims"][0]["run_id"] == "r"


def test_get_annotation_batch_byte_budget_never_records_unreturned_views(project, tmp_path):
    ids = ingest_named(project, tmp_path, {"big.jpg": (1280, 1024, (70, 80, 90))})
    payload, images = workflow.get_annotation_batch(project, strategy="first", limit=1, max_bytes=1)
    assert images == [] and payload["images"] == []
    item = payload["items"][0]
    assert item["item_id"] == ids["big.jpg"] and item["error"] is None
    assert len(item["pending_images"]) == 5 and {p["reason"] for p in item["pending_images"]} == {"byte_budget"}
    assert item["coverage"] is None and item["coverage_complete"] is False and item["low_resolution_views"] == []
    assert payload["budget"]["returned_bytes"] == 0 and payload["budget"]["remaining_images"] == 5
    views = rows(project, "SELECT * FROM views WHERE claim_id = ?", item["claim_id"])
    assert views == []


def test_get_annotation_batch_isolates_render_failure(project, tmp_path):
    ids = ingest_named(project, tmp_path, {"a.jpg": (640, 480, (10, 20, 30)), "b.jpg": (640, 480, (40, 50, 60))})
    items = rows(project, "SELECT item_id, rel_path FROM items ORDER BY item_id")
    broken_id = items[0]["item_id"]
    project.image_path(items[0]["rel_path"]).write_bytes(b"not a jpeg")

    payload, images = workflow.get_annotation_batch(project, strategy="first", limit=2, max_bytes=6_000_000)
    assert payload["claimed"] == 2 and len(images) == 1
    by_id = {it["item_id"]: it for it in payload["items"]}
    assert set(by_id) == set(ids.values())
    bad, good = by_id[broken_id], next(it for iid, it in by_id.items() if iid != broken_id)
    assert bad["error"]["code"] == "INTERNAL" and bad["coverage_complete"] is False
    assert len(bad["pending_images"]) == 1 and bad["pending_images"][0]["reason"] == "render_error"
    assert bad["error"]["fix"] and bad["image_budget_complete"] is False
    assert good["error"] is None and good["coverage_complete"] is True
    assert good["image_budget_complete"] is True and len(good["images"]) == 1


def test_view_regions_batch_isolation_and_byte_budget(project, tmp_path):
    ids = ingest_named(project, tmp_path, {"v.jpg": (640, 480, (20, 40, 60))})
    item_id = ids["v.jpg"]
    claim = workflow.claim_items(project, kind="first", limit=1)["claims"][0]
    claim_id = claim["claim_id"]

    with pytest.raises(AppError) as too_many:
        workflow.view_regions_batch(project, [{"item_id": item_id, "claim_id": claim_id}] * 13)
    assert too_many.value.code == "INVALID_ARGUMENT"
    with pytest.raises(AppError) as bad_bytes:
        workflow.view_regions_batch(project, [{"item_id": item_id, "claim_id": claim_id}], max_bytes=0)
    assert bad_bytes.value.code == "INVALID_ARGUMENT"

    payload, images = workflow.view_regions_batch(project, [
        {"item_id": item_id, "claim_id": claim_id},
        {"item_id": "nope", "claim_id": claim_id},
        {"item_id": item_id, "claim_id": claim_id, "region": [0.5, 0.5, 0.4, 0.6]},
    ])
    assert payload["ok"] is True and payload["succeeded"] == 1 and payload["failed"] == 2
    assert len(images) == 1 and len(payload["images"]) == 1
    assert payload["results"][0]["ok"] is True and payload["results"][0]["image_index"] == 0
    assert payload["results"][0]["coverage"]["coverage_complete"] is True
    assert payload["results"][1]["ok"] is False and payload["results"][1]["error"]["code"] == "NOT_FOUND"
    assert payload["results"][2]["error"]["code"] == "VIEW_INVALID"
    assert payload["timing"]["render_ms"] >= 0 and payload["timing"]["total_ms"] >= 0
    ev = payloads_for(project, "batch_viewed")[-1]
    assert ev["batch_id"] == payload["batch_id"] and ev["returned_images"] == 1
    assert ev["returned_bytes"] == len(images[0]) and ev["succeeded"] == 1
    assert ev["requested"] == 3 and ev["budget_limited"] == 0

    small_req = {"item_id": item_id, "claim_id": claim_id, "region": [0.0, 0.0, 0.25, 0.25], "max_side": 256}
    big_req = {"item_id": item_id, "claim_id": claim_id, "max_side": 1280}
    full, full_images = workflow.view_regions_batch(project, [small_req, big_req], max_bytes=6_000_000)
    small_bytes = full["images"][0]["image_bytes"]
    big_bytes = full["images"][1]["image_bytes"]
    assert small_bytes == len(full_images[0]) and big_bytes == len(full_images[1])
    assert small_bytes < big_bytes

    partial, partial_images = workflow.view_regions_batch(project, [small_req, big_req], max_bytes=small_bytes)
    assert len(partial_images) == 1 and partial["succeeded"] == 1 and partial["failed"] == 1
    assert partial["results"][0]["ok"] is True
    denied = partial["results"][1]
    assert denied["ok"] is False and denied["error"]["code"] == "BUDGET_EXCEEDED"
    assert denied["budget_limited"] is True and denied["error"]["details"]["max_bytes"] == small_bytes
    assert partial["budget"]["truncated"] is True and partial["budget"]["remaining_requests"] == 1

    views_before = len(rows(project, "SELECT view_id FROM views WHERE claim_id = ?", claim_id))
    none_payload, none_images = workflow.view_regions_batch(project, [small_req], max_bytes=1)
    assert none_images == [] and none_payload["results"][0]["error"]["code"] == "BUDGET_EXCEEDED"
    assert len(rows(project, "SELECT view_id FROM views WHERE claim_id = ?", claim_id)) == views_before


def test_preview_batch_and_submit_batch_flow_idempotency_and_isolation(project, tmp_path):
    ids = ingest_named(project, tmp_path, {"a.jpg": (640, 480, (10, 20, 30)), "b.jpg": (640, 480, (40, 50, 60))})
    claimed, images = workflow.get_annotation_batch(project, strategy="first", limit=2, max_bytes=6_000_000)
    assert claimed["claimed"] == 2 and len(images) == 2
    item_a, item_b = claimed["items"]
    obj = box_object(0.2, 0.2, 0.6, 0.5, color=1, vehicle=1)

    with pytest.raises(AppError) as too_many:
        workflow.preview_batch(project, [{"item_id": item_a["item_id"], "claim_id": item_a["claim_id"], "objects": [obj]}] * 9)
    assert too_many.value.code == "INVALID_ARGUMENT"
    with pytest.raises(AppError) as too_many_sub:
        workflow.submit_batch(project, [{}] * 9)
    assert too_many_sub.value.code == "INVALID_ARGUMENT"

    prev, prev_images = workflow.preview_batch(project, [
        {"item_id": item_a["item_id"], "claim_id": item_a["claim_id"], "objects": [obj]},
        {"item_id": "nope", "claim_id": "nope", "objects": []},
        {"item_id": item_b["item_id"], "claim_id": item_b["claim_id"], "objects": [obj], "include_image": False},
    ])
    assert prev["succeeded"] == 2 and prev["failed"] == 1
    r0, r1, r2 = prev["results"]
    assert r0["ok"] is True and r0["image_included"] is True and r0["image_index"] == 0 and r0["can_submit"] is True
    assert len(prev_images) == 1 and prev["images"][0]["request_index"] == 0
    assert r1["ok"] is False and r1["error"]["code"] == "NOT_FOUND" and r1["index"] == 1
    assert r2["ok"] is True and r2["image_included"] is False and r2["image_index"] is None and r2["can_submit"] is True
    assert r2["objects_digest"] == r0["objects_digest"]
    assert payloads_for(project, "batch_previewed")[-1]["returned_images"] == 1

    submits = [
        {"item_id": item_a["item_id"], "claim_id": item_a["claim_id"], "expected_revision": 0, "submission_id": "batch-a-1", "objects": [obj]},
        {"item_id": "nope", "claim_id": "nope", "expected_revision": 0, "submission_id": "batch-x", "objects": []},
        {"item_id": item_b["item_id"], "claim_id": item_b["claim_id"], "expected_revision": 0, "submission_id": "batch-b-1", "objects": [obj], "notes": "batch"},
    ]
    first = workflow.submit_batch(project, submits)
    assert first["succeeded"] == 2 and first["failed"] == 1
    assert first["results"][0]["ok"] is True and first["results"][0]["revision_no"] == 1
    assert first["results"][1]["ok"] is False and first["results"][1]["error"]["code"] == "NOT_FOUND"
    assert first["results"][1]["submission_id"] == "batch-x"
    assert first["results"][2]["ok"] is True and first["results"][2]["notes"] == "batch"
    assert first["results"][0]["objects_digest"] == r0["objects_digest"]

    replay = workflow.submit_batch(project, submits)
    assert replay["results"] == first["results"]
    assert rows(project, "SELECT COUNT(*) AS n FROM revisions")[0]["n"] == 2
    statuses = {r["item_id"]: r["status"] for r in rows(project, "SELECT item_id, status FROM items")}
    assert statuses == {ids["a.jpg"]: "pending_review", ids["b.jpg"]: "pending_review"}

    changed = [dict(submits[0], notes="changed")]
    conflict = workflow.submit_batch(project, changed)
    assert conflict["results"][0]["ok"] is False
    assert conflict["results"][0]["error"]["code"] == "SUBMISSION_CONFLICT"
    ev = payloads_for(project, "batch_submitted")[-1]
    assert ev["succeeded"] == 0 and ev["submission_ids"] == ["batch-a-1"] and ev["total_ms"] >= 0


def test_preview_batch_omits_image_over_budget_but_keeps_digest(project, tmp_path):
    ids = ingest_named(project, tmp_path, {"a.jpg": (640, 480, (10, 20, 30))})
    claimed, _ = workflow.get_annotation_batch(project, strategy="first", limit=1)
    item = claimed["items"][0]
    assert item["coverage_complete"] is True
    obj = box_object(0.2, 0.2, 0.6, 0.5, color=1, vehicle=1)
    prev, images = workflow.preview_batch(
        project, [{"item_id": item["item_id"], "claim_id": item["claim_id"], "objects": [obj]}],
        max_bytes=1,
    )
    assert images == [] and prev["images"] == []
    result = prev["results"][0]
    assert result["ok"] is True and result["can_submit"] is True
    assert result["image_included"] is False and result["image_index"] is None
    assert result["image_omitted_reason"] == "byte_budget"
    assert result["rendered_image_bytes"] > 0 and result["image_bytes"] == 0
    assert result["rendered_image_bytes"] > 1
    assert prev["budget"]["images_omitted_for_budget"] == 1 and prev["budget"]["truncated"] is True
    res = workflow.submit_annotation(project, item["item_id"], item["claim_id"], 0, "omit-1", [obj])
    assert res["ok"] is True and res["revision_no"] == 1


def test_api_batch_routes_schema_and_include_image_false(project, tmp_path):
    ids = ingest_named(project, tmp_path, {"a.jpg": (640, 480, (10, 20, 30))})
    item_id = ids["a.jpg"]
    obj = box_object(0.2, 0.2, 0.6, 0.5, color=1, vehicle=1)
    app = create_app(project, mount_mcp=False)
    with TestClient(app) as client:
        schema = client.get("/api/schema").json()
        assert "灯条短边中点" in schema["corner_semantics"]
        assert schema["batch_limits"] == {
            "claim_items": 4, "view_regions": 12, "preview_items": 8, "submit_items": 8,
            "default_max_images": 16, "default_max_bytes": 6_000_000,
        }
        for code in ("BUDGET_EXCEEDED", "CORNER_ORDER_CONFLICT", "LABEL_CONFLICT"):
            assert code in schema["error_codes"]

        claimed = client.post("/api/batches/claim", json={"strategy": "first", "limit": 1})
        assert claimed.status_code == 200
        body = claimed.json()
        assert body["claimed"] == 1 and len(body["images_base64"]) == 1 == len(body["images"])
        item = body["items"][0]
        assert item["coverage_complete"] is True
        assert Image.open(io.BytesIO(base64.b64decode(body["images_base64"][0]))).size == (640, 480)

        preview = client.post("/api/items/" + item_id + "/preview", json={"claim_id": item["claim_id"], "objects": [obj], "include_image": False})
        assert preview.status_code == 200
        pbody = preview.json()
        assert pbody["ok"] is True and pbody["image_included"] is False
        assert "image_base64" not in pbody and pbody["can_submit"] is True

        views = client.post("/api/batches/views", json={"requests": [{"item_id": item_id, "claim_id": item["claim_id"]}]})
        assert views.status_code == 200
        vbody = views.json()
        assert len(vbody["images_base64"]) == 1 and vbody["results"][0]["ok"] is True

        prevs = client.post("/api/batches/previews", json={
            "requests": [{"item_id": item_id, "claim_id": item["claim_id"], "objects": [obj]}],
            "include_image": False,
        })
        assert prevs.status_code == 200
        prev_body = prevs.json()
        assert prev_body["images_base64"] == [] and prev_body["results"][0]["can_submit"] is True

        submitted = client.post("/api/batches/submits", json={"requests": [{
            "item_id": item_id, "claim_id": item["claim_id"], "expected_revision": 0,
            "submission_id": "api-batch-1", "objects": [obj],
        }]})
        assert submitted.status_code == 200 and submitted.json()["succeeded"] == 1

        assert client.post("/api/batches/previews", json={"requests": [{}] * 9}).status_code == 422
        assert client.post("/api/batches/views", json={"requests": [{}] * 13}).status_code == 422
        assert client.post("/api/batches/submits", json={"requests": [{}] * 9}).status_code == 422
        assert client.post("/api/batches/claim", json={"max_images": 0}).status_code == 422

