import pytest

from atlabel import workflow
from atlabel.errors import AppError

from helpers import box_object, ingest_named, rows, view_all


def prepare_pending(project, tmp_path, name="a.jpg", objs=None, notes=None, w=640, h=480, color=(10, 20, 30)):
    ids = ingest_named(project, tmp_path, {name: (w, h, color)})
    item_id = ids[name]
    claim = workflow.claim_items(project, kind="first", limit=1)["claims"][0]
    assert claim["item_id"] == item_id
    cid = claim["claim_id"]
    view_all(project, item_id, cid)
    objects = [box_object(0.2, 0.2, 0.6, 0.5)] if objs is None else objs
    workflow.preview_annotation(project, item_id, cid, objects)
    sub = workflow.submit_annotation(project, item_id, cid, 0, f"sub-{item_id}-1", objects, notes=notes)
    return item_id, sub


def resubmit_rework(project, item_id, objects, notes=None):
    claim = workflow.claim_items(project, kind="rework", limit=1)["claims"][0]
    assert claim["item_id"] == item_id and claim["task_type"] == "rework"
    cid = claim["claim_id"]
    view_all(project, item_id, cid)
    workflow.preview_annotation(project, item_id, cid, objects)
    expected = claim["current_revision"]
    return workflow.submit_annotation(project, item_id, cid, expected, f"sub-{item_id}-{expected + 1}", objects, notes=notes)


def test_accept_binds_revision_and_rejects_conflicts(project, tmp_path):
    item_id, sub = prepare_pending(project, tmp_path, name="alpha.jpg")
    pending = workflow.list_items(project, status="pending_review")
    assert pending["total"] == 1
    entry = pending["items"][0]
    assert entry["item_id"] == item_id and entry["status"] == "pending_review"
    assert entry["object_count"] == 1 and entry["warnings_count"] == 0
    assert entry["is_rework"] is False and entry["latest_rejection"] is None
    assert entry["sources"][0]["original_name"] == "alpha.jpg"
    assert entry["original_name"] == "alpha.jpg"

    for kwargs in (
        {"decision": "maybe", "reviewer": "r"},
        {"decision": "accepted", "reviewer": "  "},
        {"decision": "rejected", "reviewer": "r"},
        {"decision": "rejected", "reviewer": "r", "reason_code": "BOGUS"},
        {"decision": "rejected", "reviewer": "r", "reason_code": "IMAGE_UNUSABLE", "sub_reasons": ["BOGUS"]},
        {"decision": "rejected", "reviewer": "r", "reason_code": "BOX_CORNER_ERROR", "sub_reasons": ["NO_ARMOR"]},
        {"decision": "accepted", "reviewer": "r", "note": "x" * 1001},
    ):
        with pytest.raises(AppError) as bad:
            workflow.review_item(project, item_id, **kwargs)
        assert bad.value.code == "INVALID_REVIEW"

    with pytest.raises(AppError) as stale:
        workflow.review_item(project, item_id, "accepted", reviewer="审核员A", expected_revision=0)
    assert stale.value.code == "REVIEW_CONFLICT"
    assert rows(project, "SELECT COUNT(*) AS n FROM reviews")[0]["n"] == 0

    res = workflow.review_item(project, item_id, "accepted", reviewer=" 审核员A ", expected_revision=1)
    assert res["ok"] is True and res["decision"] == "accepted" and res["status"] == "accepted"
    assert res["revision_no"] == 1 and res["revision_hash"] == sub["revision_hash"]
    assert res["rejection_count"] == 0 and res["next_item_id"] is None
    assert res["reviewer"] == "审核员A"

    with pytest.raises(AppError) as conflict:
        workflow.review_item(project, item_id, "accepted", reviewer="审核员B")
    assert conflict.value.code == "REVIEW_CONFLICT"
    assert rows(project, "SELECT COUNT(*) AS n FROM reviews WHERE decision = 'accepted'")[0]["n"] == 1
    detail = workflow.get_item(project, item_id)
    assert detail["item"]["status"] == "accepted" and detail["item"]["accepted_revision"] == 1
    assert len(detail["reviews"]) == 1 and detail["reviews"][0]["reviewer"] == "审核员A"
    assert workflow.list_items(project, status="pending_review")["total"] == 0
    assert workflow.list_items(project, status="accepted")["total"] == 1


def test_reject_rework_limit_parks_item(project, tmp_path):
    item_id, sub1 = prepare_pending(project, tmp_path, name="beta.jpg")
    r1 = workflow.review_item(project, item_id, "rejected", reason_code="BOX_CORNER_ERROR", note="右下角偏左", reviewer="审核员A", expected_revision=1)
    assert r1["status"] == "rework" and r1["rejection_count"] == 1
    waiting = workflow.list_items(project, status="rework")
    assert waiting["total"] == 1
    assert waiting["items"][0]["is_rework"] is True
    assert waiting["items"][0]["latest_rejection"]["reason_code"] == "BOX_CORNER_ERROR"

    sub2 = resubmit_rework(project, item_id, [box_object(0.2, 0.2, 0.66, 0.6, color=0, vehicle=5)], notes="fix1")
    assert sub2["revision_no"] == 2
    r2 = workflow.review_item(project, item_id, "rejected", reason_code="COLOR_ERROR", note="应为蓝", reviewer="审核员A", expected_revision=2)
    assert r2["status"] == "rework" and r2["rejection_count"] == 2

    sub3 = resubmit_rework(project, item_id, [box_object(0.2, 0.2, 0.66, 0.6, color=1, vehicle=5)], notes="fix2")
    assert sub3["revision_no"] == 3
    assert workflow.list_items(project, status="rework")["total"] == 0
    r3 = workflow.review_item(project, item_id, "rejected", reason_code="VEHICLE_ERROR", note="应为前哨站", reviewer="审核员B", expected_revision=3)
    assert r3["status"] == "parked" and r3["rejection_count"] == 3

    assert workflow.claim_items(project, kind="auto")["claims"] == []
    assert workflow.claim_items(project, kind="rework")["claims"] == []
    parked = workflow.list_items(project, status="parked")
    assert parked["total"] == 1
    assert parked["items"][0]["item_id"] == item_id and parked["items"][0]["rejection_count"] == 3
    ev = rows(project, "SELECT event_type, COUNT(*) AS n FROM events WHERE item_id = ? AND event_type IN ('rejected','parked','submitted') GROUP BY event_type", item_id)
    counts = {r["event_type"]: r["n"] for r in ev}
    assert counts == {"rejected": 3, "parked": 1, "submitted": 3}
    detail = workflow.get_item(project, item_id)
    assert detail["item"]["status"] == "parked"
    assert len(detail["revisions"]) == 3 and len(detail["reviews"]) == 3


def test_image_unusable_reject_enables_discard_and_subreasons_deduped(project, tmp_path):
    item_id, _ = prepare_pending(project, tmp_path, name="gamma.jpg", objs=[])
    rej = workflow.review_item(
        project, item_id, "rejected", reason_code="IMAGE_UNUSABLE",
        sub_reasons=["BLURRY", "DUPLICATE", "BLURRY"], note="模糊", reviewer="审核员A", expected_revision=1,
    )
    assert rej["status"] == "rework"
    assert rej["sub_reasons"] == ["BLURRY", "DUPLICATE"]
    claim = workflow.claim_items(project, kind="rework")["claims"][0]
    assert claim["last_rejection"]["reason_code"] == "IMAGE_UNUSABLE"
    assert claim["last_rejection"]["sub_reasons"] == ["BLURRY", "DUPLICATE"]
    view_all(project, item_id, claim["claim_id"])
    done = workflow.confirm_discard(project, item_id, claim["claim_id"], "TOO_DEGRADED", "运动模糊")
    assert done["status"] == "discarded"
    assert workflow.claim_items(project, kind="auto")["claims"] == []
    stats = workflow.statistics(project)
    assert stats["items"]["by_status"]["discarded"] == 1
    assert stats["reviews"]["rejected"] == 1
    assert stats["reviews"]["image_unusable_sub_reasons"] == {"BLURRY": 1, "DUPLICATE": 1}


def test_list_filters_priority_and_statistics(project, tmp_path):
    i1, _ = prepare_pending(
        project, tmp_path, name="alpha.jpg",
        objs=[box_object(0.0, 0.1, 0.6, 0.5, v=(0, 2, 2, 2))], notes="touch edge",
    )
    i2, _ = prepare_pending(project, tmp_path, name="beta.jpg", color=(40, 50, 60))
    workflow.review_item(project, i2, "rejected", reason_code="BOX_CORNER_ERROR", note="偏移", reviewer="r", expected_revision=1)
    i3, _ = prepare_pending(project, tmp_path, name="gamma.jpg", objs=[], notes="maybe empty", color=(70, 80, 90))

    pending = workflow.list_items(project, status="pending_review")
    assert pending["total"] == 2
    assert {e["item_id"] for e in pending["items"]} == {i1, i3}
    assert all(e["is_rework"] is False for e in pending["items"])
    assert workflow.list_items(project, status="pending_review", is_empty=True)["total"] == 1
    only_empty = workflow.list_items(project, status="pending_review", is_empty=True)["items"][0]
    assert only_empty["item_id"] == i3 and only_empty["object_count"] == 0 and only_empty["notes"] == "maybe empty"
    warned = workflow.list_items(project, status="pending_review", has_warnings=True)
    assert warned["total"] == 1 and warned["items"][0]["item_id"] == i1
    assert warned["items"][0]["warnings_count"] == 1
    quiet = workflow.list_items(project, status="pending_review", has_warnings=False)
    assert quiet["total"] == 1 and quiet["items"][0]["item_id"] == i3
    assert workflow.list_items(project, status="pending_review", source="beta")["total"] == 0
    assert workflow.list_items(project, status="rework", source="beta")["total"] == 1
    assert workflow.list_items(project, round_filter="rework")["total"] == 1
    assert workflow.list_items(project, round_filter="first")["total"] == 2
    assert workflow.list_items(project, status="pending_review", limit=1, offset=1)["items"].__len__() == 1

    resubmit_rework(project, i2, [box_object(0.2, 0.2, 0.62, 0.6)])
    pending2 = workflow.list_items(project, status="pending_review")
    assert pending2["total"] == 3
    first = pending2["items"][0]
    assert first["item_id"] == i2 and first["is_rework"] is True
    assert first["latest_rejection"]["reason_code"] == "BOX_CORNER_ERROR"
    assert [e["is_rework"] for e in pending2["items"]] == [True, False, False]

    qs = workflow.queue_stats(project)
    assert qs["total"] == 3 and qs["pending_review"] == 3 and qs["counts"]["rework"] == 0
    st = workflow.statistics(project)
    assert st["items"]["total"] == 3
    assert st["revisions"] == {"total": 4, "first_pass": 3, "rework": 1}
    assert st["reviews"]["total"] == 1 and st["reviews"]["rejected"] == 1
    assert st["reviews"]["rejections_by_reason"]["BOX_CORNER_ERROR"] == 1
    assert st["items_with_rejection"] == 1
    assert st["accepted_first_pass"] == 0 and st["first_pass_accept_rate"] == 0.0
    assert st["cost"]["views_total"] > 0 and st["cost"]["previews_total"] == 4
    assert st["items"]["by_flags"]["LOW_RES"] == 0
    assert st["items"]["by_split"]["train"] + st["items"]["by_split"]["val"] == 3

    workflow.review_item(project, i1, "accepted", reviewer="r", expected_revision=1)
    st2 = workflow.statistics(project)
    assert st2["accepted_first_pass"] == 1
    assert st2["reviews"]["decided_items"] == 2
    assert st2["first_pass_accept_rate"] == 0.5

    for kwargs in (
        {"status": "bogus"},
        {"limit": 0},
        {"limit": 500},
        {"offset": -1},
        {"flag": "NOPE"},
        {"round_filter": "x"},
    ):
        with pytest.raises(AppError) as bad:
            workflow.list_items(project, **kwargs)
        assert bad.value.code == "INVALID_ARGUMENT"
