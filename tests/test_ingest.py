import hashlib
from pathlib import Path

import pytest
from PIL import Image

from atlabel.config import GroupRange, ProjectConfig, SplitSettings
from atlabel.errors import AppError
from atlabel.ingest import collect_readme_hints, image_flags, ingest, suggest_group_ranges
from atlabel.project import create_project

from helpers import make_zip, rows, save_jpeg, save_rgba_png, save_two_tone


def expected_split(cfg, group_key: str) -> str:
    digest = hashlib.sha256(f"{cfg.split.seed}:{group_key}".encode()).hexdigest()
    bucket = int(digest[:8], 16) / float(0xFFFFFFFF)
    return "val" if bucket < cfg.split.val_ratio else "train"


def test_ingest_directory_dedupes_keeps_upright_jpeg_and_ignores_old_labels(tmp_path, project):
    src = tmp_path / "src"
    a = save_jpeg(src / "a_2215.jpg", 800, 600, (10, 20, 30))
    save_jpeg(src / "sub" / "b_2300.jpg", 800, 600, (200, 30, 40))
    (src / "a_copy.jpg").write_bytes(a.read_bytes())
    (src / "a_2215.txt").write_text("0 5 0.5 0.5 0.2 0.2 0.4 0.4 2 0.4 0.6 2 0.6 0.6 2 0.6 0.4 2\n", encoding="utf-8")
    (src / "readme.txt").write_text("2215-2314 场地 RS\n2315-2508 场地 BS\n10001-1800 歧义段\n", encoding="utf-8")

    report = ingest(project, [src])
    assert report["new_items"] == 2
    assert report["duplicate_sources"] == 1
    assert report["new_aliases"] == 3
    assert report["rejected"] == []
    assert report["split_basis"] == "file_hash"
    assert report["leakage_risk"] is True
    assert "文件级切分" in report["leakage_note"]
    assert sum(report["by_split"].values()) == 2
    hints = report["suggested_ranges"]
    assert [(h["start"], h["end"], h["ambiguous"]) for h in hints] == [(2215, 2314, False), (2315, 2508, False), (10001, 1800, True)]

    items = rows(project, "SELECT * FROM items ORDER BY item_id")
    assert len(items) == 2
    assert all(i["status"] == "queued" and i["current_revision"] == 0 for i in items)
    assert all((project.image_path(i["rel_path"])).is_file() for i in items)
    assert rows(project, "SELECT COUNT(*) AS n FROM revisions")[0]["n"] == 0
    sources = rows(project, "SELECT * FROM item_sources")
    assert len(sources) == 3
    stored_names = {s["original_name"] for s in sources}
    assert stored_names == {"a_2215.jpg", "b_2300.jpg", "a_copy.jpg"}
    by_name = {s["original_name"]: s for s in sources}
    assert by_name["a_2215.jpg"]["item_id"] == by_name["a_copy.jpg"]["item_id"]
    a_item = next(i for i in items if i["item_id"] == by_name["a_2215.jpg"]["item_id"])
    assert project.image_path(a_item["rel_path"]).read_bytes() == a.read_bytes()
    assert a_item["split_basis"] == "file_hash"
    assert a_item["group_key"] == f"item:{a_item['item_id']}"
    assert a_item["split"] == expected_split(project.config, a_item["group_key"])
    assert a_item["flags_json"] == "[]"
    assert a_item["width"] == 800 and a_item["height"] == 600

    again = ingest(project, [src])
    assert again["new_items"] == 0
    assert again["duplicate_sources"] == 3
    assert again["new_aliases"] == 0
    assert rows(project, "SELECT COUNT(*) AS n FROM items")[0]["n"] == 2
    assert rows(project, "SELECT COUNT(*) AS n FROM item_sources")[0]["n"] == 3


def test_ingest_zip_exif_alpha_grayscale_nested_and_corrupt(tmp_path, project):
    rot_bytes = save_two_tone(tmp_path / "build" / "rot.jpg", 800, 600, exif_orientation=6).read_bytes()
    alpha_bytes = save_rgba_png(tmp_path / "build" / "alpha.png", 64, 64).read_bytes()
    gray_path = save_jpeg(tmp_path / "build" / "gray.jpg", 800, 600, mode="L")
    gray_bytes = gray_path.read_bytes()
    deep_path = save_jpeg(tmp_path / "build" / "deep.jpg", 640, 480, (5, 6, 7))
    zpath = make_zip(
        tmp_path / "pkg.zip",
        {
            "images/images/rot.jpg": rot_bytes,
            "images/images/alpha.png": alpha_bytes,
            "images/images/gray.jpg": gray_bytes,
            "images/images/broken.jpg": b"this is not an image",
            "images/images/deep_5000.jpg": deep_path.read_bytes(),
            "__MACOSX/._junk.jpg": b"junk",
            "labels/labels/rot.txt": b"0 1 0.5 0.5 0.1 0.1 0.4 0.4 2 0.4 0.6 2 0.6 0.6 2 0.6 0.4 2\n",
        },
    )

    report = ingest(project, [zpath])
    assert report["new_items"] == 4
    assert len(report["rejected"]) == 1
    rej = report["rejected"][0]
    assert rej["reason"] == "CORRUPT_IMAGE" and rej["member_path"] == "images/images/broken.jpg"
    assert report["flags"]["LOW_RES"] == 1
    assert report["flags"]["HIGH_RES"] == 0
    assert report["flags"]["EXTREME_ASPECT"] == 0

    items = {i["item_id"]: i for i in rows(project, "SELECT * FROM items")}
    sources = rows(project, "SELECT * FROM item_sources")
    by_name = {s["original_name"]: s for s in sources}
    assert set(by_name) == {"rot.jpg", "alpha.png", "gray.jpg", "deep_5000.jpg"}
    assert by_name["rot.jpg"]["member_path"] == "images/images/rot.jpg"

    rot = items[by_name["rot.jpg"]["item_id"]]
    assert (rot["width"], rot["height"]) == (600, 800)
    assert rot["flags_json"] == "[]"
    with Image.open(project.image_path(rot["rel_path"])) as stored:
        assert stored.size == (600, 800)
        assert stored.mode == "RGB"
        assert stored.getexif().get(274, 1) in (None, 1)
        # 原图方向 6 = 顺时针旋转 90°：原左半(红)转到顶部，原右半(蓝)转到底部
        r, g, b = stored.getpixel((300, 50))
        assert r > b + 60
        r, g, b = stored.getpixel((300, 750))
        assert b > r + 60

    alpha = items[by_name["alpha.png"]["item_id"]]
    assert (alpha["width"], alpha["height"]) == (64, 64)
    assert "LOW_RES" in alpha["flags_json"]
    with Image.open(project.image_path(alpha["rel_path"])) as stored:
        assert stored.mode == "RGB"
        r, g, b = stored.getpixel((10, 10))
        assert r > 150 and g < 80 and b < 80
        r2, g2, b2 = stored.getpixel((50, 10))
        assert min(r2, g2, b2) > 220

    gray = items[by_name["gray.jpg"]["item_id"]]
    gray_stored = project.image_path(gray["rel_path"]).read_bytes()
    assert gray_stored != gray_bytes
    with Image.open(project.image_path(gray["rel_path"])) as stored:
        assert stored.mode == "RGB"
        assert stored.size == (800, 600)

    deep = items[by_name["deep_5000.jpg"]["item_id"]]
    assert deep["split"] in ("train", "val")
    assert (deep["width"], deep["height"]) == (640, 480)

    hint_zip = make_zip(tmp_path / "h.zip", {"readme.txt": "2215-2314 场地 RS\n2315-2508 场地 BS\n".encode("utf-8")})
    hints = collect_readme_hints([hint_zip])
    assert [(h["group"], h["start"], h["end"]) for h in hints] == [("场地 RS", 2215, 2314), ("场地 BS", 2315, 2508)]


def test_image_flags_thresholds():
    assert image_flags(640, 480) == []
    assert "LOW_RES" in image_flags(479, 300)
    assert "LOW_RES" in image_flags(1000, 239)
    assert image_flags(4000, 3000) == ["HIGH_RES"]
    assert image_flags(2000, 300) == ["EXTREME_ASPECT"]
    assert image_flags(5000, 1000) == ["EXTREME_ASPECT"]
    assert set(image_flags(12000, 2000)) == {"HIGH_RES", "EXTREME_ASPECT"}


def test_suggest_group_ranges_parses_multiple_ranges_and_flags_ambiguity():
    text = "2215-2314 场地 RS\n2315-2508 场地 BS\n5000-6796 学校手动标注 / 6797-7397 学校前哨站\n10001-1800\n"
    hints = suggest_group_ranges(text, source="readme.txt")
    assert [(h["start"], h["end"], h["ambiguous"]) for h in hints] == [
        (2215, 2314, False),
        (2315, 2508, False),
        (5000, 6796, False),
        (6797, 7397, False),
        (10001, 1800, True),
    ]
    assert hints[0]["group"] == "场地 RS"
    assert hints[2]["line"] == 3 and hints[2]["source"] == "readme.txt"


def test_group_ranges_split_groups_and_reports_fallback(tmp_path):
    cfg = ProjectConfig(
        name="grouped",
        split=SplitSettings(
            val_ratio=0.5,
            group_ranges=[GroupRange(group="RS", start=2215, end=2314), GroupRange(group="BS", start=2315, end=2508)],
        ),
    )
    p = create_project(tmp_path / "grouped", "grouped", config=cfg)
    src = tmp_path / "gsrc"
    save_jpeg(src / "img_2215.jpg", 800, 600, (1, 2, 3))
    save_jpeg(src / "img_2300.jpg", 800, 600, (4, 5, 6))
    save_jpeg(src / "img_2315.jpg", 800, 600, (7, 8, 9))
    save_jpeg(src / "misc.jpg", 800, 600, (10, 11, 12))
    report = ingest(p, [src])
    assert report["new_items"] == 4
    assert report["split_basis"] == "group_ranges"
    assert report["unmatched_files"] == 1
    assert report["fallback_items"] == 1
    assert report["leakage_risk"] is True

    items = rows(p, "SELECT * FROM items")
    by_orig = {s["original_name"]: s["item_id"] for s in rows(p, "SELECT * FROM item_sources")}
    it = {i["item_id"]: i for i in items}
    rs1, rs2 = it[by_orig["img_2215.jpg"]], it[by_orig["img_2300.jpg"]]
    bs = it[by_orig["img_2315.jpg"]]
    misc = it[by_orig["misc.jpg"]]
    assert rs1["group_key"] == "range:RS" and rs2["group_key"] == "range:RS"
    assert bs["group_key"] == "range:BS"
    assert rs1["split_basis"] == "group_ranges" and bs["split_basis"] == "group_ranges"
    assert rs1["split"] == rs2["split"] == expected_split(p.config, "range:RS")
    assert bs["split"] == expected_split(p.config, "range:BS")
    assert misc["split_basis"] == "file_hash"
    assert misc["group_key"] == f"item:{misc['item_id']}"
    assert misc["split"] == expected_split(p.config, f"item:{misc['item_id']}")

    cfg2 = ProjectConfig(name="allmatched", split=SplitSettings(val_ratio=0.5, group_ranges=[GroupRange(group="ALL", start=1, end=9999)]))
    p2 = create_project(tmp_path / "allmatched", "allmatched", config=cfg2)
    src2 = tmp_path / "gsrc2"
    for n in range(1, 6):
        save_jpeg(src2 / f"frame_{n}.jpg", 64, 48, (n * 30, 10, 10))
    rep2 = ingest(p2, [src2])
    assert rep2["unmatched_files"] == 0 and rep2["fallback_items"] == 0
    assert rep2["leakage_risk"] is False
    assert "仍需抽查" in rep2["leakage_note"]


def test_ingest_rejects_oversized_image_and_bad_inputs(tmp_path, project):
    src = tmp_path / "src"
    save_jpeg(src / "big.jpg", 100, 100, (10, 10, 10))
    save_jpeg(src / "ok.jpg", 64, 48, (20, 20, 20))
    project.config.limits.max_image_pixels = 5000
    report = ingest(project, [src])
    assert report["new_items"] == 1
    assert len(report["rejected"]) == 1
    assert report["rejected"][0]["reason"] == "IMAGE_TOO_LARGE"
    assert report["rejected"][0]["original_name"] == "big.jpg"

    with pytest.raises(AppError) as e:
        ingest(project, [tmp_path / "does-not-exist"])
    assert e.value.code == "INPUT_INVALID"
    bad = tmp_path / "note.txt"
    bad.write_text("x", encoding="utf-8")
    with pytest.raises(AppError) as e2:
        ingest(project, [bad])
    assert e2.value.code == "INPUT_INVALID"
    with pytest.raises(AppError) as e3:
        ingest(project, [])
    assert e3.value.code == "INPUT_INVALID"
