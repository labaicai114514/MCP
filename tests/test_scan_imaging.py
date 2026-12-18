import io

import pytest
from PIL import Image, ImageDraw

from atlabel.config import ProjectConfig, ScanSettings
from atlabel.contracts import resolve_objects
from atlabel.imaging import (
    open_canonical,
    output_size,
    region_norm_to_px,
    render_preview,
    render_region,
)
from atlabel.scan import build_scan_plan


def make_obj(x0, y0, x1, y1, color=0, vehicle=4):
    raw = {
        "color_id": color,
        "vehicle_id": vehicle,
        "corners": [
            {"x": x0, "y": y0, "v": 2},
            {"x": x0, "y": y1, "v": 2},
            {"x": x1, "y": y1, "v": 2},
            {"x": x1, "y": y0, "v": 2},
        ],
    }
    return resolve_objects([raw], {})[0]


def quad_image(w, h):
    img = Image.new("RGB", (w, h), (0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, w // 2 - 1, h // 2 - 1], fill=(230, 30, 30))
    d.rectangle([w // 2, 0, w - 1, h // 2 - 1], fill=(30, 220, 30))
    d.rectangle([0, h // 2, w // 2 - 1, h - 1], fill=(30, 30, 230))
    d.rectangle([w // 2, h // 2, w - 1, h - 1], fill=(230, 220, 30))
    return img


@pytest.mark.parametrize(
    "w,h,preset,cols,rows",
    [
        (640, 480, "standard", 1, 1),
        (1280, 1024, "standard", 2, 2),
        (1440, 1080, "standard", 2, 2),
        (1920, 1080, "highres", 3, 2),
        (2560, 1440, "highres", 3, 2),
        (3840, 2160, "highres_4k", 4, 2),
        (4096, 2160, "highres_4k", 4, 2),
        (1080, 1920, "highres", 2, 3),
        (6000, 4000, "ultra", 6, 4),
    ],
)
def test_scan_presets_and_grid_dimensions(w, h, preset, cols, rows):
    cfg = ProjectConfig(name="scan")
    plan = build_scan_plan(w, h, cfg)
    assert plan.preset.name == preset
    assert (plan.cols, plan.rows, plan.tile_count) == (cols, rows, cols * rows)
    assert plan.tile_count_exceeds_limit is False
    assert plan.max_tiles == 48
    long_expected = {"standard": 800, "highres": 1024, "highres_4k": 1280, "ultra": 1280}[preset]
    assert plan.preset.tile_long_side == long_expected
    return_expected = {"standard": 800, "highres": 1024, "highres_4k": 1280, "ultra": 1280}[preset]
    assert plan.preset.return_long_side == return_expected


@pytest.mark.parametrize(
    "w,h,cols,rows",
    [(1280, 1024, 2, 2), (1920, 1080, 3, 2), (3840, 2160, 4, 2), (1080, 1920, 2, 3), (640, 480, 1, 1), (3000, 400, 4, 1)],
)
def test_scan_tiles_cover_image_with_overlap(w, h, cols, rows):
    plan = build_scan_plan(w, h, ProjectConfig(name="cover"))
    assert (plan.cols, plan.rows, plan.tile_count) == (cols, rows, cols * rows)
    xs = sorted({t.px_region[0] for t in plan.tiles})
    ys = sorted({t.px_region[1] for t in plan.tiles})
    tw = plan.tiles[0].px_region[2] - plan.tiles[0].px_region[0]
    th = plan.tiles[0].px_region[3] - plan.tiles[0].px_region[1]
    assert xs[0] == 0 and xs[-1] + tw == w
    assert ys[0] == 0 and ys[-1] + th == h
    for a, b in zip(xs, xs[1:]):
        assert b <= a + tw
    for a, b in zip(ys, ys[1:]):
        assert b <= a + th
    for i, t in enumerate(plan.tiles):
        assert t.index == i
        x0, y0, x1, y1 = t.px_region
        assert 0 <= x0 < x1 <= w and 0 <= y0 < y1 <= h
        assert t.region == [x0 / w, y0 / h, x1 / w, y1 / h]
        assert t.label == f"r{i // plan.cols + 1}c{i % plan.cols + 1}"


def test_scan_alerts_and_fine_mode():
    cfg = ProjectConfig(name="x")
    big = build_scan_plan(12000, 8000, cfg)
    assert big.tile_count == 96
    assert big.tile_count_exceeds_limit is True
    assert len(big.tiles) == 96  # 超上限只告警，不静默跳过区域
    assert any(a.startswith("TILE_COUNT_EXCEEDS_LIMIT") for a in big.alerts)
    assert build_scan_plan(1280, 1024, cfg).alerts == []
    assert any(a.startswith("HIGH_RES_ULTRA_PRESET") for a in build_scan_plan(6000, 4000, cfg).alerts)

    fine_cfg = ProjectConfig(name="f", scan=ScanSettings(mode="fine"))
    fine = build_scan_plan(1920, 1080, fine_cfg)
    assert fine.preset.name == "fine"
    assert (fine.cols, fine.rows) == (3, 2)
    assert fine.preset.tile_long_side == 800
    assert fine.preset.overlap == 0.25
    assert fine.preset.return_long_side == 1600


def test_region_pixel_conversion_and_output_size():
    assert region_norm_to_px([0.0, 0.0, 1.0, 1.0], 1280, 1024) == [0, 0, 1280, 1024]
    assert region_norm_to_px([-0.1, 0.0, 1.2, 1.0], 1280, 1024) == [0, 0, 1280, 1024]
    assert region_norm_to_px([0.5, 0.5, 0.5, 0.5], 1280, 1024) == [640, 512, 641, 513]
    assert output_size(400, 200, 1280) == (1280, 640)
    assert output_size(300, 200, 1280) == (1280, 853)
    assert output_size(200, 400, 1280) == (640, 1280)
    assert output_size(1280, 1024, 1280) == (1280, 1024)


def test_render_region_crops_exactly_without_letterbox_or_stretch(tmp_path):
    img = quad_image(400, 300)
    rendered = render_region(img, [100, 50, 300, 250], 800)
    assert (rendered.width, rendered.height) == (800, 800)
    out = Image.open(io.BytesIO(rendered.data)).convert("RGB")
    r, g, b = out.getpixel((16, 16))
    assert r > 170 and g < 100 and b < 100
    r, g, b = out.getpixel((784, 16))
    assert g > 160 and r < 110 and b < 110
    r, g, b = out.getpixel((16, 784))
    assert b > 170 and r < 100 and g < 100
    r, g, b = out.getpixel((784, 784))
    assert r > 170 and g > 160 and b < 110

    full = render_region(img, [0, 0, 400, 300], 400)
    assert (full.width, full.height) == (400, 300)
    pixel = Image.open(io.BytesIO(full.data)).convert("RGB").getpixel((5, 5))
    assert pixel[0] > 170  # 无白边/黑边填充

    gridded = render_region(img, [100, 50, 300, 250], 800, grid=True)
    assert (gridded.width, gridded.height) == (800, 800)
    assert gridded.data != rendered.data


@pytest.mark.parametrize("w,h", [(640, 480), (1280, 1024), (1440, 1080), (1920, 1080), (3840, 2160), (1080, 1920), (3000, 400)])
def test_view_coordinate_round_trip_error_below_0_01_px(w, h, tmp_path):
    cfg = ProjectConfig(name="rt")
    plan = build_scan_plan(w, h, cfg)
    img_path = tmp_path / "img.jpg"
    Image.new("RGB", (w, h), (40, 60, 80)).save(img_path, quality=90)
    canon = open_canonical(img_path)
    picked = {0, len(plan.tiles) // 2, len(plan.tiles) - 1}
    local = [(0.123457, 0.234568), (0.123457, 0.765432), (0.876543, 0.765432), (0.876543, 0.234568)]
    for tile in plan.tiles:
        if tile.index not in picked:
            continue
        x0, y0, x1, y1 = tile.px_region
        rendered = render_region(canon, tile.px_region, plan.preset.return_long_side)
        out_w, out_h = output_size(x1 - x0, y1 - y0, plan.preset.return_long_side)
        assert (rendered.width, rendered.height) == (out_w, out_h)
        assert max(out_w, out_h) == plan.preset.return_long_side
        view = f"v{tile.index}"
        raw = {"color_id": 1, "vehicle_id": 2, "view_id": view, "corners": [{"x": lx, "y": ly, "v": 2} for lx, ly in local]}
        (obj,) = resolve_objects([raw], {view: tuple(tile.region)})
        for corner, (lx, ly) in zip(obj.corners, local):
            assert abs(corner.x * w - (x0 + lx * (x1 - x0))) < 0.01
            assert abs(corner.y * h - (y0 + ly * (y1 - y0))) < 0.01


def test_render_preview_draws_non_occluding_overlay_and_scales():
    img = Image.new("RGB", (800, 600), (20, 40, 60))
    obj = make_obj(0.25, 0.3, 0.5, 0.6)
    rendered = render_preview(img, [obj], 800, 800, 600)
    assert (rendered.width, rendered.height) == (800, 600)
    out = Image.open(io.BytesIO(rendered.data)).convert("RGB")
    center = out.getpixel((300, 270))
    assert abs(center[0] - 20) < 25 and abs(center[1] - 40) < 25 and abs(center[2] - 60) < 25
    area = [out.getpixel((x, y)) for x in range(194, 207) for y in range(174, 187)]
    assert any(p[0] > 180 and p[1] < 140 for p in area)

    empty = render_preview(img, [], 800, 800, 600)
    assert (empty.width, empty.height) == (800, 600)
    assert empty.data != rendered.data

    scaled = render_preview(img, [obj], 400, 800, 600)
    assert (scaled.width, scaled.height) == (400, 300)
