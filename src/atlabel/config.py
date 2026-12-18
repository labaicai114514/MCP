from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .contracts import CONTRACT_VERSION, GUIDELINE_VERSION


class ScanSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["auto", "fine"] = "auto"
    max_tiles: int = Field(48, ge=1, le=512)
    # 标准档：长边 <= 1600 且总像素 <= 2MP
    standard_max_long_side: int = Field(1600, ge=256)
    standard_max_pixels: int = Field(2_000_000, ge=1)
    standard_tile_long_side: int = Field(800, ge=64, le=4096)
    standard_overlap: float = Field(0.20, ge=0.0, lt=0.9)
    standard_return_long_side: int = Field(800, ge=256, le=1600)
    # 高分辨率档：2MP < 像素 <= 9MP；长边 >= 3840 时使用 4K 分块边长
    highres_max_pixels: int = Field(9_000_000, ge=1)
    highres_tile_long_side: int = Field(1024, ge=64, le=4096)
    highres_4k_long_side: int = Field(3840, ge=256)
    highres_4k_tile_long_side: int = Field(1280, ge=64, le=4096)
    highres_overlap: float = Field(0.20, ge=0.0, lt=0.9)
    highres_return_long_side: int = Field(1024, ge=256, le=1600)
    highres_4k_return_long_side: int = Field(1280, ge=256, le=1600)
    # 超大图档：像素 > 9MP
    ultra_tile_long_side: int = Field(1280, ge=64, le=4096)
    ultra_overlap: float = Field(0.20, ge=0.0, lt=0.9)
    ultra_return_long_side: int = Field(1280, ge=256, le=1600)
    # 精细档：项目显式配置 mode=fine，或用于 >9MP 的精细模式
    fine_tile_long_side: int = Field(800, ge=512, le=800)
    fine_overlap: float = Field(0.25, ge=0.25, le=0.30)
    fine_return_long_side: int = Field(1600, ge=256, le=1600)


class GroupRange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    group: str = Field(min_length=1, max_length=64)
    start: int = Field(ge=0)
    end: int = Field(ge=0)

    @model_validator(mode="after")
    def _ordered(self) -> "GroupRange":
        if self.end < self.start:
            raise ValueError("group range end must be >= start")
        return self


class SplitSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    val_ratio: float = Field(0.1, gt=0.0, lt=1.0)
    seed: str = Field("atlabel-split-v1", min_length=1, max_length=128)
    id_regex: str = Field(r"(\d+)", min_length=1, max_length=200)
    # 来自压缩包 readme 的编号分段，经确认后显式配置；空表示回退文件哈希并记录泄漏风险
    group_ranges: list[GroupRange] = Field(default_factory=list)


class ImageLimits(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_image_pixels: int = Field(100_000_000, ge=1)
    max_image_side: int = Field(32768, ge=1, le=65535)
    max_source_bytes: int = Field(64_000_000, ge=1)


class ProjectConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120)
    contract_version: str = CONTRACT_VERSION
    guideline_version: str = GUIDELINE_VERSION
    view_default_max_side: int = Field(1280, ge=256, le=1600)
    view_max_side: int = Field(1600, ge=256, le=1600)
    view_min_side: int = Field(256, ge=64, le=1600)
    lease_seconds: int = Field(1800, ge=1, le=86400)
    rework_limit: int = Field(2, ge=0, le=20)
    small_object_px: float = Field(48.0, gt=0.0, le=2048.0)
    small_object_min_view_px: float = Field(160.0, gt=0.0, le=1600.0)
    small_object_margin: float = Field(0.15, ge=0.0, lt=1.0)
    # 角点方向与边长配对校验阈值（2026-12-18 初始标定值，写入规范版本）
    corner_order_min_vector_px: float = Field(4.0, gt=0.0, le=256.0)
    corner_order_axis_min_cos: float = Field(0.7, gt=0.0, le=1.0)
    edge_pairing_suspect_ratio: float = Field(0.75, gt=0.0, le=1.0)
    scan: ScanSettings = Field(default_factory=ScanSettings)
    split: SplitSettings = Field(default_factory=SplitSettings)
    limits: ImageLimits = Field(default_factory=ImageLimits)

    @model_validator(mode="after")
    def _consistent(self) -> "ProjectConfig":
        if self.contract_version != CONTRACT_VERSION:
            raise ValueError(f"contract_version must stay pinned to {CONTRACT_VERSION}")
        if self.guideline_version != GUIDELINE_VERSION:
            raise ValueError(f"guideline_version must stay pinned to {GUIDELINE_VERSION}")
        if not (self.view_min_side <= self.view_default_max_side <= self.view_max_side):
            raise ValueError("require view_min_side <= view_default_max_side <= view_max_side")
        if self.small_object_min_view_px > self.view_max_side:
            raise ValueError("small_object_min_view_px cannot exceed view_max_side")
        for side in (
            self.scan.standard_return_long_side,
            self.scan.highres_return_long_side,
            self.scan.highres_4k_return_long_side,
            self.scan.ultra_return_long_side,
            self.scan.fine_return_long_side,
        ):
            if side > self.view_max_side:
                raise ValueError("scan return_long_side cannot exceed view_max_side")
        return self
