import base64
import io
import json

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from atlabel import workflow
from atlabel.api import create_app

from helpers import box_object, ingest_named


@pytest.fixture
def client(project):
    app = create_app(project, mount_mcp=False)
    with TestClient(app) as c:
        yield c


def test_health_status_guideline_and_schema(client):
    health = client.get("/api/health")
    assert health.status_code == 200
    body = health.json()
    assert body["ok"] is True and body["service"] == "atlabel"
    assert body["contract_version"] == "armor-ulm-18col@9559111"

    status = client.get("/api/status").json()
    assert status["ok"] is True and status["counts"]["queued"] == 0
    assert status["view"]["default_max_side"] == 1280

    guide = client.get("/api/guideline").json()
    assert guide["ok"] is True and guide["version"] == status["guideline_version"]
    assert "lt → lb → rb → rt" in guide["text"]

    schema = client.get("/api/schema").json()
    assert schema["ok"] is True
    assert "color_id" in schema["object_schema"]["properties"]
    assert schema["corner_order"] == ["lt", "lb", "rb", "rt"]
    assert len(schema["review_reasons"]) == 7
    assert schema["image_unusable_sub_reasons"] == ["BLURRY", "DUPLICATE", "NO_ARMOR", "NOT_TARGET"]
    assert len(schema["discard_reasons"]) == 5
    assert "INSUFFICIENT_ZOOM" in schema["error_codes"]
    assert schema["colors"]["0"]["zh"] == "红" and schema["vehicles"]["6"]["name"] == "base"


def test_api_claim_view_preview_submit_review_flow(client, project, tmp_path):
    ids = ingest_named(project, tmp_path, {"api.jpg": (1280, 1024, (10, 20, 30))})
    item_id = ids["api.jpg"]

    bad = client.post("/api/claims", json={"kind": "bogus"})
    assert bad.status_code == 422
    assert bad.json()["ok"] is False and bad.json()["error"]["code"] == "INVALID_ARGUMENT"

    claimed = client.post("/api/claims", json={"kind": "first", "limit": 1}).json()
    assert claimed["ok"] is True and len(claimed["claims"]) == 1
    claim = claimed["claims"][0]
    assert claim["item_id"] == item_id
    claim_id = claim["claim_id"]

    too_many = client.post("/api/claims", json={"limit": 5})
    assert too_many.status_code == 422 and too_many.json()["error"]["code"] == "INVALID_ARGUMENT"

    detail = client.get(f"/api/items/{item_id}")
    assert detail.status_code == 200 and detail.json()["item"]["status"] == "in_progress"
    missing = client.get("/api/items/nope")
    assert missing.status_code == 404 and missing.json()["error"]["code"] == "NOT_FOUND"

    img = client.get(f"/api/items/{item_id}/image")
    assert img.status_code == 200 and img.headers["content-type"].startswith("image/jpeg")
    assert Image.open(io.BytesIO(img.content)).size == (1280, 1024)
    assert client.get("/api/items/nope/image").status_code == 404

    plan = client.get(f"/api/items/{item_id}/scan-plan").json()
    assert plan["tile_count"] == 4

    full = client.post(f"/api/items/{item_id}/views", json={"claim_id": claim_id})
    assert full.status_code == 200
    full_body = full.json()
    assert full_body["ok"] is True and full_body["image_mime"] == "image/jpeg"
    assert Image.open(io.BytesIO(base64.b64decode(full_body["image_base64"]))).size == (1280, 1024)
    assert full_body["coverage"]["full_viewed"] is True
    assert full_body["coverage"]["tiles_missing"] == [0, 1, 2, 3]

    bad_region = client.post(f"/api/items/{item_id}/views", json={"claim_id": claim_id, "region": [0.5, 0.5, 0.4, 0.6]})
    assert bad_region.status_code == 422 and bad_region.json()["error"]["code"] == "VIEW_INVALID"
    lost = client.post(f"/api/items/{item_id}/views", json={"claim_id": "nope"})
    assert lost.status_code == 409 and lost.json()["error"]["code"] == "CLAIM_LOST"
    wrong_shape = client.post(f"/api/items/{item_id}/views", json={"claim_id": claim_id, "region": [0.0, 0.0, 1.0]})
    assert wrong_shape.status_code == 422 and wrong_shape.json()["error"]["code"] == "VIEW_INVALID"

    obj = box_object(400 / 1280, 300 / 1024, 560 / 1280, 400 / 1024, color=1, vehicle=3)
    preview = client.post(f"/api/items/{item_id}/preview", json={"claim_id": claim_id, "objects": [obj]}).json()
    assert preview["ok"] is True and preview["errors"] == [] and preview["can_submit"] is False
    assert Image.open(io.BytesIO(base64.b64decode(preview["image_base64"]))).size == (1280, 1024)
    digest = preview["objects_digest"]

    early = client.post(
        f"/api/items/{item_id}/submit",
        json={"claim_id": claim_id, "expected_revision": 0, "submission_id": "api-1", "objects": [obj]},
    )
    assert early.status_code == 409
    assert early.json()["error"]["code"] == "COVERAGE_INCOMPLETE"
    assert early.json()["error"]["details"]["tiles_missing"] == [0, 1, 2, 3]

    for tile in plan["tiles"]:
        res = client.post(
            f"/api/items/{item_id}/views",
            json={"claim_id": claim_id, "region": tile["region"], "max_side": plan["preset"]["return_long_side"]},
        )
        assert res.status_code == 200
    assert res.json()["coverage"]["coverage_complete"] is True

    # 覆盖补齐后原预览仍然有效（对象未变）
    submitted = client.post(
        f"/api/items/{item_id}/submit",
        json={"claim_id": claim_id, "expected_revision": 0, "submission_id": "api-1", "objects": [obj], "notes": "api"},
    )
    assert submitted.status_code == 200
    sub = submitted.json()
    assert sub["ok"] is True and sub["revision_no"] == 1 and sub["objects_digest"] == digest
    replay = client.post(
        f"/api/items/{item_id}/submit",
        json={"claim_id": claim_id, "expected_revision": 0, "submission_id": "api-1", "objects": [obj], "notes": "api"},
    )
    assert replay.status_code == 200 and replay.json() == sub

    listing = client.get("/api/items", params={"status": "pending_review"}).json()
    assert listing["total"] == 1 and listing["items"][0]["item_id"] == item_id
    assert listing["items"][0]["object_count"] == 1
    filtered = client.get("/api/items", params={"status": "pending_review", "has_warnings": "false", "is_empty": "false"}).json()
    assert filtered["total"] == 1
    bad_filter = client.get("/api/items", params={"status": "bogus"})
    assert bad_filter.status_code == 422 and bad_filter.json()["error"]["code"] == "INVALID_ARGUMENT"

    invalid_review = client.post(f"/api/items/{item_id}/reviews", json={"decision": "maybe", "reviewer": "r"})
    assert invalid_review.status_code == 422
    rejected_without_reason = client.post(f"/api/items/{item_id}/reviews", json={"decision": "rejected", "reviewer": "r"})
    assert rejected_without_reason.status_code == 400
    assert rejected_without_reason.json()["error"]["code"] == "INVALID_REVIEW"

    accepted = client.post(
        f"/api/items/{item_id}/reviews",
        json={"decision": "accepted", "reviewer": "审核员A", "expected_revision": 1},
    )
    assert accepted.status_code == 200
    acc = accepted.json()
    assert acc["ok"] is True and acc["status"] == "accepted" and acc["revision_hash"] == sub["revision_hash"]
    again = client.post(f"/api/items/{item_id}/reviews", json={"decision": "accepted", "reviewer": "审核员A"})
    assert again.status_code == 409 and again.json()["error"]["code"] == "REVIEW_CONFLICT"
    accepted_list = client.get("/api/items", params={"status": "accepted"}).json()
    assert accepted_list["total"] == 1


def strict_json(text):
    def reject(token):
        raise AssertionError("non-finite JSON token in response body: " + token)

    return json.loads(text, parse_constant=reject)


def test_non_finite_json_bodies_return_structured_errors(project, tmp_path):
    ids = ingest_named(project, tmp_path, {"nan_probe.jpg": (640, 480, (20, 30, 40))})
    item_id = ids["nan_probe.jpg"]
    claim = workflow.claim_items(project, kind="first", limit=1)["claims"][0]
    claim_id = claim["claim_id"]
    headers = {"Content-Type": "application/json"}
    app = create_app(project, mount_mcp=False)
    with TestClient(app, raise_server_exceptions=False) as tolerant:
        for token in ("NaN", "Infinity", "-Infinity"):
            payload = '{"claim_id": "' + claim_id + '", "region": [' + token + ', 0.0, 1.0, 1.0]}'
            res = tolerant.post(f"/api/items/{item_id}/views", content=payload, headers=headers)
            assert res.status_code == 422, (token, res.status_code, res.text)
            body = strict_json(res.text)
            assert body["ok"] is False and body["error"]["code"] == "VIEW_INVALID"
            assert body["error"]["details"]["region"][0] == token

        obj = box_object(0.2, 0.2, 0.6, 0.6)
        obj["corners"][0]["x"] = float("nan")
        payload = json.dumps({"claim_id": claim_id, "objects": [obj]})
        res = tolerant.post(f"/api/items/{item_id}/preview", content=payload, headers=headers)
        assert res.status_code == 422, (res.status_code, res.text)
        body = strict_json(res.text)
        assert body["ok"] is False and body["error"]["code"] == "OBJECT_INVALID"
        assert any(e.get("input") == "NaN" for e in body["error"]["details"]["errors"])

        res = tolerant.post(
            f"/api/items/{item_id}/views",
            content='{"claim_id": "' + claim_id + '", "max_side": NaN}',
            headers=headers,
        )
        assert res.status_code == 422, (res.status_code, res.text)
        body = strict_json(res.text)
        assert body["ok"] is False and body["error"]["code"] == "INVALID_ARGUMENT"


def test_unexpected_exception_returns_structured_internal_error(project, monkeypatch):
    def boom(_project):
        raise RuntimeError("boom")

    monkeypatch.setattr(workflow, "project_status", boom)
    app = create_app(project, mount_mcp=False)
    with TestClient(app, raise_server_exceptions=False) as tolerant:
        res = tolerant.get("/api/status")
    assert res.status_code == 500
    body = strict_json(res.text)
    assert body["ok"] is False
    assert body["error"]["code"] == "INTERNAL"
    assert set(body["error"]) == {"code", "message", "fix", "details"}
