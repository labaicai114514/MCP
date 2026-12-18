import base64
import json
import sys

import httpx
import pytest
from mcp import Client
from mcp.client.stdio import StdioServerParameters

from atlabel import workflow
from atlabel.api import create_app
from atlabel.errors import AppError
from atlabel.mcp_server import (
    PROMPT_NAMES,
    RESOURCE_URIS,
    TOOL_NAMES,
    HttpBackend,
    LocalBackend,
    build_mcp_server,
)

from helpers import box_object, ingest_named, running_server


def text_payload(result):
    texts = [b.text for b in result.content if b.type == "text"]
    assert len(texts) == 1, [b.type for b in result.content]
    return json.loads(texts[0])


def image_blocks(result):
    return [b for b in result.content if b.type == "image"]


def resource_text(result):
    assert len(result.contents) == 1
    return result.contents[0].text


async def test_registration_exposes_only_the_twelve_public_tools(project):
    server = build_mcp_server(LocalBackend(project))
    async with Client(server) as client:
        tools = (await client.list_tools()).tools
        names = [t.name for t in tools]
        assert names == list(TOOL_NAMES)
        assert set(names) == {
            "project_status", "claim_items", "get_item", "scan_plan",
            "view_image", "preview_annotation", "submit_annotation", "confirm_discard",
            "get_annotation_batch", "view_regions_batch", "preview_batch", "submit_batch",
        }
        for tool in tools:
            assert tool.description and len(tool.description) > 10
        schemas = {t.name: t.input_schema for t in tools}
        assert schemas["project_status"].get("properties", {}) == {}
        assert set(schemas["claim_items"]["properties"]) == {"kind", "limit", "lease_seconds"}
        assert set(schemas["view_image"]["properties"]) == {"item_id", "claim_id", "region", "max_side", "grid"}
        assert set(schemas["preview_annotation"]["required"]) == {"item_id", "claim_id", "objects"}
        assert "include_image" in set(schemas["preview_annotation"]["properties"])
        assert set(schemas["get_annotation_batch"]["properties"]) == {"strategy", "limit", "lease_seconds", "max_images", "max_bytes"}
        assert set(schemas["view_regions_batch"]["properties"]) == {"requests", "max_bytes"}
        assert set(schemas["preview_batch"]["properties"]) == {"requests", "include_image", "max_bytes"}
        assert set(schemas["submit_batch"]["properties"]) == {"requests"}
        assert set(schemas["submit_annotation"]["required"]) == {
            "item_id", "claim_id", "expected_revision", "submission_id", "objects",
        }
        assert set(schemas["confirm_discard"]["required"]) == {"item_id", "claim_id", "reason_code"}
        for forbidden in ("export", "delete", "accept", "review", "remove", "discard_item"):
            assert forbidden not in names
        resources = (await client.list_resources()).resources
        assert {str(r.uri).rstrip("/") for r in resources} == {u.rstrip("/") for u in RESOURCE_URIS}
        prompts = (await client.list_prompts()).prompts
        assert [p.name for p in prompts] == list(PROMPT_NAMES)


async def test_in_process_claim_view_preview_submit_flow(project, tmp_path):
    ids = ingest_named(project, tmp_path, {"a.jpg": (1280, 1024, (20, 40, 60))})
    item_id = ids["a.jpg"]
    server = build_mcp_server(LocalBackend(project, actor="local-agent", model="test-model", run_id="run-1"))
    async with Client(server) as client:
        status = text_payload(await client.call_tool("project_status", {}))
        assert status["ok"] is True and status["counts"]["queued"] == 1 and status["project"] == "test-project"

        claimed = text_payload(await client.call_tool("claim_items", {"kind": "first", "limit": 1}))
        assert claimed["ok"] is True and len(claimed["claims"]) == 1
        claim = claimed["claims"][0]
        assert claim["item_id"] == item_id and claim["task_type"] == "first" and claim["active_revision"] is None
        claim_id = claim["claim_id"]

        plan = text_payload(await client.call_tool("scan_plan", {"item_id": item_id}))
        assert plan["ok"] is True and plan["tile_count"] == 4 and len(plan["tiles"]) == 4
        assert plan["preset"]["return_long_side"] == 800

        full_res = await client.call_tool("view_image", {"item_id": item_id, "claim_id": claim_id})
        blocks = image_blocks(full_res)
        assert len(blocks) == 1 and blocks[0].mime_type == "image/jpeg"
        assert base64.b64decode(blocks[0].data)[:2] == b"\xff\xd8"
        full = text_payload(full_res)
        assert full["ok"] is True and full["is_full"] is True and full["view_id"]
        assert full["coverage"]["full_viewed"] is True and full["coverage"]["tiles_missing"] == [0, 1, 2, 3]

        for tile in plan["tiles"]:
            viewed = await client.call_tool(
                "view_image",
                {"item_id": item_id, "claim_id": claim_id, "region": tile["region"], "max_side": plan["preset"]["return_long_side"]},
            )
            payload = text_payload(viewed)
            assert payload["ok"] is True and payload["region_px"] == tile["px_region"]
            assert len(image_blocks(viewed)) == 1

        obj = box_object(0.2, 0.2, 0.6, 0.5)
        preview_res = await client.call_tool("preview_annotation", {"item_id": item_id, "claim_id": claim_id, "objects": [obj]})
        assert len(image_blocks(preview_res)) == 1
        preview = text_payload(preview_res)
        assert preview["ok"] is True and preview["errors"] == [] and preview["can_submit"] is True
        assert preview["objects"][0]["color_id"] == 0 and preview["objects"][0]["vehicle_id"] == 5
        digest = preview["objects_digest"]

        bad = await client.call_tool(
            "preview_annotation",
            {"item_id": item_id, "claim_id": claim_id, "objects": [{"color_id": 9, "vehicle_id": 0, "corners": []}]},
        )
        assert bad.is_error is False
        bad_payload = text_payload(bad)
        assert bad_payload["ok"] is False and bad_payload["error"]["code"] == "OBJECT_INVALID"

        no_discard = await client.call_tool("confirm_discard", {"item_id": item_id, "claim_id": claim_id, "reason_code": "NO_ARMOR"})
        no_discard_payload = text_payload(no_discard)
        assert no_discard_payload["ok"] is False and no_discard_payload["error"]["code"] == "DISCARD_NOT_ALLOWED"

        submit_args = {
            "item_id": item_id, "claim_id": claim_id, "expected_revision": 0,
            "submission_id": "mcp-1", "objects": [obj], "notes": "mcp flow",
        }
        submitted = text_payload(await client.call_tool("submit_annotation", submit_args))
        assert submitted["ok"] is True and submitted["revision_no"] == 1 and submitted["objects_digest"] == digest
        assert len(submitted["label_lines"]) == 1 and len(submitted["label_lines"][0].split(" ")) == 18

        replay = text_payload(await client.call_tool("submit_annotation", submit_args))
        assert replay == submitted

        detail = text_payload(await client.call_tool("get_item", {"item_id": item_id}))
        assert detail["item"]["status"] == "pending_review" and detail["item"]["current_revision"] == 1
        rev = detail["revisions"][0]
        assert rev["actor"] == "local-agent" and rev["model"] == "test-model" and rev["run_id"] == "run-1"
        assert detail["active_revision"]["objects"][0]["bbox"] == preview["objects"][0]["bbox"]

        closed = await client.call_tool("view_image", {"item_id": item_id, "claim_id": claim_id})
        closed_payload = text_payload(closed)
        assert closed_payload["ok"] is False and closed_payload["error"]["code"] == "CLAIM_LOST"
        assert closed_payload["error"]["fix"]


async def test_resources_and_prompts_serve_guideline_schema_and_project(project, tmp_path):
    ingest_named(project, tmp_path, {"a.jpg": (640, 480, (20, 40, 60))})
    async with Client(build_mcp_server(LocalBackend(project))) as client:
        guide = resource_text(await client.read_resource("atlabel://guideline"))
        for token in ("装甲板", "lt → lb → rb → rt", "灰", "前哨站", "15%", "160", "48", "confirm_discard"):
            assert token in guide

        schema = json.loads(resource_text(await client.read_resource("atlabel://schema")))
        assert schema["ok"] is True and schema["contract_version"] == "armor-ulm-18col@9559111"
        assert set(schema["colors"]) == {"0", "1", "2"} and schema["colors"]["2"]["zh"] == "灰"
        assert len(schema["vehicles"]) == 7 and schema["corner_order"] == ["lt", "lb", "rb", "rt"]
        assert len(schema["review_reasons"]) == 7 and len(schema["image_unusable_sub_reasons"]) == 4
        assert set(schema["discard_reasons"]) == {"NO_ARMOR", "DUPLICATE", "TOO_DEGRADED", "NOT_TARGET", "OTHER"}
        assert "COVERAGE_INCOMPLETE" in schema["error_codes"] and "INSUFFICIENT_ZOOM" in schema["error_codes"]

        proj = json.loads(resource_text(await client.read_resource("atlabel://project")))
        assert proj["ok"] is True and proj["project"] == "test-project" and proj["counts"]["queued"] == 1

        p1 = await client.get_prompt("annotate-next")
        text1 = "".join(m.content.text for m in p1.messages)
        assert "view_image" in text1 and "preview_annotation" in text1 and "submit_annotation" in text1
        p2 = await client.get_prompt("reannotate-rejected")
        text2 = "".join(m.content.text for m in p2.messages)
        assert "驳回" in text2 and "confirm_discard" in text2 and "IMAGE_UNUSABLE" in text2


async def test_http_backend_maps_rest_errors_images_and_claim_metadata(project, tmp_path):
    ids = ingest_named(project, tmp_path, {"h.jpg": (1280, 1024, (33, 66, 99))})
    item_id = ids["h.jpg"]
    app = create_app(project, mount_mcp=False)
    backend = HttpBackend(
        "http://atlabel.test", actor="http-agent", model="vision-x", run_id="run-http",
        transport=httpx.ASGITransport(app=app),
    )

    status = await backend.status()
    assert status["ok"] is True and status["counts"]["queued"] == 1
    claimed = await backend.claim(kind="first", limit=1, lease_seconds=None)
    claim = claimed["claims"][0]
    assert claim["item_id"] == item_id
    claim_id = claim["claim_id"]

    with pytest.raises(AppError) as missing:
        await backend.get_item("does-not-exist")
    assert missing.value.code == "NOT_FOUND" and missing.value.fix

    payload, image = await backend.view(item_id, claim_id)
    assert "image_base64" not in payload and "image_mime" not in payload
    assert payload["ok"] is True and payload["is_full"] is True
    assert image[:2] == b"\xff\xd8"

    with pytest.raises(AppError) as lost:
        await backend.view(item_id, "bogus-claim")
    assert lost.value.code == "CLAIM_LOST"

    detail = await backend.get_item(item_id)
    assert detail["claims"][0]["actor"] == "http-agent"
    assert detail["claims"][0]["model"] == "vision-x"
    assert detail["claims"][0]["run_id"] == "run-http"
    guide = await backend.guideline()
    assert guide["ok"] is True and guide["version"]
    schema = await backend.schema()
    assert schema["contract_version"] == "armor-ulm-18col@9559111"


async def test_http_backend_reports_unreachable_daemon_and_bad_gateway():
    def refuse(request):
        raise httpx.ConnectError("connection refused", request=request)

    down = HttpBackend("http://127.0.0.1:9", transport=httpx.MockTransport(refuse))
    with pytest.raises(AppError) as err:
        await down.status()
    assert err.value.code == "INTERNAL" and "atlabel serve" in (err.value.fix or "")

    def gateway(request):
        return httpx.Response(502, text="bad gateway")

    bad = HttpBackend("http://127.0.0.1:9", transport=httpx.MockTransport(gateway))
    with pytest.raises(AppError) as err2:
        await bad.status()
    assert err2.value.code == "INTERNAL" and err2.value.details.get("status_code") == 502


async def test_streamable_http_mount_serves_mcp_and_rest_on_one_daemon(project, tmp_path):
    ids = ingest_named(project, tmp_path, {"s.jpg": (640, 480, (12, 34, 56))})
    item_id = ids["s.jpg"]
    app = create_app(project, mount_mcp=True)
    with running_server(app) as base_url:
        async with Client(base_url + "/mcp") as client:
            names = [t.name for t in (await client.list_tools()).tools]
            assert names == list(TOOL_NAMES)
            status = text_payload(await client.call_tool("project_status", {}))
            assert status["ok"] is True and status["counts"]["queued"] == 1
            claimed = text_payload(await client.call_tool("claim_items", {"kind": "first"}))
            assert claimed["ok"] is True
            claim = claimed["claims"][0]
            assert claim["item_id"] == item_id
            viewed = await client.call_tool("view_image", {"item_id": item_id, "claim_id": claim["claim_id"]})
            assert len(image_blocks(viewed)) == 1
            assert text_payload(viewed)["is_full"] is True
            async with httpx.AsyncClient(base_url=base_url) as http:
                health = (await http.get("/api/health")).json()
                assert health["ok"] is True and health["service"] == "atlabel"
                detail = (await http.get("/api/items/" + item_id)).json()
                assert detail["item"]["status"] == "in_progress"
        async with httpx.AsyncClient(base_url=base_url) as http:
            status2 = (await http.get("/api/status")).json()
            assert status2["counts"]["in_progress"] == 1


async def test_stdio_bridge_forwards_to_daemon_and_attaches_env_metadata(project, tmp_path):
    ids = ingest_named(project, tmp_path, {"b.jpg": (640, 480, (77, 88, 99))})
    item_id = ids["b.jpg"]
    app = create_app(project, mount_mcp=True)
    env = {
        "ATLABEL_URL": "",
        "ATLABEL_ACTOR": "stdio-agent",
        "ATLABEL_MODEL": "vision-stdio",
        "ATLABEL_RUN_ID": "run-stdio",
    }
    with running_server(app) as base_url:
        env["ATLABEL_URL"] = base_url
        params = StdioServerParameters(command=sys.executable, args=["-m", "atlabel.mcp_server"], env=env)
        async with Client(params) as client:
            names = [t.name for t in (await client.list_tools()).tools]
            assert names == list(TOOL_NAMES)
            status = text_payload(await client.call_tool("project_status", {}))
            assert status["ok"] is True and status["counts"]["queued"] == 1
            claimed = text_payload(await client.call_tool("claim_items", {"kind": "first"}))
            assert claimed["ok"] is True
            claim = claimed["claims"][0]
            assert claim["item_id"] == item_id
            viewed = await client.call_tool("view_image", {"item_id": item_id, "claim_id": claim["claim_id"]})
            block = image_blocks(viewed)[0]
            assert block.mime_type == "image/jpeg" and len(base64.b64decode(block.data)) > 100
            assert text_payload(viewed)["is_full"] is True
            missing = text_payload(await client.call_tool("get_item", {"item_id": "nope"}))
            assert missing["ok"] is False and missing["error"]["code"] == "NOT_FOUND"
    detail = workflow.get_item(project, item_id)
    stored = detail["claims"][0]
    assert stored["actor"] == "stdio-agent"
    assert stored["model"] == "vision-stdio"
    assert stored["run_id"] == "run-stdio"


async def test_mcp_batch_tools_local_flow_and_image_ordering(project, tmp_path):
    ingest_named(project, tmp_path, {"a.jpg": (640, 480, (10, 20, 30)), "b.jpg": (640, 480, (40, 50, 60))})
    server = build_mcp_server(LocalBackend(project, actor="batch-local", model="m-local", run_id="r-local"))
    obj = box_object(0.2, 0.2, 0.6, 0.5, color=1, vehicle=1)
    async with Client(server) as client:
        claimed_res = await client.call_tool(
            "get_annotation_batch", {"strategy": "first", "limit": 2, "max_images": 16, "max_bytes": 6000000}
        )
        blocks = image_blocks(claimed_res)
        assert len(blocks) == 2 and all(b.mime_type == "image/jpeg" for b in blocks)
        assert all(base64.b64decode(b.data)[:2] == b"\xff\xd8" for b in blocks)
        claimed = text_payload(claimed_res)
        assert claimed["ok"] is True and claimed["claimed"] == 2
        assert [m["image_index"] for m in claimed["images"]] == [0, 1]
        items = claimed["items"]
        assert all(it["coverage_complete"] is True and it["error"] is None for it in items)

        prev_res = await client.call_tool("preview_batch", {
            "requests": [
                {"item_id": it["item_id"], "claim_id": it["claim_id"], "objects": [obj]} for it in items
            ],
            "include_image": False,
        })
        assert image_blocks(prev_res) == []
        prev = text_payload(prev_res)
        assert prev["ok"] is True and prev["succeeded"] == 2 and prev["images"] == []
        assert all(r["can_submit"] is True and r["image_included"] is False for r in prev["results"])

        view_res = await client.call_tool("view_regions_batch", {
            "requests": [{"item_id": items[0]["item_id"], "claim_id": items[0]["claim_id"], "region": [0.0, 0.0, 0.5, 0.5]}]
        })
        assert len(image_blocks(view_res)) == 1
        view_payload = text_payload(view_res)
        assert view_payload["succeeded"] == 1 and view_payload["results"][0]["ok"] is True

        submits = {
            "requests": [
                {
                    "item_id": it["item_id"], "claim_id": it["claim_id"], "expected_revision": 0,
                    "submission_id": f"mcp-batch-{i}", "objects": [obj],
                }
                for i, it in enumerate(items)
            ]
        }
        sub_res = await client.call_tool("submit_batch", submits)
        assert image_blocks(sub_res) == []
        sub = text_payload(sub_res)
        assert sub["succeeded"] == 2 and all(r["ok"] is True for r in sub["results"])
        replay = text_payload(await client.call_tool("submit_batch", submits))
        assert replay["results"] == sub["results"]
        detail = workflow.get_item(project, items[0]["item_id"])
        assert detail["item"]["status"] == "pending_review"
        assert detail["claims"][0]["actor"] == "batch-local" and detail["claims"][0]["run_id"] == "r-local"


async def test_http_backend_batch_roundtrip(project, tmp_path):
    ingest_named(project, tmp_path, {"a.jpg": (640, 480, (10, 20, 30)), "b.jpg": (640, 480, (40, 50, 60))})
    app = create_app(project, mount_mcp=False)
    backend = HttpBackend(
        "http://atlabel.test", actor="http-batch", model="vision-x", run_id="run-hb",
        transport=httpx.ASGITransport(app=app),
    )
    obj = box_object(0.2, 0.2, 0.6, 0.5, color=1, vehicle=1)
    payload, images = await backend.get_annotation_batch(strategy="first", limit=2)
    assert payload["claimed"] == 2 and len(images) == 2 == len(payload["images"])
    assert "images_base64" not in payload and "image_mime" not in payload
    items = payload["items"]
    assert all(it["coverage_complete"] is True for it in items)

    prev, prev_images = await backend.preview_batch(
        [{"item_id": it["item_id"], "claim_id": it["claim_id"], "objects": [obj]} for it in items],
        include_image=False,
    )
    assert prev_images == [] and prev["images"] == [] and prev["succeeded"] == 2
    assert all(r["can_submit"] is True and r["image_included"] is False for r in prev["results"])

    view_payload, view_images = await backend.view_regions_batch(
        [{"item_id": items[0]["item_id"], "claim_id": items[0]["claim_id"], "region": [0.0, 0.0, 0.5, 0.5]}]
    )
    assert len(view_images) == 1 and view_payload["succeeded"] == 1
    assert "images_base64" not in view_payload

    sub = await backend.submit_batch(
        [{
            "item_id": it["item_id"], "claim_id": it["claim_id"], "expected_revision": 0,
            "submission_id": f"http-batch-{i}", "objects": [obj],
        } for i, it in enumerate(items)]
    )
    assert sub["succeeded"] == 2 and all(r["ok"] is True for r in sub["results"])
    detail = await backend.get_item(items[0]["item_id"])
    assert detail["claims"][0]["actor"] == "http-batch" and detail["claims"][0]["run_id"] == "run-hb"
