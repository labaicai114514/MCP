import time

import pytest

from atlabel import workflow
from atlabel.errors import AppError
from atlabel.project import transaction, utc_iso

from helpers import box_object, ingest_named, rows


def force_rework(project, item_id):
    conn = project.db()
    try:
        now = utc_iso()
        with transaction(conn):
            conn.execute(
                "UPDATE items SET status='rework', current_revision=1, rejection_count=1, updated_at=? WHERE item_id=?",
                (now, item_id),
            )
            conn.execute(
                "INSERT INTO revisions(item_id, revision_no, objects_json, objects_digest, label_text, warnings_json, "
                "notes, guideline_version, parent_revision, content_hash, created_at) "
                "VALUES(?, 1, '[]', 'digest0', '', '[]', NULL, '2026-12-17.1', NULL, 'hash1', ?)",
                (item_id, now),
            )
            conn.execute(
                "INSERT INTO reviews(item_id, revision_no, revision_hash, decision, reason_code, sub_reasons_json, "
                "note, reviewer, created_at) VALUES(?, 1, 'hash1', 'rejected', 'BOX_CORNER_ERROR', '[]', '角点偏了', 'tester', ?)",
                (item_id, now),
            )
    finally:
        conn.close()


def test_claim_first_items_and_get_item(project, tmp_path):
    ids = ingest_named(project, tmp_path, {"a.jpg": (1280, 1024, (10, 20, 30)), "b.jpg": (1280, 1024, (40, 50, 60))})
    item_a, item_b = ids["a.jpg"], ids["b.jpg"]

    res = workflow.claim_items(project, limit=1, actor="agent-a", model="vision-x", run_id="run-1")
    assert len(res["claims"]) == 1
    c1 = res["claims"][0]
    assert c1["task_type"] == "first" and c1["status"] == "in_progress"
    assert c1["item_id"] in (item_a, item_b)
    assert (c1["width"], c1["height"]) == (1280, 1024)
    assert c1["current_revision"] == 0 and c1["active_revision"] is None
    assert c1["rejections"] == [] and c1["last_rejection"] is None
    assert c1["flags"] == []
    assert c1["lease_expires_at"] > time.time() + 1700
    assert res["queue"]["in_progress"] == 1 and res["queue"]["queued"] == 1

    res2 = workflow.claim_items(project, limit=4)
    assert len(res2["claims"]) == 1
    c2 = res2["claims"][0]
    assert c2["item_id"] != c1["item_id"]
    res3 = workflow.claim_items(project)
    assert res3["claims"] == [] and res3["queue"]["queued"] == 0

    st = workflow.project_status(project)
    assert st["counts"]["in_progress"] == 2 and st["counts"]["queued"] == 0
    assert st["active_claims"] == 2 and st["claimable"] == {"first": 0, "rework": 0}
    assert st["contract_version"] == "armor-ulm-18col@9559111"
    assert st["small_object"] == {"px": 48.0, "min_view_px": 160.0, "margin": 0.15}
    assert st["scan"]["max_tiles"] == 48

    detail = workflow.get_item(project, c1["item_id"])
    assert detail["item"]["status"] == "in_progress"
    assert detail["item"]["flags"] == []
    assert detail["active_revision"] is None
    assert detail["revisions"] == []
    assert detail["sources"][0]["original_name"] in ("a.jpg", "b.jpg")
    assert len(detail["claims"]) == 1 and detail["claims"][0]["claim_id"] == c1["claim_id"]
    ev = [e["event_type"] for e in detail["events"]]
    assert "item_ingested" in ev and "claimed" in ev

    with pytest.raises(AppError) as err:
        workflow.get_item(project, "missing-item")
    assert err.value.code == "NOT_FOUND"


def test_claim_rework_priority_and_argument_validation(project, tmp_path):
    ids = ingest_named(project, tmp_path, {"r.jpg": (1280, 1024, (1, 2, 3)), "q.jpg": (1280, 1024, (4, 5, 6))})
    rework_id, queued_id = ids["r.jpg"], ids["q.jpg"]
    force_rework(project, rework_id)

    res = workflow.claim_items(project, kind="auto", limit=2)
    assert [c["task_type"] for c in res["claims"]] == ["rework", "first"]
    rc, qc = res["claims"]
    assert rc["item_id"] == rework_id and rc["status"] == "in_progress_rework"
    assert rc["current_revision"] == 1
    assert rc["active_revision"]["revision_no"] == 1
    assert rc["last_rejection"]["reason_code"] == "BOX_CORNER_ERROR"
    assert rc["last_rejection"]["note"] == "角点偏了"
    assert qc["item_id"] == queued_id

    for bad in (
        lambda: workflow.claim_items(project, kind="bogus"),
        lambda: workflow.claim_items(project, limit=5),
        lambda: workflow.claim_items(project, limit=0),
        lambda: workflow.claim_items(project, lease_seconds=0),
    ):
        with pytest.raises(AppError) as err:
            bad()
        assert err.value.code == "INVALID_ARGUMENT"


def test_lease_expiry_returns_items_to_queue(project, tmp_path, monkeypatch):
    ids = ingest_named(project, tmp_path, {"x.jpg": (1280, 1024, (9, 9, 9)), "y.jpg": (1280, 1024, (8, 8, 8))})
    t0 = workflow._now()
    c = workflow.claim_items(project, kind="first", limit=1, lease_seconds=100)["claims"][0]
    item_id, claim_id = c["item_id"], c["claim_id"]

    monkeypatch.setattr(workflow, "_now", lambda: t0 + 150)
    # 未经过认领事务时，过期 claim 的任何操作都返回 LEASE_EXPIRED
    with pytest.raises(AppError) as err:
        workflow.view_image(project, item_id, claim_id)
    assert err.value.code == "LEASE_EXPIRED"

    again = workflow.claim_items(project, kind="auto", limit=2)
    assert len(again["claims"]) == 2
    assert {c["item_id"] for c in again["claims"]} == {ids["x.jpg"], ids["y.jpg"]}
    new_claim = next(c for c in again["claims"] if c["item_id"] == item_id)
    assert new_claim["claim_id"] != claim_id and new_claim["task_type"] == "first"
    old = rows(project, "SELECT status FROM claims WHERE claim_id = ?", claim_id)[0]
    assert old["status"] == "expired"
    events = rows(project, "SELECT event_type FROM events WHERE item_id = ? AND event_type = 'lease_expired'", item_id)
    assert len(events) == 1
    with pytest.raises(AppError) as err2:
        workflow.view_image(project, item_id, claim_id)
    assert err2.value.code == "LEASE_EXPIRED"


def test_view_image_coverage_evidence_grid_and_validation(project, tmp_path):
    ids = ingest_named(project, tmp_path, {"v.jpg": (1280, 1024, (50, 60, 70)), "w.jpg": (1280, 1024, (80, 90, 100))})
    item_id = ids["v.jpg"]
    c = workflow.claim_items(project)["claims"][0]
    if c["item_id"] != item_id:
        c = workflow.claim_items(project)["claims"][0]
    item_id, claim_id = c["item_id"], c["claim_id"]
    other_item = ids["w.jpg"] if item_id == ids["v.jpg"] else ids["v.jpg"]

    plan = workflow.get_scan_plan(project, item_id)
    assert plan["ok"] is True and plan["tile_count"] == 4
    assert plan["preset"]["name"] == "standard" and plan["preset"]["return_long_side"] == 800
    assert [t["px_region"] for t in plan["tiles"]] == [[0, 0, 800, 800], [480, 0, 1280, 800], [0, 224, 800, 1024], [480, 224, 1280, 1024]]
    with pytest.raises(AppError) as nf:
        workflow.get_scan_plan(project, "nope")
    assert nf.value.code == "NOT_FOUND"

    with pytest.raises(AppError) as lost:
        workflow.view_image(project, item_id, "not-a-claim")
    assert lost.value.code == "CLAIM_LOST"
    with pytest.raises(AppError) as wrong_item:
        workflow.view_image(project, other_item, claim_id)
    assert wrong_item.value.code == "CLAIM_LOST"

    full, full_bytes = workflow.view_image(project, item_id, claim_id)
    assert full["is_full"] is True
    assert full["region"] == [0.0, 0.0, 1.0, 1.0] and full["region_px"] == [0, 0, 1280, 1024]
    assert (full["out_width"], full["out_height"]) == (1280, 1024)
    assert full["coverage"]["full_viewed"] is True
    assert full["coverage"]["tiles_total"] == 4
    assert full["coverage"]["tiles_missing"] == [0, 1, 2, 3]
    assert full["coverage"]["coverage_complete"] is False
    assert len(full["coverage"]["missing_tiles"]) == 4
    from PIL import Image
    import io

    assert Image.open(io.BytesIO(full_bytes)).size == (1280, 1024)

    tile0_bytes = None
    for idx, tile in enumerate(plan["tiles"]):
        payload, data = workflow.view_image(
            project, item_id, claim_id, region=tile["region"], max_side=plan["preset"]["return_long_side"]
        )
        assert payload["view_id"] != full["view_id"]
        assert payload["region_px"] == tile["px_region"]
        assert payload["is_full"] is False
        assert payload["coverage"]["tiles_missing"] == [t["index"] for t in plan["tiles"][idx + 1:]]
        if idx == 0:
            assert (payload["out_width"], payload["out_height"]) == (800, 800)
            assert payload["coverage"]["coverage_complete"] is False
            tile0_bytes = data
    assert payload["coverage"]["coverage_complete"] is True

    gridded, grid_bytes = workflow.view_image(project, item_id, claim_id, region=plan["tiles"][0]["region"], max_side=1280, grid=True)
    assert gridded["grid"] is True and gridded["coverage"]["coverage_complete"] is True
    assert grid_bytes != tile0_bytes
    views = rows(project, "SELECT * FROM views WHERE claim_id = ?", claim_id)
    assert len(views) == 6

    for region in ([0.5, 0.5, 0.4, 0.6], [0.0, 0.0, 1.0], [0.0, 0.2, 1.0, 1.2], [0.2, 0.2, 0.2, 0.5], "bad"):
        with pytest.raises(AppError) as vi:
            workflow.view_image(project, item_id, claim_id, region=region)
        assert vi.value.code == "VIEW_INVALID"
    for side in (100, 2000, 0):
        with pytest.raises(AppError) as ia:
            workflow.view_image(project, item_id, claim_id, max_side=side)
        assert ia.value.code == "INVALID_ARGUMENT"


def test_expanded_region_does_not_replace_required_tile(project, tmp_path):
    ids = ingest_named(project, tmp_path, {"e.jpg": (1280, 1024, (11, 22, 33))})
    item_id = ids["e.jpg"]
    claim = workflow.claim_items(project)["claims"][0]
    claim_id = claim["claim_id"]
    full, _ = workflow.view_image(project, item_id, claim_id)
    assert full["coverage"]["tiles_missing"] == [0, 1, 2, 3]
    # 覆盖分块 1（480,0,1280,800）的更大区域不等于查看了该分块
    bigger, _ = workflow.view_image(project, item_id, claim_id, region=[400 / 1280, 0.0, 1.0, 820 / 1024], max_side=1280)
    assert bigger["region_px"] == [400, 0, 1280, 820]
    assert 1 in bigger["coverage"]["tiles_missing"]


def test_small_image_full_view_counts_as_its_only_tile_and_zoom_region_maps(project, tmp_path):
    ids = ingest_named(project, tmp_path, {"s.jpg": (640, 480, (100, 110, 120)), "l.jpg": (1280, 1024, (130, 140, 150))})
    small_id, large_id = ids["s.jpg"], ids["l.jpg"]
    first = workflow.claim_items(project)["claims"][0]
    second = workflow.claim_items(project)["claims"][0]
    claims = {c["item_id"]: c["claim_id"] for c in (first, second)}

    plan = workflow.get_scan_plan(project, small_id)
    assert plan["tile_count"] == 1 and plan["tiles"][0]["region"] == [0.0, 0.0, 1.0, 1.0]
    payload, _ = workflow.view_image(project, small_id, claims[small_id])
    assert payload["is_full"] is True
    assert payload["coverage"]["coverage_complete"] is True
    assert payload["out_width"] == 640 and payload["out_height"] == 480
    assert payload["max_side"] == 640 and payload["requested_max_side"] is None

    zoom, _ = workflow.view_image(project, large_id, claims[large_id], region=[0.25, 0.25, 0.5, 0.5], max_side=1600)
    assert zoom["region_px"] == [320, 256, 640, 512]
    assert zoom["region"] == [0.25, 0.25, 0.5, 0.5]
    assert (zoom["out_width"], zoom["out_height"]) == (1600, 1280)
    vrow = rows(project, "SELECT * FROM views WHERE view_id = ?", zoom["view_id"])[0]
    assert vrow["is_full"] == 0
    assert vrow["claim_id"] == claims[large_id]
