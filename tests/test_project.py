import sqlite3

import pytest
import yaml

from atlabel.config import ProjectConfig
from atlabel.contracts import GUIDELINE_VERSION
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


def test_save_config_refreshes_guideline_and_store(tmp_path):
    p = create_project(tmp_path / "proj", "demo")
    p.config.rework_limit = 3
    p.config.small_object_px = 40
    p.config.small_object_min_view_px = 120
    p.config.small_object_margin = 0.25
    p.config.view_default_max_side = 1024
    p.config.view_max_side = 1280
    p.config.scan.standard_return_long_side = 1024
    p.config.scan.highres_return_long_side = 1280
    p.config.scan.ultra_return_long_side = 1280
    p.config.scan.fine_return_long_side = 1280
    save_config(p)

    cfg = load_project(p.root).config
    assert cfg.rework_limit == 3 and cfg.small_object_px == 40
    assert cfg.small_object_min_view_px == 120 and cfg.small_object_margin == 0.25
    assert cfg.view_default_max_side == 1024 and cfg.view_max_side == 1280

    expected = render_guideline(cfg)
    text = get_guideline(p)["text"]
    assert text == expected
    assert (p.root / "guideline.md").read_text(encoding="utf-8") == expected
    for token in [">= 25%", ">= 120", "最多 3 轮自动返工", "默认 1024px，最大 1280px", "view_default_max_side=1024", "约 10 倍", "返回图长边 >= 120px"]:
        assert token in text
    for stale in ["最多 2 轮", "max_side=1600", "默认 1280px，最大 1600px", "max_side 用 1600", "约 14 倍", ">= 15%"]:
        assert stale not in text

    conn = p.db()
    try:
        first = [tuple(row) for row in conn.execute("SELECT version, text, created_at FROM guidelines").fetchall()]
    finally:
        conn.close()
    assert len(first) == 1

    save_config(p)
    conn = p.db()
    try:
        second = [tuple(row) for row in conn.execute("SELECT version, text, created_at FROM guidelines").fetchall()]
    finally:
        conn.close()
    assert second == first
    assert get_guideline(p)["text"] == expected

    default_text = render_guideline(ProjectConfig(name="demo"))
    for token in ["最多 2 轮自动返工", "默认 1280px，最大 1600px", "约 14 倍", ">= 15%", ">= 160", "返回图长边 >= 160px", "返回上限 800px"]:
        assert token in default_text


def test_guideline_version_is_pinned(tmp_path):
    with pytest.raises(Exception):
        ProjectConfig(name="x", guideline_version="2099-01-01.1")
    p = create_project(tmp_path / "proj", "demo")
    assert p.config.guideline_version == GUIDELINE_VERSION
    yaml_path = p.root / "project.yaml"
    data = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    assert data["guideline_version"] == GUIDELINE_VERSION
    data["guideline_version"] = "2099-01-01.1"
    yaml_path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8", newline="\n")
    with pytest.raises(AppError) as e:
        load_project(p.root)
    assert e.value.code == "CONFIG_INVALID"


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
