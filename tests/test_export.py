import io
import json
import shutil

import pytest
import yaml

from atlabel import workflow
from atlabel.contracts import render_data_yaml
from atlabel.errors import AppError
from atlabel.export import UPSTREAM_COMMIT, export_dataset, validate_export
from atlabel.project import load_project, save_config

from helpers import box_object, force_reject, rows, save_jpeg, view_all


def annotate_and_accept(project, tmp_path, objs=None, notes=None, color=(20, 30, 40), w=640, h=480, name=None):
    import uuid

    from atlabel.ingest import ingest

    fname = name or f"img_{uuid.uuid4().hex[:8]}.jpg"
    src = tmp_path / f"src_{uuid.uuid4().hex[:8]}"
    save_jpeg(src / fname, w, h, color)
    ingest(project, [src])
    conn = project.db()
    try:
        row = conn.execute(
            "SELECT s.item_id, i.split FROM item_sources s JOIN items i ON i.item_id = s.item_id WHERE s.original_name = ?",
            (fname,),
        ).fetchone()
    finally:
        conn.close()
    item_id = row["item_id"]
    split = row["split"]
    claim = workflow.claim_items(project, kind="first", limit=1)["claims"][0]
    assert claim["item_id"] == item_id
    cid = claim["claim_id"]
    view_all(project, item_id, cid)
    objects = [box_object(0.2, 0.2, 0.6, 0.6)] if objs is None else objs
    workflow.preview_annotation(project, item_id, cid, objects)
    workflow.submit_annotation(project, item_id, cid, 0, f"sub-{item_id}-1", objects, notes=notes)
    workflow.review_item(project, item_id, "accepted", reviewer="tester", expected_revision=1)
    return item_id, split


def build_balanced_accepted(project, tmp_path, min_each=2, max_items=40):
    project.config.split.val_ratio = 0.5
    save_config(project)
    accepted = []
    for n in range(max_items):
        color = ((n * 37) % 256, (n * 71) % 256, (n * 113) % 256)
        item_id, split = annotate_and_accept(project, tmp_path, color=color, name=f"bal_{n:03d}.jpg")
        accepted.append((item_id, split))
        train = sum(1 for _, s in accepted if s == "train")
        val = sum(1 for _, s in accepted if s == "val")
        if train >= min_each and val >= min_each:
            return accepted
    raise AssertionError("could not obtain both splits")


def test_export_manifest_validation_and_empty_exclusion(project, tmp_path):
    accepted = build_balanced_accepted(project, tmp_path)
    empty_item, _empty_split = annotate_and_accept(project, tmp_path, objs=[], notes="no armor", color=(200, 200, 10), name="empty_extra.jpg")

    res = export_dataset(project, export_id="exp_v1")
    assert res["ok"] is True and res["export_id"] == "exp_v1"
    export_dir = project.exports_dir / "exp_v1"
    assert export_dir.is_dir() and res["path"] == str(export_dir)
    counts = res["counts"]
    assert counts["exported_total"] == len(accepted)
    assert counts["train"] + counts["val"] == len(accepted)
    assert counts["train"] >= 2 and counts["val"] >= 2
    assert counts["objects_total"] == len(accepted)
    assert counts["small_objects"] == 0
    assert counts["excluded"]["accepted_empty_excluded"] == 1
    assert counts["class_counts"]["red_outpost"] == len(accepted)
    assert sum(counts["class_counts"].values()) == len(accepted)
    assert len(counts["class_counts"]) == 21
    assert res["validation"]["ok"] is True
    assert res["validation"]["stats"]["images"]["train"] == counts["train"]
    assert res["validation"]["stats"]["images"]["val"] == counts["val"]
    assert res["validation"]["stats"]["label_lines"] == len(accepted)
    assert res["split_policy"]["leakage_risk"] is True

    assert (export_dir / "data.yaml").read_text(encoding="utf-8") == render_data_yaml()
    doc = yaml.safe_load((export_dir / "data.yaml").read_text(encoding="utf-8"))
    assert doc["nc"] == 21 and doc["nc_vehicle"] == 7 and doc["nc_color"] == 3
    assert doc["kpt_shape"] == [4, 3] and doc["flip_idx"] == [1, 0, 3, 2]

    manifest = json.loads((export_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["export_id"] == "exp_v1"
    assert manifest["contract_version"] == "armor-ulm-18col@9559111"
    assert manifest["upstream"]["commit"] == UPSTREAM_COMMIT
    assert manifest["include_empty"] is False
    assert manifest["counts"]["exported_total"] == len(accepted)
    assert manifest["resolution_histogram"] == {"640x480": len(accepted)}
    assert manifest["aspect_ratio_histogram"] == {"1.33": len(accepted)}
    assert manifest["flags_counts"] == {"LOW_RES": 0, "HIGH_RES": 0, "EXTREME_ASPECT": 0}
    assert manifest["statistics"]["accepted_first_pass"] == len(accepted) + 1
    assert len(manifest["files"]) == 2 * len(accepted)
    assert len(manifest["items"]) == len(accepted)
    assert all(it["item_id"] != empty_item for it in manifest["items"])
    assert all("revision_hash" in it and "sources" in it for it in manifest["items"])
    assert rows(project, "SELECT export_id, total, train_count, val_count FROM exports")[0] == {
        "export_id": "exp_v1", "total": len(accepted), "train_count": counts["train"], "val_count": counts["val"],
    }

    # 抽查一个标签文件与图片
    first = manifest["items"][0]
    label_text = (export_dir / first["label"]).read_text(encoding="utf-8")
    tokens = label_text.split()
    assert len(tokens) == 18 and tokens[0:2] == ["0", "5"]
    assert tokens[2:6] == ["0.400000", "0.400000", "0.400000", "0.400000"]
    assert (export_dir / first["image"]).read_bytes() == project.image_path(
        rows(project, "SELECT rel_path FROM items WHERE item_id = ?", first["item_id"])[0]["rel_path"]
    ).read_bytes()
    assert validate_export(export_dir)["ok"] is True

    with pytest.raises(AppError) as exists:
        export_dataset(project, export_id="exp_v1")
    assert exists.value.code == "EXPORT_INVALID"
    for bad_id in ("../evil", "a/b", "", "x" * 80, "abc\n", "abc.", "CON", "nul.txt", "com1.log", "LPT9", "aux", "prn"):
        with pytest.raises(AppError) as bad:
            export_dataset(project, export_id=bad_id)
        assert bad.value.code == "EXPORT_INVALID"

    # 非尾部点的普通 id 仍然可用
    res_dotted = export_dataset(project, export_id="exp.v3-ok")
    assert res_dotted["ok"] is True and res_dotted["validation"]["ok"] is True

    res2 = export_dataset(project, include_empty=True, export_id="exp_v2")
    assert res2["validation"]["ok"] is True
    assert res2["counts"]["exported_total"] == len(accepted) + 1
    manifest2 = json.loads((project.exports_dir / "exp_v2" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest2["include_empty"] is True
    empty_meta = next(it for it in manifest2["items"] if it["item_id"] == empty_item)
    assert (project.exports_dir / "exp_v2" / empty_meta["label"]).read_text(encoding="utf-8") == ""
    assert validate_export(project.exports_dir / "exp_v2", allow_empty=True)["ok"] is True


def test_export_excludes_pending_rework_discarded_and_requires_accepted(tmp_path):
    import uuid

    from atlabel.ingest import ingest
    from atlabel.project import create_project

    p = create_project(tmp_path / "fresh", "fresh")
    with pytest.raises(AppError) as none_ready:
        export_dataset(p, export_id="exp_none")
    assert none_ready.value.code == "EXPORT_INVALID"
    assert none_ready.value.details == {"train": 0, "val": 0}

    accepted = build_balanced_accepted(p, tmp_path, min_each=1)
    accepted_ids = {i for i, _ in accepted}
    obj = box_object(0.2, 0.2, 0.6, 0.6)

    def ingest_only(name, color):
        src = tmp_path / f"src_{uuid.uuid4().hex[:8]}"
        save_jpeg(src / name, 640, 480, color)
        ingest(p, [src])
        conn = p.db()
        try:
            return conn.execute("SELECT item_id FROM item_sources WHERE original_name = ?", (name,)).fetchone()["item_id"]
        finally:
            conn.close()

    def claim_and_view(name, color):
        item_id = ingest_only(name, color)
        claim = workflow.claim_items(p, kind="first", limit=1)["claims"][0]
        assert claim["item_id"] == item_id
        view_all(p, item_id, claim["claim_id"])
        return item_id, claim["claim_id"]

    # 1) pending_review：已提交待人工复核
    pending_item, cid = claim_and_view("pend.jpg", (9, 9, 9))
    workflow.preview_annotation(p, pending_item, cid, [obj])
    workflow.submit_annotation(p, pending_item, cid, 0, f"sub-{pending_item}-1", [obj])

    # 2) discarded：人工 IMAGE_UNUSABLE → rework → confirm_discard
    disc_item, cid = claim_and_view("disc.jpg", (8, 8, 8))
    workflow.preview_annotation(p, disc_item, cid, [])
    workflow.submit_annotation(p, disc_item, cid, 0, f"sub-{disc_item}-1", [])
    force_reject(p, disc_item, "IMAGE_UNUSABLE", "无装甲板", ["NO_ARMOR"])
    rc = workflow.claim_items(p, kind="rework", limit=1)["claims"][0]
    assert rc["item_id"] == disc_item
    view_all(p, disc_item, rc["claim_id"])
    workflow.confirm_discard(p, disc_item, rc["claim_id"], "NO_ARMOR", "确认无装甲板")

    # 3) rework：被驳回后等待二次审查
    rework_item, cid = claim_and_view("rework.jpg", (7, 7, 7))
    workflow.preview_annotation(p, rework_item, cid, [obj])
    workflow.submit_annotation(p, rework_item, cid, 0, f"sub-{rework_item}-1", [obj])
    force_reject(p, rework_item, "BOX_CORNER_ERROR", "角点偏了", [])

    res = export_dataset(p, export_id="exp_mix")
    counts = res["counts"]
    assert counts["exported_total"] == len(accepted)
    assert counts["excluded"]["by_status"]["pending_review"] == 1
    assert counts["excluded"]["by_status"]["rework"] == 1
    assert counts["excluded"]["by_status"]["discarded"] == 1
    manifest = json.loads((p.exports_dir / "exp_mix" / "manifest.json").read_text(encoding="utf-8"))
    exported_ids = {it["item_id"] for it in manifest["items"]}
    assert exported_ids == accepted_ids
    assert not ({pending_item, disc_item, rework_item} & exported_ids)


def test_validate_export_detects_tampering(project, tmp_path):
    build_balanced_accepted(project, tmp_path, min_each=1)
    res = export_dataset(project, export_id="exp_ok")
    good = project.exports_dir / "exp_ok"
    manifest = json.loads((good / "manifest.json").read_text(encoding="utf-8"))
    label_rel = manifest["items"][0]["label"]
    image_rel = manifest["items"][0]["image"]
    good_label = (good / label_rel).read_text(encoding="utf-8")

    def tampered(name):
        dst = tmp_path / f"tamper_{name}"
        shutil.copytree(good, dst)
        return dst

    d1 = tampered("vehicle_collision")
    (d1 / label_rel).write_text(good_label + "0 7 0.5 0.5 0.1 0.1 0.45 0.45 2 0.45 0.55 2 0.55 0.55 2 0.55 0.45 2\n", encoding="utf-8")
    r1 = validate_export(d1)
    assert r1["ok"] is False
    assert any("vehicle_id 7" in e for e in r1["errors"])

    d2 = tampered("short_line")
    (d2 / label_rel).write_text(good_label + "0 5 0.5 0.5 0.1 0.1 0.45 0.45 2 0.45 0.55 2 0.55 0.55 2 0.55 0.45\n", encoding="utf-8")
    r2 = validate_export(d2)
    assert r2["ok"] is False
    assert any("expected 18 columns" in e for e in r2["errors"])

    d3 = tampered("yaml")
    (d3 / "data.yaml").write_text((good / "data.yaml").read_text(encoding="utf-8").replace("nc: 21", "nc: 20"), encoding="utf-8")
    r3 = validate_export(d3)
    assert r3["ok"] is False
    assert any("data.yaml" in e for e in r3["errors"])

    d4 = tampered("missing_image")
    (d4 / image_rel).unlink()
    r4 = validate_export(d4)
    assert r4["ok"] is False
    assert any("no matching image" in e for e in r4["errors"])

    d5 = tampered("image_changed")
    (d5 / image_rel).write_bytes((d5 / image_rel).read_bytes() + b"tamper")
    r5 = validate_export(d5)
    assert r5["ok"] is False
    assert any("manifest sha256 mismatch" in e for e in r5["errors"])

    d6 = tampered("reversed_corners")
    bad = "0 5 0.400000 0.400000 0.400000 0.400000 0.200000 0.200000 2 0.600000 0.200000 2 0.600000 0.600000 2 0.200000 0.600000 2\n"
    (d6 / label_rel).write_text(bad, encoding="utf-8")
    r6 = validate_export(d6)
    assert r6["ok"] is False
    assert any("lt->lb->rb->rt" in e for e in r6["errors"])

    d7 = tampered("missing_manifest")
    (d7 / "manifest.json").unlink()
    r7 = validate_export(d7)
    assert r7["ok"] is False
    assert any("manifest.json" in e for e in r7["errors"])
