from __future__ import annotations

import hashlib
import json
import math
from typing import Any, Mapping, Sequence

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

CONTRACT_VERSION = "armor-ulm-18col@9559111"
GUIDELINE_VERSION = "2026-12-17.1"

COLOR_NAMES = {0: "red", 1: "blue", 2: "gray"}
COLOR_NAMES_ZH = {0: "红", 1: "蓝", 2: "灰"}
VEHICLE_NAMES = {0: "sentry", 1: "no1", 2: "no2", 3: "no3", 4: "no4", 5: "outpost", 6: "base"}
VEHICLE_NAMES_ZH = {0: "哨兵", 1: "一号", 2: "二号", 3: "三号", 4: "四号", 5: "前哨站", 6: "基地"}
CORNER_NAMES = ("lt", "lb", "rb", "rt")
REVIEW_REASONS = (
    "MISSED_OBJECT", "EXTRA_OBJECT", "BOX_CORNER_ERROR", "COLOR_ERROR",
    "VEHICLE_ERROR", "IMAGE_UNUSABLE", "OTHER",
)
DISCARD_REASONS = ("NO_ARMOR", "DUPLICATE", "TOO_DEGRADED", "NOT_TARGET", "OTHER")


class ContractError(Exception):
    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


class Corner(BaseModel):
    model_config = ConfigDict(extra="forbid")
    x: float = Field(ge=0.0, le=1.0)
    y: float = Field(ge=0.0, le=1.0)
    v: int = Field(ge=0, le=2)

    @field_validator("x", "y")
    @classmethod
    def _finite(cls, v: float) -> float:
        if not math.isfinite(v):
            raise ValueError("coordinate must be finite")
        return v


class ArmorInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    color_id: int = Field(ge=0, le=2)
    vehicle_id: int = Field(ge=0, le=6)
    corners: list[Corner] = Field(min_length=4, max_length=4)
    view_id: str | None = None


class ResolvedObject(BaseModel):
    model_config = ConfigDict(extra="forbid")
    color_id: int = Field(ge=0, le=2)
    vehicle_id: int = Field(ge=0, le=6)
    corners: list[Corner] = Field(min_length=4, max_length=4)
    bbox: tuple[float, float, float, float]

    @property
    def w(self) -> float:
        return self.bbox[2] - self.bbox[0]

    @property
    def h(self) -> float:
        return self.bbox[3] - self.bbox[1]

    @property
    def cx(self) -> float:
        return (self.bbox[0] + self.bbox[2]) / 2.0

    @property
    def cy(self) -> float:
        return (self.bbox[1] + self.bbox[3]) / 2.0

    @property
    def label_zh(self) -> str:
        return f"{COLOR_NAMES_ZH[self.color_id]}·{VEHICLE_NAMES_ZH[self.vehicle_id]}"

    @property
    def label_ascii(self) -> str:
        return f"{COLOR_NAMES[self.color_id]}-{VEHICLE_NAMES[self.vehicle_id]}"


def _bbox(corners: Sequence[Corner]) -> tuple[float, float, float, float]:
    xs = [c.x for c in corners]
    ys = [c.y for c in corners]
    return (min(xs), min(ys), max(xs), max(ys))


def resolve_objects(
    raw_objects: Sequence[ArmorInput | Mapping[str, Any] | ResolvedObject],
    views: Mapping[str, tuple[float, float, float, float]],
) -> list[ResolvedObject]:
    """把请求对象解析成全图坐标对象；带 view_id 的角点按 view 区域线性映射。"""
    resolved: list[ResolvedObject] = []
    for idx, raw in enumerate(raw_objects):
        if isinstance(raw, ResolvedObject):
            resolved.append(raw)
            continue
        try:
            item = raw if isinstance(raw, ArmorInput) else ArmorInput.model_validate(raw)
        except ValidationError as exc:
            raise ContractError("OBJECT_INVALID", f"object[{idx}] schema invalid", {"object_index": idx, "errors": exc.errors(include_url=False)}) from exc
        mapped: list[Corner] = []
        region = None
        if item.view_id is not None:
            region = views.get(item.view_id)
            if region is None:
                raise ContractError("OBJECT_INVALID", f"object[{idx}] references unknown or inactive view_id {item.view_id!r}", {"object_index": idx, "view_id": item.view_id})
        for corner in item.corners:
            if region is None:
                gx, gy = corner.x, corner.y
            else:
                x0, y0, x1, y1 = region
                gx = x0 + corner.x * (x1 - x0)
                gy = y0 + corner.y * (y1 - y0)
            if not (math.isfinite(gx) and math.isfinite(gy)) or gx < -1e-6 or gx > 1 + 1e-6 or gy < -1e-6 or gy > 1 + 1e-6:
                raise ContractError("OBJECT_INVALID", f"object[{idx}] maps outside the image", {"object_index": idx})
            mapped.append(Corner(x=min(1.0, max(0.0, round(gx, 6))), y=min(1.0, max(0.0, round(gy, 6))), v=corner.v))
        resolved.append(ResolvedObject(color_id=item.color_id, vehicle_id=item.vehicle_id, corners=mapped, bbox=_bbox(mapped)))
    return resolved


def _dist(a: Corner, b: Corner) -> float:
    return math.hypot(b.x - a.x, b.y - a.y)


def _cross(a: Corner, b: Corner, c: Corner) -> float:
    return (b.x - a.x) * (c.y - b.y) - (b.y - a.y) * (c.x - b.x)


def _bbox_iou(a: ResolvedObject, b: ResolvedObject) -> float:
    ix0, iy0 = max(a.bbox[0], b.bbox[0]), max(a.bbox[1], b.bbox[1])
    ix1, iy1 = min(a.bbox[2], b.bbox[2]), min(a.bbox[3], b.bbox[3])
    inter = max(0.0, ix1 - ix0) * max(0.0, iy1 - iy0)
    union = a.w * a.h + b.w * b.h - inter
    return inter / union if union > 0 else 0.0


def validate_geometry(objects: Sequence[ResolvedObject], width: int, height: int) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """硬错误 + 不阻止提交的告警；坐标绕向按图像坐标系（y 向下）的 lt→lb→rb→rt 为负号。"""
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    for i, obj in enumerate(objects):
        cs = obj.corners
        if any(_dist(cs[a], cs[b]) < 1e-5 for a in range(4) for b in range(a + 1, 4)):
            errors.append({"code": "GEOMETRY_INVALID", "message": "corners must be distinct", "object_index": i})
        crosses = [_cross(cs[k], cs[(k + 1) % 4], cs[(k + 2) % 4]) for k in range(4)]
        if all(c < -1e-9 for c in crosses):
            pass
        elif all(c > 1e-9 for c in crosses):
            errors.append({"code": "GEOMETRY_INVALID", "message": "corner order must be lt -> lb -> rb -> rt (reversed winding)", "object_index": i})
        else:
            errors.append({"code": "GEOMETRY_INVALID", "message": "corners must form a strict convex quadrilateral in lt->lb->rb->rt order", "object_index": i})
        area = abs(sum(cs[k].x * cs[(k + 1) % 4].y - cs[(k + 1) % 4].x * cs[k].y for k in range(4))) / 2.0
        if area <= 1e-8:
            errors.append({"code": "GEOMETRY_INVALID", "message": "polygon area is too small", "object_index": i})
        if sum(1 for c in cs if c.v > 0) < 3:
            warnings.append({"code": "FEW_VISIBLE_CORNERS", "message": "fewer than 3 corners have v > 0", "object_index": i})
        long_px = max(obj.w * width, obj.h * height)
        if long_px < 8.0:
            warnings.append({"code": "OBJECT_TOO_SMALL", "message": f"object long edge is only {long_px:.2f} source px", "object_index": i})
        top_bottom = _dist(cs[0], cs[3]) + _dist(cs[1], cs[2])
        left_right = _dist(cs[0], cs[1]) + _dist(cs[2], cs[3])
        if top_bottom <= left_right * 1.05:
            warnings.append({"code": "EDGE_PAIRING_SUSPECT", "message": "lt-rt/lb-rb should usually be the two long edges", "object_index": i})
        if any(c.x <= 1e-9 or c.x >= 1 - 1e-9 or c.y <= 1e-9 or c.y >= 1 - 1e-9 for c in cs):
            warnings.append({"code": "BOUNDARY_CLAMPED", "message": "one or more corners lie on the image boundary", "object_index": i})
        for j in range(i):
            other = objects[j]
            if (other.color_id, other.vehicle_id) == (obj.color_id, obj.vehicle_id) and _bbox_iou(other, obj) > 0.95:
                errors.append({"code": "DUPLICATE_OBJECT", "message": f"object[{i}] duplicates object[{j}]", "object_index": i})
    return errors, warnings


def format_label_line(obj: ResolvedObject) -> str:
    """18 列：颜色 车辆 cx cy w h + 4*(x y v)，浮点 6 位小数。"""
    x0, y0, x1, y1 = obj.bbox
    parts = [str(obj.color_id), str(obj.vehicle_id), f"{(x0 + x1) / 2:.6f}", f"{(y0 + y1) / 2:.6f}", f"{x1 - x0:.6f}", f"{y1 - y0:.6f}"]
    for c in obj.corners:
        parts.extend([f"{c.x:.6f}", f"{c.y:.6f}", str(c.v)])
    line = " ".join(parts)
    assert len(line.split()) == 18
    return line


def format_label_file(objects: Sequence[ResolvedObject]) -> str:
    return "".join(format_label_line(o) + "\n" for o in objects)


def parse_label_line(line: str) -> ResolvedObject:
    t = line.split()
    if len(t) != 18:
        raise ContractError("LINE_INVALID", f"expected 18 columns, got {len(t)}")
    try:
        color, vehicle = int(t[0]), int(t[1])
        corners = [{"x": float(t[6 + i * 3]), "y": float(t[7 + i * 3]), "v": int(t[8 + i * 3])} for i in range(4)]
        raw = [{"color_id": color, "vehicle_id": vehicle, "corners": corners}]
    except ValueError as exc:
        raise ContractError("LINE_INVALID", "non-numeric token in label line") from exc
    (obj,) = resolve_objects(raw, {})
    errors, _ = validate_geometry([obj], 1280, 1024)
    if errors:
        raise ContractError(errors[0]["code"], errors[0]["message"])
    return obj


def objects_digest(objects: Sequence[ResolvedObject]) -> str:
    payload = [
        {
            "color_id": o.color_id,
            "vehicle_id": o.vehicle_id,
            "corners": [{"x": round(c.x, 6), "y": round(c.y, 6), "v": c.v} for c in o.corners],
        }
        for o in objects
    ]
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


_DATA_YAML = """path: .
train: images/train
val: images/val
nc_vehicle: 7
nc_color: 3
nc: 21
kpt_shape: [4, 3]
flip_idx: [1, 0, 3, 2]
vehicle_names: {0: sentry, 1: no1, 2: no2, 3: no3, 4: no4, 5: outpost, 6: base}
names:
  0: red_sentry
  1: red_no1
  2: red_no2
  3: red_no3
  4: red_no4
  5: red_outpost
  6: red_base
  7: blue_sentry
  8: blue_no1
  9: blue_no2
  10: blue_no3
  11: blue_no4
  12: blue_outpost
  13: blue_base
  14: gray_sentry
  15: gray_no1
  16: gray_no2
  17: gray_no3
  18: gray_no4
  19: gray_outpost
  20: gray_base
"""


def render_data_yaml() -> str:
    return _DATA_YAML
