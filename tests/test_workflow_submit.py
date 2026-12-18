import io

import pytest
from PIL import Image

from atlabel import workflow
from atlabel.errors import AppError
from atlabel.project import save_config

from helpers import box_object, claim_first, force_reject, ingest_named, rows, view_all


def small_object():
    # 1280x1024 上 24x20 px 的目标（原图长边 24 < 48）
    return box_object(600 / 1280, 400 / 1024, 624 / 1280, 420 / 1024, color=0, vehicle=5)


def test_preview_submit_idempotency_and_revision(project, tmp_path):
    item_id, claim_id = claim_first(project, tmp_path)
    obj = box_object(400 / 1280, 300 / 1024, 560 / 1280, 400 / 1024, color=1, vehicle=3)

    payload, preview_bytes = workflow.preview_annotation(project, item_id, claim_id, [obj])
    assert payload["ok"] is True and payload["errors"] == [] and payload["warnings"] == []
    assert payload["can_submit"] is False
    assert payload["evidence"]["coverage_complete"] is False
    assert payload["evidence"]["tiles_missing"] == [0, 1, 2, 3]
    assert payload["evidence"]["small_objects_ok"] is True
    assert Image.open(io.BytesIO(preview_bytes)).size == (1280, 1024)
    digest = payload["objects_digest"]
    assert payload["preview_digest"] == digest
    assert payload["objects"][0]["bbox"] == [0.3125, 0.292969, 0.4375, 0.390625]

    with pytest.raises(AppError) as cov:
        workflow.submit_annotation(project, item_id, claim_id, 0, "sub-1", [obj])
    assert cov.value.code == "COVERAGE_INCOMPLETE"
    assert cov.value.details["full_viewed"] is False
    assert cov.value.details["tiles_missing"] == [0, 1, 2, 3]
    assert rows(project, "SELECT COUNT(*) AS n FROM revisions")[0]["n"] == 0

    view_all(project, item_id, claim_id)
    res = workflow.submit_annotation(project, item_id, claim_id, 0, "sub-1", [obj], notes="ok")
    assert res["ok"] is True and res["revision_no"] == 1 and res["status"] == "pending_review"
    assert res["objects_digest"] == digest
    assert res["warnings"] == []
    assert len(res["label_lines"]) == 1
    tokens = res["label_lines"][0].split()
    assert len(tokens) == 18 and tokens[0] == "1" and tokens[1] == "3"

    replay = workflow.submit_annotation(project, item_id, claim_id, 0, "sub-1", [obj], notes="ok")
    assert replay == res
    assert rows(project, "SELECT COUNT(*) AS n FROM revisions")[0]["n"] == 1

    with pytest.raises(AppError) as conflict:
        workflow.submit_annotation(project, item_id, claim_id, 0, "sub-1", [obj], notes="changed")
    assert conflict.value.code == "SUBMISSION_CONFLICT"

    with pytest.raises(AppError) as closed:
        workflow.submit_annotation(project, item_id, claim_id, 1, "sub-2", [obj])
    assert closed.value.code == "CLAIM_LOST"

    item = rows(project, "SELECT * FROM items WHERE item_id = ?", item_id)[0]
    assert item["status"] == "pending_review" and item["current_revision"] == 1
    assert item["rejection_count"] == 0
    assert rows(project, "SELECT status FROM claims WHERE claim_id = ?", claim_id)[0]["status"] == "submitted"
    detail = workflow.get_item(project, item_id)
    assert detail["active_revision"]["revision_no"] == 1
    assert detail["active_revision"]["notes"] == "ok"
    assert detail["active_revision"]["content_hash"] == res["revision_hash"]
    assert detail["active_revision"]["object_count"] == 1


def test_geometry_object_errors_and_duplicate_gate(project, tmp_path):
    item_id, claim_id = claim_first(project, tmp_path)
    view_all(project, item_id, claim_id)

    with pytest.raises(AppError) as bad_color:
        workflow.preview_annotation(project, item_id, claim_id, [box_object(0.1, 0.1, 0.2, 0.2, color=3)])
    assert bad_color.value.code == "OBJECT_INVALID"
    with pytest.raises(AppError) as bad_view:
        workflow.preview_annotation(project, item_id, claim_id, [box_object(0.1, 0.1, 0.2, 0.2, view_id="missing")])
    assert bad_view.value.code == "OBJECT_INVALID"
    with pytest.raises(AppError) as bad_v:
        workflow.preview_annotation(project, item_id, claim_id, [box_object(0.1, 0.1, 0.2, 0.2, v=(2, 2, 2, 5))])
    assert bad_v.value.code == "OBJECT_INVALID"

    good = box_object(0.2, 0.2, 0.5, 0.5)
    reversed_obj = box_object(0.2, 0.2, 0.5, 0.5)
    reversed_obj["corners"] = [reversed_obj["corners"][i] for i in (0, 3, 2, 1)]
    payload, _ = workflow.preview_annotation(project, item_id, claim_id, [reversed_obj])
    assert payload["errors"] and payload["errors"][0]["code"] == "GEOMETRY_INVALID"
    assert payload["can_submit"] is False and payload["evidence"]["preview_ok"] is False
    with pytest.raises(AppError) as geom:
        workflow.submit_annotation(project, item_id, claim_id, 0, "g-1", [reversed_obj])
    assert geom.value.code == "GEOMETRY_INVALID"

    dup_payload, _ = workflow.preview_annotation(project, item_id, claim_id, [good, good])
    assert "DUPLICATE_OBJECT" in [e["code"] for e in dup_payload["errors"]]
    with pytest.raises(AppError) as dup:
        workflow.submit_annotation(project, item_id, claim_id, 0, "g-2", [good, good])
    assert dup.value.code == "GEOMETRY_INVALID"
    assert "DUPLICATE_OBJECT" in [e["code"] for e in dup.value.details["errors"]]


def test_small_object_zoom_gate_and_warnings(project, tmp_path):
    item_id, claim_id = claim_first(project, tmp_path)
    obj = small_object()
    view_all(project, item_id, claim_id)

    payload, _ = workflow.preview_annotation(project, item_id, claim_id, [obj])
    assert payload["errors"] == []
    assert payload["can_submit"] is False
    ev = payload["evidence"]
    assert ev["coverage_complete"] is True and ev["small_objects_ok"] is False
    bad = ev["insufficient_zoom"]
    assert len(bad) == 1 and bad[0]["object_index"] == 0 and bad[0]["required"] is True
    assert bad[0]["object_long_px"] == pytest.approx(24.0, abs=0.05)
    assert bad[0]["suggested_max_side"] == 256
    min_region = bad[0]["min_region"]

    with pytest.raises(AppError) as zoom_err:
        workflow.submit_annotation(project, item_id, claim_id, 0, "z-1", [obj])
    assert zoom_err.value.code == "INSUFFICIENT_ZOOM"
    assert "15%" in zoom_err.value.fix and "160px" in zoom_err.value.fix and "max_side=256" in zoom_err.value.fix
    assert "15%" not in zoom_err.value.message and "160" not in zoom_err.value.message
    assert zoom_err.value.details["suggested_max_side"] == 256
    zobj = zoom_err.value.details["objects"][0]
    assert zobj["object_index"] == 0 and zobj["required"] is True
    assert zobj["min_region"] == pytest.approx(min_region, abs=1e-6)
    assert zobj["suggested_max_side"] == 256

    # 宽松局部（对象在视图中 141px < 160）仍不合格
    workflow.view_image(project, item_id, claim_id, region=[576 / 1280, 379 / 1024, 678 / 1280, 440 / 1024], max_side=600)
    with pytest.raises(AppError) as still:
        workflow.submit_annotation(project, item_id, claim_id, 0, "z-1", [obj])
    assert still.value.code == "INSUFFICIENT_ZOOM"
    assert still.value.details["objects"][0]["best_view_long_px"] < 160

    # 按 min_region + 建议的最小 max_side（下限 256）重新放大后满足闸门，而不是一律放大到 1600
    zoom, zoom_bytes = workflow.view_image(project, item_id, claim_id, region=min_region, max_side=256)
    assert zoom["region_px"] == [596, 396, 628, 424]
    assert (zoom["out_width"], zoom["out_height"]) == (256, 224)
    assert zoom["max_side"] == 256 and zoom["requested_max_side"] == 256
    assert Image.open(io.BytesIO(zoom_bytes)).size == (256, 224)
    # 用放大视图 view_id 重报角点：局部坐标 = (px - region_px) / region 尺寸
    local_corners = []
    for cx, cy, v in ((600, 400, 2), (600, 420, 2), (624, 420, 2), (624, 400, 2)):
        local_corners.append({"x": round((cx - 596) / 32, 6), "y": round((cy - 396) / 28, 6), "v": v})
    obj_view = {"color_id": 0, "vehicle_id": 5, "view_id": zoom["view_id"], "corners": local_corners}
    payload2, _ = workflow.preview_annotation(project, item_id, claim_id, [obj_view])
    assert payload2["errors"] == [] and payload2["can_submit"] is True
    res = workflow.submit_annotation(project, item_id, claim_id, 0, "z-2", [obj_view])
    assert res["ok"] is True and res["revision_no"] == 1
    submitted = res["objects"][0]
    assert submitted["bbox"][0] == pytest.approx(600 / 1280, abs=2e-6)
    assert submitted["bbox"][2] == pytest.approx(624 / 1280, abs=2e-6)
    assert submitted["bbox"][1] == pytest.approx(400 / 1024, abs=2e-6)
    assert submitted["bbox"][3] == pytest.approx(420 / 1024, abs=2e-6)


def test_insufficient_zoom_error_reflects_configured_thresholds(project, tmp_path):
    project.config.small_object_px = 40
    project.config.small_object_min_view_px = 120
    project.config.small_object_margin = 0.25
    project.config.view_default_max_side = 1024
    project.config.view_max_side = 1280
    project.config.scan.standard_return_long_side = 1024
    project.config.scan.highres_return_long_side = 1280
    project.config.scan.ultra_return_long_side = 1280
    project.config.scan.fine_return_long_side = 1280
    save_config(project)
    item_id, claim_id = claim_first(project, tmp_path)
    obj = small_object()  # 24px < configured 40px
    view_all(project, item_id, claim_id)

    payload, _ = workflow.preview_annotation(project, item_id, claim_id, [obj])
    bad = payload["evidence"]["insufficient_zoom"]
    assert len(bad) == 1 and bad[0]["required"] is True
    assert bad[0]["min_view_px"] == 120
    assert bad[0]["object_long_px"] == pytest.approx(24.0, abs=0.05)
    assert payload["evidence"]["small_objects_ok"] is False and payload["can_submit"] is False

    with pytest.raises(AppError) as zoom_err:
        workflow.submit_annotation(project, item_id, claim_id, 0, "zc-1", [obj])
    err = zoom_err.value
    assert err.code == "INSUFFICIENT_ZOOM"
    assert err.details["small_object_px"] == 40
    assert err.details["min_view_px"] == 120 and err.details["margin"] == 0.25
    assert err.details["suggested_max_side"] == 256
    for token in ["25%", "120px", "max_side=256"]:
        assert token in err.fix
    for stale in ["15%", "1600", "160px"]:
        assert stale not in err.fix and stale not in err.message


def test_preview_required_and_preview_invalidation(project, tmp_path):
    item_id, claim_id = claim_first(project, tmp_path)
    view_all(project, item_id, claim_id)
    a = box_object(0.2, 0.2, 0.4, 0.4)
    b = box_object(0.2, 0.2, 0.4, 0.45)

    with pytest.raises(AppError) as no_prev:
        workflow.submit_annotation(project, item_id, claim_id, 0, "p-1", [a])
    assert no_prev.value.code == "PREVIEW_REQUIRED"
    assert no_prev.value.details["preview"]["reason"] == "NO_PREVIEW"

    workflow.preview_annotation(project, item_id, claim_id, [a])
    with pytest.raises(AppError) as changed:
        workflow.submit_annotation(project, item_id, claim_id, 0, "p-2", [b])
    assert changed.value.code == "PREVIEW_REQUIRED"
    assert changed.value.details["preview"]["reason"] == "OBJECTS_CHANGED_SINCE_PREVIEW"

    workflow.preview_annotation(project, item_id, claim_id, [b])
    res = workflow.submit_annotation(project, item_id, claim_id, 0, "p-3", [b])
    assert res["ok"] is True
    assert res["objects"][0]["bbox"][3] == 0.45


def test_boundary_clamped_target_is_allowed_with_warning(project, tmp_path):
    item_id, claim_id = claim_first(project, tmp_path, name="edge.jpg", w=640, h=480)
    view_all(project, item_id, claim_id)  # 640x480 只有一个分块且等于全图
    obj = box_object(0.0, 0.1, 0.2, 0.5, v=(0, 2, 2, 2))
    payload, _ = workflow.preview_annotation(project, item_id, claim_id, [obj])
    assert payload["errors"] == []
    codes = {w["code"] for w in payload["warnings"]}
    assert "BOUNDARY_CLAMPED" in codes and "FEW_VISIBLE_CORNERS" not in codes
    res = workflow.submit_annotation(project, item_id, claim_id, 0, "edge-1", [obj])
    assert res["ok"] is True and res["warnings"]
    assert "BOUNDARY_CLAMPED" in {w["code"] for w in res["warnings"]}
    stored = workflow.get_item(project, item_id)["active_revision"]
    assert stored["warnings"] == res["warnings"]
    assert stored["objects"][0]["corners"][0]["x"] == 0.0


def test_discard_rules(project, tmp_path):
    ids = ingest_named(project, tmp_path, {"a.jpg": (640, 480, (10, 10, 10)), "b.jpg": (640, 480, (20, 20, 20))})
    a_id, b_id = ids["a.jpg"], ids["b.jpg"]

    first = workflow.claim_items(project, kind="first", limit=1)["claims"][0]
    item_id, claim_id = first["item_id"], first["claim_id"]
    with pytest.raises(AppError) as not_allowed:
        workflow.confirm_discard(project, item_id, claim_id, "NO_ARMOR", "none")
    assert not_allowed.value.code == "DISCARD_NOT_ALLOWED"

    view_all(project, item_id, claim_id)
    workflow.preview_annotation(project, item_id, claim_id, [])
    sub = workflow.submit_annotation(project, item_id, claim_id, 0, f"empty-{item_id}", [])
    assert sub["ok"] is True and sub["revision_no"] == 1 and sub["objects"] == []
    force_reject(project, item_id, "IMAGE_UNUSABLE", "整图没有装甲板", ["NO_ARMOR"])

    with pytest.raises(AppError) as no_claim:
        workflow.confirm_discard(project, item_id, claim_id, "NO_ARMOR", "x")
    assert no_claim.value.code == "CLAIM_LOST"

    rework = workflow.claim_items(project, kind="rework")["claims"][0]
    assert rework["task_type"] == "rework" and rework["last_rejection"]["reason_code"] == "IMAGE_UNUSABLE"
    rc = rework["claim_id"]
    with pytest.raises(AppError) as bad_reason:
        workflow.confirm_discard(project, item_id, rc, "BOGUS", "x")
    assert bad_reason.value.code == "INVALID_ARGUMENT"
    with pytest.raises(AppError) as other_note:
        workflow.confirm_discard(project, item_id, rc, "OTHER")
    assert other_note.value.code == "INVALID_ARGUMENT"
    with pytest.raises(AppError) as cov:
        workflow.confirm_discard(project, item_id, rc, "NO_ARMOR", "确认无装甲板")
    assert cov.value.code == "COVERAGE_INCOMPLETE"
    assert cov.value.details["full_viewed"] is False

    view_all(project, item_id, rc)
    done = workflow.confirm_discard(project, item_id, rc, "NO_ARMOR", "确认无装甲板")
    assert done["ok"] is True and done["status"] == "discarded"
    row = rows(project, "SELECT * FROM items WHERE item_id = ?", item_id)[0]
    assert row["status"] == "discarded" and row["discard_reason"] == "NO_ARMOR" and row["discard_note"] == "确认无装甲板"
    assert rows(project, "SELECT status FROM claims WHERE claim_id = ?", rc)[0]["status"] == "discarded"
    assert rows(project, "SELECT COUNT(*) AS n FROM events WHERE item_id = ? AND event_type = 'discarded'", item_id)[0]["n"] == 1
    with pytest.raises(AppError) as again:
        workflow.confirm_discard(project, item_id, rc, "NO_ARMOR", "重复")
    assert again.value.code == "CLAIM_LOST"

    # 第二张：人工驳回原因不是 IMAGE_UNUSABLE 时禁止丢弃
    other = workflow.claim_items(project, kind="first")["claims"][0]
    o_item, o_claim = other["item_id"], other["claim_id"]
    assert o_item != item_id
    view_all(project, o_item, o_claim)
    obj = box_object(0.2, 0.2, 0.6, 0.6)
    workflow.preview_annotation(project, o_item, o_claim, [obj])
    workflow.submit_annotation(project, o_item, o_claim, 0, "b-sub", [obj])
    force_reject(project, o_item, "BOX_CORNER_ERROR", "角点不准", [])
    r2 = workflow.claim_items(project, kind="rework")["claims"][0]
    view_all(project, o_item, r2["claim_id"])
    with pytest.raises(AppError) as denied:
        workflow.confirm_discard(project, o_item, r2["claim_id"], "NO_ARMOR", "想丢弃")
    assert denied.value.code == "DISCARD_NOT_ALLOWED"
    assert denied.value.details["latest_rejection"]["reason_code"] == "BOX_CORNER_ERROR"


def test_rework_submit_revision_two_stale_revision_and_history(project, tmp_path):
    item_id, claim1 = claim_first(project, tmp_path, w=640, h=480)
    view_all(project, item_id, claim1)
    rev1_obj = box_object(0.2, 0.2, 0.6, 0.6, color=0, vehicle=5)
    workflow.preview_annotation(project, item_id, claim1, [rev1_obj])
    first = workflow.submit_annotation(project, item_id, claim1, 0, "r-1", [rev1_obj], notes="first")
    assert first["revision_no"] == 1
    force_reject(project, item_id, "BOX_CORNER_ERROR", "右下角偏左", [])

    rework = workflow.claim_items(project, kind="rework")["claims"][0]
    assert rework["item_id"] == item_id and rework["current_revision"] == 1
    assert rework["active_revision"]["revision_no"] == 1
    assert rework["last_rejection"]["reason_code"] == "BOX_CORNER_ERROR"
    claim2 = rework["claim_id"]
    view_all(project, item_id, claim2)
    rev2_obj = box_object(0.2, 0.2, 0.65, 0.62, color=0, vehicle=5)

    with pytest.raises(AppError) as before_preview:
        workflow.submit_annotation(project, item_id, claim2, 1, "r-2", [rev2_obj])
    assert before_preview.value.code == "PREVIEW_REQUIRED"
    workflow.preview_annotation(project, item_id, claim2, [rev2_obj])

    with pytest.raises(AppError) as stale:
        workflow.submit_annotation(project, item_id, claim2, 0, "r-stale", [rev2_obj])
    assert stale.value.code == "STALE_REVISION"
    assert stale.value.details["current_revision"] == 1

    second = workflow.submit_annotation(project, item_id, claim2, 1, "r-stale", [rev2_obj], notes="fixed")
    assert second["ok"] is True and second["revision_no"] == 2
    detail = workflow.get_item(project, item_id)
    assert [r["revision_no"] for r in detail["revisions"]] == [1, 2]
    assert detail["revisions"][1]["parent_revision"] == 1
    assert detail["revisions"][1]["notes"] == "fixed"
    assert detail["revisions"][0]["content_hash"] == first["revision_hash"]
    assert detail["revisions"][1]["content_hash"] == second["revision_hash"]
    assert detail["active_revision"]["revision_no"] == 2
    assert detail["item"]["current_revision"] == 2 and detail["item"]["rejection_count"] == 1
    assert detail["active_revision"]["objects"][0]["bbox"] == [0.2, 0.2, 0.65, 0.62]
