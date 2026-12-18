from __future__ import annotations

import math

from pydantic import BaseModel, ConfigDict, Field

from .config import ProjectConfig, ScanSettings


class TileRegion(BaseModel):
    model_config = ConfigDict(extra="forbid")

    index: int
    label: str
    region: list[float] = Field(min_length=4, max_length=4)
    px_region: list[int] = Field(min_length=4, max_length=4)


class ScanPreset(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    tile_long_side: int
    overlap: float
    return_long_side: int


class ScanPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    width: int
    height: int
    preset: ScanPreset
    cols: int
    rows: int
    tile_count: int
    max_tiles: int
    tile_count_exceeds_limit: bool
    tiles: list[TileRegion]
    alerts: list[str]


def select_preset(width: int, height: int, scan: ScanSettings) -> ScanPreset:
    pixels = width * height
    long_side = max(width, height)
    if scan.mode == "fine":
        return ScanPreset(
            name="fine", tile_long_side=scan.fine_tile_long_side,
            overlap=scan.fine_overlap, return_long_side=scan.fine_return_long_side,
        )
    if long_side <= scan.standard_max_long_side and pixels <= scan.standard_max_pixels:
        return ScanPreset(
            name="standard", tile_long_side=scan.standard_tile_long_side,
            overlap=scan.standard_overlap, return_long_side=scan.standard_return_long_side,
        )
    if pixels <= scan.highres_max_pixels:
        if long_side >= scan.highres_4k_long_side:
            return ScanPreset(
                name="highres_4k", tile_long_side=scan.highres_4k_tile_long_side,
                overlap=scan.highres_overlap, return_long_side=scan.highres_4k_return_long_side,
            )
        return ScanPreset(
            name="highres", tile_long_side=scan.highres_tile_long_side,
            overlap=scan.highres_overlap, return_long_side=scan.highres_return_long_side,
        )
    return ScanPreset(
        name="ultra", tile_long_side=scan.ultra_tile_long_side,
        overlap=scan.ultra_overlap, return_long_side=scan.ultra_return_long_side,
    )


def _positions(total: int, tile: int, overlap: float) -> list[int]:
    if tile >= total:
        return [0]
    step = tile * (1.0 - overlap)
    count = int(math.ceil((total - tile) / step - 1e-9)) + 1
    count = max(count, 1)
    if count == 1:
        return [0]
    span = total - tile
    return [int(round(i * span / (count - 1))) for i in range(count)]


def build_scan_plan(width: int, height: int, config: ProjectConfig) -> ScanPlan:
    scan = config.scan
    preset = select_preset(width, height, scan)
    tile_w = min(preset.tile_long_side, width)
    tile_h = min(preset.tile_long_side, height)
    xs = _positions(width, tile_w, preset.overlap)
    ys = _positions(height, tile_h, preset.overlap)
    tiles: list[TileRegion] = []
    index = 0
    for r, y0 in enumerate(ys):
        for c, x0 in enumerate(xs):
            x1, y1 = x0 + tile_w, y0 + tile_h
            tiles.append(
                TileRegion(
                    index=index,
                    label=f"r{r + 1}c{c + 1}",
                    region=[x0 / width, y0 / height, x1 / width, y1 / height],
                    px_region=[x0, y0, x1, y1],
                )
            )
            index += 1
    alerts: list[str] = []
    exceeds = len(tiles) > scan.max_tiles
    if exceeds:
        alerts.append(
            f"TILE_COUNT_EXCEEDS_LIMIT: {len(tiles)} tiles > max_tiles {scan.max_tiles}; "
            "no region is skipped; consider splitting inputs or explicitly choosing a coarser preset"
        )
    if scan.mode == "auto" and width * height > scan.highres_max_pixels:
        alerts.append("HIGH_RES_ULTRA_PRESET: image exceeds 9MP; ultra scan preset in use")
    return ScanPlan(
        width=width, height=height, preset=preset, cols=len(xs), rows=len(ys),
        tile_count=len(tiles), max_tiles=scan.max_tiles, tile_count_exceeds_limit=exceeds,
        tiles=tiles, alerts=alerts,
    )
