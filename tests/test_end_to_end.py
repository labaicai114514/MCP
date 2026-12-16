from __future__ import annotations

import asyncio
import hashlib
import json
import re
from pathlib import Path

import httpx
import pytest
from mcp import Client

from atlabel.api import create_app
from atlabel.export import export_dataset, validate_export
from atlabel.ingest import ingest, split_for_group
from atlabel.project import save_config

from helpers import box_object, ingest_named, running_server, save_jpeg

UPSTREAM_COMMIT = "9559111f36d01702ded3ec411cad31536109b5b3"
UPSTREAM_REPO = "https://github.com/zz17360039377-sys/armor-ulm"
FLOAT_COLUMNS = (2, 3, 4, 5, 6, 7, 9, 10, 12, 13, 15, 16)
V_COLUMNS = (8, 11, 14, 17)
FLOAT_RE = re.compile(r"^\d+\.\d{6}$")


def payload_of(result):
    texts = [block.text for block in result.content if block.type == "text"]
    assert len(texts) == 1, [block.type for block in result.content]
    return json.loads(texts[0])


def images_of(result):
    return [block for block in result.content if block.type == "image"]


def error_payload(result):
    assert result.is_error is False
    data = payload_of(result)
    assert data["ok"] is False and isinstance(data["error"], dict)
    assert isinstance(data["error"]["code"], str) and data["error"]["code"]
    assert isinstance(data["error"]["fix"], str) and data["error"]["fix"]
    return data


def submit_call(item_id, claim_id, expected_revision, submission_id, objects, notes=None):
    args = {
        "item_id": item_id,
        "claim_id": claim_id,
        "expected_revision": expected_revision,
        "submission_id": submission_id,
        "objects": objects,
    }
    if notes is not None:
        args["notes"] = notes
    return args


def build_twenty_image_batch(project, tmp_path):
    """13 张 640x480、3 张 1280x1024、2 张 1920x1080、1 张 3840x2160、1 张 400x300（小目标）。"""
    project.config.split.val_ratio = 0.5
    save_config(project)
    cfg = project.config
    kinds = (
        [("std", 640, 480)] * 13
        + [("mid", 1280, 1024)] * 3
        + [("hd", 1920, 1080)] * 2
        + [("uhd", 3840, 2160)]
        + [("tiny", 400, 300)]
    )
    batch_dir = tmp_path / "batch"
    batch_dir.mkdir(parents=True, exist_ok=True)
    specs = []
    used_ids = set()
    for idx, (kind, width, height) in enumerate(kinds):
        desired = "train" if idx % 2 == 0 else "val"
        name = f"{kind}_{idx:02d}.jpg"
        path = batch_dir / name
        item_id = None
        for attempt in range(60):
            color = (
                (idx * 37 + attempt * 53 + 11) % 200 + 21,
                (idx * 29 + attempt * 31 + 17) % 200 + 23,
                (idx * 19 + attempt * 47 + 23) % 200 + 29,
            )
            save_jpeg(path, width, height, color=color)
            candidate = hashlib.sha256(path.read_bytes()).hexdigest()[:16]
            if candidate in used_ids:
                continue
            if split_for_group(cfg, "item:" + candidate) == desired:
                item_id = candidate
                break
        assert item_id is not None, f"cannot find a {desired} image for {name}"
        used_ids.add(item_id)
        specs.append(
            {
                "name": name,
                "kind": kind,
                "width": width,
                "height": height,
                "item_id": item_id,
                "split": desired,
                "color_id": idx % 3,
                "vehicle_id": idx % 7,
            }
        )
    return batch_dir, specs


def pixel_object(corners_px, width, height, color_id, vehicle_id, view_id=None):
    obj = {
        "color_id": color_id,
        "vehicle_id": vehicle_id,
        "corners": [
            {"x": round(px / width, 6), "y": round(py / height, 6), "v": 2} for px, py in corners_px
        ],
    }
    if view_id is not None:
        obj["view_id"] = view_id
    return obj


def object_corners_px(spec):
    """返回 lt, lb, rb, rt 四个原图像素角点。"""
    width, height = spec["width"], spec["height"]
    if spec["kind"] == "tiny":
        return [(120.0, 100.0), (120.0, 110.0), (140.0, 110.0), (140.0, 100.0)]
    x0, y0, x1, y1 = 0.30 * width, 0.35 * height, 0.60 * width, 0.55 * height
    return [(x0, y0), (x0, y1), (x1, y1), (x1, y0)]


async def test_mcp_client_annotates_twenty_images_and_export_after_acceptance(project, tmp_path):
    batch_dir, specs = build_twenty_image_batch(project, tmp_path)
    report = ingest(project, [batch_dir])
    assert report["new_items"] == 20
    assert report["by_split"] == {"train": 10, "val": 10}
    assert report["split_basis"] == "file_hash"
    assert report["leakage_risk"] is True
    assert report["flags"] == {"LOW_RES": 1, "HIGH_RES": 0, "EXTREME_ASPECT": 0}
    spec_by_id = {spec["item_id"]: spec for spec in specs}
    submitted = {}

    app = create_app(project, mount_mcp=True)
    with running_server(app) as base_url:
        async with Client(base_url + "/mcp") as client:
            status0 = payload_of(await client.call_tool("project_status", {}))
            assert status0["ok"] is True and status0["items_total"] == 20
            assert status0["counts"]["queued"] == 20
            assert status0["small_object"] == {"px": 48.0, "min_view_px": 160.0, "margin": 0.15}

            claim_batches = 0
            while True:
                claimed = payload_of(await client.call_tool("claim_items", {"kind": "auto", "limit": 2}))
                assert claimed["ok"] is True
                if not claimed["claims"]:
                    break
                claim_batches += 1
                assert claim_batches <= 12
                for claim in claimed["claims"]:
                    item_id = claim["item_id"]
                    claim_id = claim["claim_id"]
                    spec = spec_by_id[item_id]
                    assert claim["task_type"] == "first" and claim["current_revision"] == 0
                    assert (claim["width"], claim["height"]) == (spec["width"], spec["height"])
                    assert claim["split"] == spec["split"]
                    assert claim["last_rejection"] is None

                    plan = payload_of(await client.call_tool("scan_plan", {"item_id": item_id}))
                    assert plan["ok"] is True and plan["tile_count"] == len(plan["tiles"]) >= 1
                    best = plan["preset"]["return_long_side"]
                    assert 256 <= best <= 1600

                    full_res = await client.call_tool("view_image", {"item_id": item_id, "claim_id": claim_id})
                    assert len(images_of(full_res)) == 1
                    full = payload_of(full_res)
                    assert full["ok"] is True and full["is_full"] is True
                    assert full["coverage"]["full_viewed"] is True

                    tile_payload = None
                    for tile in plan["tiles"]:
                        tile_res = await client.call_tool(
                            "view_image",
                            {"item_id": item_id, "claim_id": claim_id, "region": tile["region"], "max_side": best},
                        )
                        assert len(images_of(tile_res)) == 1
                        tile_payload = payload_of(tile_res)
                        assert tile_payload["ok"] is True
                        assert tile_payload["region_px"] == tile["px_region"]
                    assert tile_payload is not None
                    assert tile_payload["coverage"]["coverage_complete"] is True
                    assert tile_payload["coverage"]["tiles_missing"] == []

                    corners_px = object_corners_px(spec)
                    objects = [
                        pixel_object(corners_px, spec["width"], spec["height"], spec["color_id"], spec["vehicle_id"])
                    ]
                    preview_res = await client.call_tool(
                        "preview_annotation", {"item_id": item_id, "claim_id": claim_id, "objects": objects}
                    )
                    assert len(images_of(preview_res)) == 1
                    preview = payload_of(preview_res)
                    assert preview["ok"] is True and preview["errors"] == [], preview
                    assert preview["evidence"]["coverage_complete"] is True

                    zoom_rounds = 0
                    while not preview["can_submit"]:
                        zoom_rounds += 1
                        assert zoom_rounds <= 3, preview["evidence"]
                        failures = preview["evidence"]["insufficient_zoom"]
                        assert failures, preview["evidence"]
                        need = failures[0]
                        assert need["required"] is True and need["ok"] is False and need["object_index"] == 0
                        zoom_res = await client.call_tool(
                            "view_image",
                            {"item_id": item_id, "claim_id": claim_id, "region": need["min_region"], "max_side": 1600},
                        )
                        assert len(images_of(zoom_res)) == 1
                        zoom = payload_of(zoom_res)
                        assert zoom["ok"] is True
                        rx0, ry0, rx1, ry1 = zoom["region_px"]
                        local = [
                            {"x": round((px - rx0) / (rx1 - rx0), 6), "y": round((py - ry0) / (ry1 - ry0), 6), "v": 2}
                            for px, py in corners_px
                        ]
                        objects = [
                            {
                                "color_id": spec["color_id"],
                                "vehicle_id": spec["vehicle_id"],
                                "view_id": zoom["view_id"],
                                "corners": local,
                            }
                        ]
                        preview_res = await client.call_tool(
                            "preview_annotation", {"item_id": item_id, "claim_id": claim_id, "objects": objects}
                        )
                        assert len(images_of(preview_res)) == 1
                        preview = payload_of(preview_res)
                        assert preview["ok"] is True and preview["errors"] == [], preview
                    assert zoom_rounds == (1 if spec["kind"] == "tiny" else 0)
                    assert preview["evidence"]["small_objects_ok"] is True

                    expected_bbox = [
                        corners_px[0][0] / spec["width"],
                        corners_px[0][1] / spec["height"],
                        corners_px[2][0] / spec["width"],
                        corners_px[2][1] / spec["height"],
                    ]
                    assert preview["objects"][0]["bbox"] == pytest.approx(expected_bbox, abs=1e-4)
                    assert preview["objects"][0]["color_id"] == spec["color_id"]
                    assert preview["objects"][0]["vehicle_id"] == spec["vehicle_id"]
                    assert len(preview["objects"][0]["corners"]) == 4

                    submit_args = submit_call(
                        item_id, claim_id, claim["current_revision"], "e2e-" + item_id, objects,
                        notes="e2e " + spec["kind"],
                    )
                    submitted_payload = payload_of(await client.call_tool("submit_annotation", submit_args))
                    assert submitted_payload["ok"] is True, submitted_payload
                    assert submitted_payload["status"] == "pending_review"
                    assert submitted_payload["revision_no"] == 1
                    assert submitted_payload["objects_digest"] == preview["objects_digest"]
                    assert submitted_payload["objects"][0]["bbox"] == pytest.approx(expected_bbox, abs=1e-4)
                    lines = submitted_payload["label_lines"]
                    assert len(lines) == 1
                    tokens = lines[0].split(" ")
                    assert len(tokens) == 18
                    assert tokens[0] == str(spec["color_id"]) and tokens[1] == str(spec["vehicle_id"])
                    assert float(tokens[4]) == pytest.approx(expected_bbox[2] - expected_bbox[0], abs=1e-6)
                    assert float(tokens[5]) == pytest.approx(expected_bbox[3] - expected_bbox[1], abs=1e-6)

                    replay = payload_of(await client.call_tool("submit_annotation", submit_args))
                    assert replay == submitted_payload
                    submitted[item_id] = {"line": lines[0], "spec": spec}

                    closed = error_payload(
                        await client.call_tool("view_image", {"item_id": item_id, "claim_id": claim_id})
                    )
                    assert closed["error"]["code"] == "CLAIM_LOST"

            assert len(submitted) == 20 and set(submitted) == set(spec_by_id)
            status1 = payload_of(await client.call_tool("project_status", {}))
            assert status1["counts"]["pending_review"] == 20
            assert status1["counts"]["queued"] == 0 and status1["counts"]["in_progress"] == 0
            assert status1["claimable"] == {"first": 0, "rework": 0}

            async with httpx.AsyncClient(base_url=base_url) as http:
                listing_resp = await http.get("/api/items", params={"status": "pending_review", "limit": 100})
                assert listing_resp.status_code == 200
                listing = listing_resp.json()
                assert listing["ok"] is True and listing["total"] == 20 and len(listing["items"]) == 20
                for entry in listing["items"]:
                    detail = (await http.get("/api/items/" + entry["item_id"])).json()
                    assert detail["item"]["status"] == "pending_review"
                    assert detail["active_revision"]["revision_no"] == 1
                    review_resp = await http.post(
                        "/api/items/" + entry["item_id"] + "/reviews",
                        json={
                            "decision": "accepted",
                            "reviewer": "e2e-human",
                            "expected_revision": detail["item"]["current_revision"],
                        },
                    )
                    assert review_resp.status_code == 200, review_resp.text
                    review = review_resp.json()
                    assert review["ok"] is True and review["decision"] == "accepted"
                    assert review["status"] == "accepted"
                final_status = (await http.get("/api/status")).json()
                assert final_status["counts"]["accepted"] == 20
                assert final_status["counts"]["pending_review"] == 0

    result = export_dataset(project, export_id="e2e_exp")
    out_dir = project.exports_dir / "e2e_exp"
    assert result["ok"] is True and result["export_id"] == "e2e_exp"
    assert Path(result["path"]) == out_dir
    counts = result["counts"]
    assert counts["exported_total"] == 20 and counts["train"] == 10 and counts["val"] == 10
    assert counts["objects_total"] == 20 and counts["empty_exported"] == 0
    assert counts["excluded"]["accepted_total"] == 20
    assert result["flags_counts"] == {"LOW_RES": 1, "HIGH_RES": 0, "EXTREME_ASPECT": 0}
    policy = result["split_policy"]
    assert policy["configured_basis"] == "file_hash" and policy["val_ratio"] == 0.5
    assert policy["leakage_risk"] is True
    assert policy["basis_counts"] == {"group_ranges": 0, "file_hash": 20}
    assert result["validation"]["ok"] is True
    assert (out_dir / "data.yaml").is_file()

    check = validate_export(out_dir)
    assert check["ok"] is True and check["errors"] == []
    assert check["stats"]["label_lines"] == 20
    assert check["stats"]["images"] == {"train": 10, "val": 10}

    manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["export_id"] == "e2e_exp"
    assert manifest["upstream"] == {"repo": UPSTREAM_REPO, "commit": UPSTREAM_COMMIT}
    assert manifest["contract_version"] == "armor-ulm-18col@9559111"
    assert manifest["include_empty"] is False
    assert manifest["split_policy"]["leakage_risk"] is True
    assert manifest["counts"]["exported_total"] == 20
    assert manifest["counts"]["train"] == 10 and manifest["counts"]["val"] == 10
    assert manifest["counts"]["objects_total"] == 20
    assert manifest["db_snapshot"]["items_total"] == 20
    assert manifest["flags_counts"]["LOW_RES"] == 1
    assert len(manifest["files"]) == 40

    by_item = {entry["item_id"]: entry for entry in manifest["items"]}
    assert set(by_item) == set(spec_by_id)
    for item_id, entry in by_item.items():
        spec = spec_by_id[item_id]
        assert entry["split"] == spec["split"]
        assert entry["object_count"] == 1 and entry["revision_no"] == 1
        assert entry["accepted_by"] == "e2e-human"
        assert entry["image"] == f"images/{spec['split']}/at_{item_id}.jpg"
        assert entry["label"] == f"labels/{spec['split']}/at_{item_id}.txt"
        canonical = project.images_dir / (item_id + ".jpg")
        exported = out_dir / entry["image"]
        assert exported.is_file() and exported.read_bytes() == canonical.read_bytes()

    label_files = sorted(out_dir.glob("labels/*/at_*.txt"))
    assert len(label_files) == 20
    seen = set()
    allowed_vehicles = {str(v) for v in range(7)}
    for path in label_files:
        item_id = path.stem[len("at_"):]
        seen.add(item_id)
        text = path.read_text(encoding="utf-8")
        assert text.endswith("\n")
        lines = text.splitlines()
        assert lines == [submitted[item_id]["line"]]
        spec = spec_by_id[item_id]
        assert path.parent.name == spec["split"]
        tokens = lines[0].split(" ")
        assert len(tokens) == 18
        assert tokens[0] in {"0", "1", "2"} and tokens[0] == str(spec["color_id"])
        assert tokens[1] in allowed_vehicles and tokens[1] == str(spec["vehicle_id"])
        for idx in FLOAT_COLUMNS:
            assert FLOAT_RE.match(tokens[idx]), (item_id, idx, tokens[idx])
            assert 0.0 <= float(tokens[idx]) <= 1.0
        for idx in V_COLUMNS:
            assert tokens[idx] in {"0", "1", "2"}
    assert seen == set(spec_by_id)
    assert len(list((out_dir / "images" / "train").glob("*.jpg"))) == 10
    assert len(list((out_dir / "images" / "val").glob("*.jpg"))) == 10


async def test_mcp_client_gates_lease_recovery_and_zoom(project, tmp_path):
    app = create_app(project, mount_mcp=True)
    with running_server(app) as base_url:
        async with Client(base_url + "/mcp") as client:
            # ---------- Part A：全图/分块覆盖、预览一致性与非法对象 ----------
            gate_id = ingest_named(project, tmp_path, {"gate.jpg": (1280, 1024, (10, 20, 30))})["gate.jpg"]
            claimed = payload_of(await client.call_tool("claim_items", {"kind": "first", "limit": 1}))
            assert claimed["ok"] is True and len(claimed["claims"]) == 1
            claim = claimed["claims"][0]
            item_id = claim["item_id"]
            claim_id = claim["claim_id"]
            assert item_id == gate_id
            assert claim["task_type"] == "first" and claim["current_revision"] == 0
            assert (claim["width"], claim["height"]) == (1280, 1024)

            plan = payload_of(await client.call_tool("scan_plan", {"item_id": item_id}))
            assert plan["ok"] is True and plan["tile_count"] == 4
            assert (plan["cols"], plan["rows"]) == (2, 2)
            assert [tile["index"] for tile in plan["tiles"]] == [0, 1, 2, 3]
            best = plan["preset"]["return_long_side"]

            obj = box_object(0.2, 0.2, 0.6, 0.5, color=1, vehicle=3)
            preview0_res = await client.call_tool(
                "preview_annotation", {"item_id": item_id, "claim_id": claim_id, "objects": [obj]}
            )
            assert len(images_of(preview0_res)) == 1
            preview0 = payload_of(preview0_res)
            assert preview0["ok"] is True and preview0["errors"] == []
            assert preview0["can_submit"] is False
            assert preview0["evidence"]["coverage_complete"] is False
            assert preview0["evidence"]["tiles_missing"] == [0, 1, 2, 3]

            no_view = error_payload(
                await client.call_tool("submit_annotation", submit_call(item_id, claim_id, 0, "gate-1", [obj]))
            )
            assert no_view["error"]["code"] == "COVERAGE_INCOMPLETE"
            assert no_view["error"]["details"]["full_viewed"] is False
            assert no_view["error"]["details"]["tiles_missing"] == [0, 1, 2, 3]

            full_res = await client.call_tool("view_image", {"item_id": item_id, "claim_id": claim_id})
            assert len(images_of(full_res)) == 1
            full = payload_of(full_res)
            assert full["is_full"] is True and full["coverage"]["full_viewed"] is True
            assert full["coverage"]["coverage_complete"] is False
            assert full["coverage"]["tiles_missing"] == [0, 1, 2, 3]

            only_full = error_payload(
                await client.call_tool("submit_annotation", submit_call(item_id, claim_id, 0, "gate-2", [obj]))
            )
            assert only_full["error"]["code"] == "COVERAGE_INCOMPLETE"
            assert only_full["error"]["details"]["full_viewed"] is True
            assert only_full["error"]["details"]["tiles_missing"] == [0, 1, 2, 3]

            wide_res = await client.call_tool(
                "view_image",
                {"item_id": item_id, "claim_id": claim_id, "region": [0.0, 0.0, 0.75, 0.75], "max_side": best},
            )
            assert len(images_of(wide_res)) == 1
            wide = payload_of(wide_res)
            assert wide["region_px"] == [0, 0, 960, 768]
            assert wide["coverage"]["tiles_missing"] == [0, 1, 2, 3]

            still_missing = error_payload(
                await client.call_tool("submit_annotation", submit_call(item_id, claim_id, 0, "gate-3", [obj]))
            )
            assert still_missing["error"]["code"] == "COVERAGE_INCOMPLETE"
            assert still_missing["error"]["details"]["tiles_missing"] == [0, 1, 2, 3]

            last_tile = None
            for tile in plan["tiles"]:
                tile_res = await client.call_tool(
                    "view_image",
                    {"item_id": item_id, "claim_id": claim_id, "region": tile["region"], "max_side": best},
                )
                assert len(images_of(tile_res)) == 1
                last_tile = payload_of(tile_res)
                assert last_tile["region_px"] == tile["px_region"]
            assert last_tile is not None
            assert last_tile["coverage"]["full_viewed"] is True
            assert last_tile["coverage"]["coverage_complete"] is True
            assert last_tile["coverage"]["tiles_missing"] == []

            preview1 = payload_of(
                await client.call_tool(
                    "preview_annotation", {"item_id": item_id, "claim_id": claim_id, "objects": [obj]}
                )
            )
            assert preview1["ok"] is True and preview1["errors"] == [] and preview1["can_submit"] is True
            assert preview1["objects"][0]["bbox"] == pytest.approx([0.2, 0.2, 0.6, 0.5], abs=1e-6)

            moved = box_object(0.2, 0.2, 0.6, 0.52, color=1, vehicle=3)
            stale = error_payload(
                await client.call_tool("submit_annotation", submit_call(item_id, claim_id, 0, "gate-4", [moved]))
            )
            assert stale["error"]["code"] == "PREVIEW_REQUIRED"
            assert stale["error"]["details"]["preview"]["reason"] == "OBJECTS_CHANGED_SINCE_PREVIEW"

            bad_obj = {"color_id": 9, "vehicle_id": 0, "corners": [{"x": 0.1, "y": 0.1, "v": 2}]}
            bad_res = await client.call_tool(
                "preview_annotation", {"item_id": item_id, "claim_id": claim_id, "objects": [bad_obj]}
            )
            bad = error_payload(bad_res)
            assert bad["error"]["code"] == "OBJECT_INVALID"

            preview2_res = await client.call_tool(
                "preview_annotation", {"item_id": item_id, "claim_id": claim_id, "objects": [moved]}
            )
            assert len(images_of(preview2_res)) == 1
            preview2 = payload_of(preview2_res)
            assert preview2["can_submit"] is True and preview2["errors"] == []

            submitted = payload_of(
                await client.call_tool(
                    "submit_annotation", submit_call(item_id, claim_id, 0, "gate-5", [moved], notes="gate pass")
                )
            )
            assert submitted["ok"] is True and submitted["status"] == "pending_review"
            assert submitted["revision_no"] == 1
            tokens = submitted["label_lines"][0].split(" ")
            assert len(tokens) == 18 and tokens[0] == "1" and tokens[1] == "3"
            assert float(tokens[2]) == pytest.approx(0.4, abs=1e-6)
            assert float(tokens[3]) == pytest.approx(0.36, abs=1e-6)
            assert float(tokens[4]) == pytest.approx(0.4, abs=1e-6)
            assert float(tokens[5]) == pytest.approx(0.32, abs=1e-6)

            # ---------- Part B：租约过期后旧 claim 失效、重新认领 ----------
            single_id = ingest_named(project, tmp_path, {"single.jpg": (640, 480, (11, 22, 33))})["single.jpg"]
            first_claim_resp = payload_of(
                await client.call_tool("claim_items", {"kind": "auto", "limit": 1, "lease_seconds": 1})
            )
            assert first_claim_resp["ok"] is True and len(first_claim_resp["claims"]) == 1
            first_claim = first_claim_resp["claims"][0]
            assert first_claim["item_id"] == single_id and first_claim["task_type"] == "first"

            await asyncio.sleep(1.3)

            second_claim_resp = payload_of(await client.call_tool("claim_items", {"kind": "auto", "limit": 1}))
            assert second_claim_resp["ok"] is True and len(second_claim_resp["claims"]) == 1
            second_claim = second_claim_resp["claims"][0]
            assert second_claim["item_id"] == single_id and second_claim["task_type"] == "first"
            assert second_claim["claim_id"] != first_claim["claim_id"]

            expired = error_payload(
                await client.call_tool("view_image", {"item_id": single_id, "claim_id": first_claim["claim_id"]})
            )
            assert expired["error"]["code"] == "LEASE_EXPIRED"

            # ---------- Part C：单分块即全图、20px 小目标放大闸门与 view_id 局部坐标 ----------
            claim_id2 = second_claim["claim_id"]
            plan2 = payload_of(await client.call_tool("scan_plan", {"item_id": single_id}))
            assert plan2["ok"] is True and plan2["tile_count"] == 1
            assert plan2["tiles"][0]["px_region"] == [0, 0, 640, 480]
            assert plan2["preset"]["name"] == "standard"

            full2_res = await client.call_tool("view_image", {"item_id": single_id, "claim_id": claim_id2})
            assert len(images_of(full2_res)) == 1
            full2 = payload_of(full2_res)
            assert full2["is_full"] is True
            assert full2["coverage"]["full_viewed"] is True
            assert full2["coverage"]["coverage_complete"] is True
            assert full2["coverage"]["tiles_missing"] == []

            corners_px = [(300.0, 200.0), (300.0, 212.0), (320.0, 212.0), (320.0, 200.0)]
            tiny = pixel_object(corners_px, 640, 480, 2, 0)
            preview3_res = await client.call_tool(
                "preview_annotation", {"item_id": single_id, "claim_id": claim_id2, "objects": [tiny]}
            )
            assert len(images_of(preview3_res)) == 1
            preview3 = payload_of(preview3_res)
            assert preview3["ok"] is True and preview3["errors"] == []
            assert preview3["can_submit"] is False
            ev = preview3["evidence"]
            assert ev["coverage_complete"] is True and ev["preview_ok"] is True
            assert ev["small_objects_ok"] is False
            assert len(ev["insufficient_zoom"]) == 1
            need = ev["insufficient_zoom"][0]
            assert need["object_index"] == 0 and need["required"] is True and need["ok"] is False
            assert need["object_long_px"] == pytest.approx(20.0, abs=0.05)
            assert need["min_view_px"] == 160.0
            min_region = need["min_region"]
            assert len(min_region) == 4

            zoom_err = error_payload(
                await client.call_tool("submit_annotation", submit_call(single_id, claim_id2, 0, "zoom-1", [tiny]))
            )
            assert zoom_err["error"]["code"] == "INSUFFICIENT_ZOOM"
            details = zoom_err["error"]["details"]
            assert details["small_object_px"] == 48.0
            assert details["min_view_px"] == 160.0
            assert details["margin"] == 0.15
            assert "objects" in details and len(details["objects"]) == 1
            assert details["objects"][0]["object_index"] == 0
            assert details["objects"][0]["min_region"] == pytest.approx(min_region, abs=1e-6)

            zoom_res = await client.call_tool(
                "view_image", {"item_id": single_id, "claim_id": claim_id2, "region": min_region, "max_side": 1600}
            )
            assert len(images_of(zoom_res)) == 1
            zoom = payload_of(zoom_res)
            assert zoom["ok"] is True
            rx0, ry0, rx1, ry1 = zoom["region_px"]
            assert rx0 <= 300 and ry0 <= 200 and rx1 >= 320 and ry1 >= 212
            assert max(zoom["out_width"], zoom["out_height"]) == 1600
            local = [
                {"x": round((px - rx0) / (rx1 - rx0), 6), "y": round((py - ry0) / (ry1 - ry0), 6), "v": 2}
                for px, py in corners_px
            ]
            tiny_local = {"color_id": 2, "vehicle_id": 0, "view_id": zoom["view_id"], "corners": local}
            preview4_res = await client.call_tool(
                "preview_annotation", {"item_id": single_id, "claim_id": claim_id2, "objects": [tiny_local]}
            )
            assert len(images_of(preview4_res)) == 1
            preview4 = payload_of(preview4_res)
            assert preview4["ok"] is True and preview4["errors"] == []
            assert preview4["can_submit"] is True
            assert preview4["evidence"]["small_objects_ok"] is True
            expected_bbox = [300.0 / 640, 200.0 / 480, 320.0 / 640, 212.0 / 480]
            assert preview4["objects"][0]["bbox"] == pytest.approx(expected_bbox, abs=1e-4)

            submitted2 = payload_of(
                await client.call_tool(
                    "submit_annotation",
                    submit_call(single_id, claim_id2, 0, "zoom-2", [tiny_local], notes="tiny via zoom"),
                )
            )
            assert submitted2["ok"] is True and submitted2["revision_no"] == 1
            assert submitted2["status"] == "pending_review"
            assert submitted2["objects_digest"] == preview4["objects_digest"]
            assert submitted2["objects"][0]["bbox"] == pytest.approx(expected_bbox, abs=1e-4)
            tokens2 = submitted2["label_lines"][0].split(" ")
            assert len(tokens2) == 18 and tokens2[0] == "2" and tokens2[1] == "0"
            for idx in FLOAT_COLUMNS:
                assert FLOAT_RE.match(tokens2[idx])
            for idx in V_COLUMNS:
                assert tokens2[idx] == "2"
