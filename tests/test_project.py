import sqlite3

import pytest

from atlabel.config import ProjectConfig
from atlabel.errors import AppError
from atlabel.guideline_template import render_guideline
from atlabel.project import (
    create_project,
    get_guideline,
    load_project,
    save_config,
    transaction,
    utc_iso,
)


def test_create_project_defaults_and_guideline(tmp_path):
    p = create_project(tmp_path / "proj", "demo")
    assert (p.root / "project.yaml").is_file()
    assert (p.root / "store" / "app.db").is_file()
    assert (p.root / "guideline.md").is_file()
    cfg = load_project(p.root).config
    assert cfg.contract_version == "armor-ulm-18col@9559111"
    assert cfg.view_default_max_side == 1280 and cfg.view_max_side == 1600
    assert cfg.lease_seconds == 1800 and cfg.rework_limit == 2
    assert cfg.small_object_px == 48
    assert cfg.small_object_min_view_px == 160
    assert cfg.small_object_margin == 0.15
    assert cfg.scan.max_tiles == 48
    assert cfg.scan.standard_tile_long_side == 800
    assert cfg.scan.highres_tile_long_side == 1024
    assert cfg.scan.highres_4k_tile_long_side == 1280
    assert cfg.scan.ultra_tile_long_side == 1280
    assert cfg.scan.fine_tile_long_side == 800
    assert cfg.split.val_ratio == 0.1
    g = get_guideline(p)
    assert g["version"] == cfg.guideline_version
    text = g["text"]
    for token in ["lt → lb → rb → rt", "灰", "前哨站", "view_id", "15%", "160", "48", "confirm_discard", "不执行", "0 = 红"]:
        assert token in text
    assert text == (p.root / "guideline.md").read_text(encoding="utf-8")


def test_invalid_config_and_missing_project(tmp_path):
    with pytest.raises(AppError) as e:
        load_project(tmp_path / "missing")
    assert e.value.code == "PROJECT_NOT_FOUND"

    p = create_project(tmp_path / "proj", "demo")
    with pytest.raises(AppError) as e2:
        create_project(tmp_path / "proj", "demo")
    assert e2.value.code == "PROJECT_EXISTS"

    yaml_path = p.root / "project.yaml"
    yaml_path.write_text(yaml_path.read_text(encoding="utf-8").replace("val_ratio: 0.1", "val_ratio: 1.5"), encoding="utf-8")
    with pytest.raises(AppError) as e3:
        load_project(p.root)
    assert e3.value.code == "CONFIG_INVALID"

    with pytest.raises(Exception):
        ProjectConfig(name="x", view_max_side=1600, view_default_max_side=2000)


def test_save_config_round_trip_and_guideline_parameters(tmp_path):
    p = create_project(tmp_path / "proj", "demo")
    p.config.split.val_ratio = 0.2
    p.config.small_object_px = 60
    save_config(p)
    cfg = load_project(p.root).config
    assert cfg.split.val_ratio == 0.2 and cfg.small_object_px == 60
    assert "60" in render_guideline(cfg)


def test_schema_constraints_immutable_revisions_and_transaction(tmp_path):
    p = create_project(tmp_path / "proj", "demo")
    conn = p.db()
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {
            "meta", "guidelines", "items", "item_sources", "revisions", "claims",
            "views", "previews", "reviews", "submissions", "events", "exports",
        } <= tables
        now = utc_iso()
        conn.execute(
            "INSERT INTO items(item_id, sha256, rel_path, width, height, split, group_key, split_basis, status, created_at, updated_at) "
            "VALUES('i1','h1','images/i1.jpg',100,100,'train','g','file_hash','queued',?,?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO claims(claim_id,item_id,task_type,lease_seconds,lease_expires_at,status,created_at) "
            "VALUES('c1','i1','first',60,9999999999.0,'active',?)",
            (now,),
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO claims(claim_id,item_id,task_type,lease_seconds,lease_expires_at,status,created_at) "
                "VALUES('c2','i1','first',60,9999999999.0,'active',?)",
                (now,),
            )
        conn.execute(
            "INSERT INTO revisions(item_id, revision_no, objects_json, objects_digest, label_text, guideline_version, content_hash, created_at) "
            "VALUES('i1',1,'[]','d','','v','h',?)",
            (now,),
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE revisions SET notes='x' WHERE item_id='i1'")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM revisions WHERE item_id='i1'")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO items(item_id, sha256, rel_path, width, height, split, group_key, split_basis, status, created_at, updated_at) "
                "VALUES('i2','h1','images/i2.jpg',100,100,'train','g','file_hash','queued',?,?)",
                (now, now),
            )
        with pytest.raises(RuntimeError):
            with transaction(conn):
                conn.execute(
                    "INSERT INTO items(item_id, sha256, rel_path, width, height, split, group_key, split_basis, status, created_at, updated_at) "
                    "VALUES('i3','h3','images/i3.jpg',100,100,'train','g','file_hash','queued',?,?)",
                    (now, now),
                )
                raise RuntimeError("rollback")
        assert conn.execute("SELECT COUNT(*) FROM items WHERE item_id='i3'").fetchone()[0] == 0
    finally:
        conn.close()
