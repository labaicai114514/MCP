from __future__ import annotations

import hashlib
import json
import math
from typing import Any, Mapping, Sequence

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

CONTRACT_VERSION = "armor-ulm-18col@9559111"
GUIDELINE_VERSION = "2026-12-18.1"

DEFAULT_CORNER_MIN_VECTOR_PX = 4.0
DEFAULT_CORNER_AXIS_MIN_COS = 0.7
DEFAULT_EDGE_PAIRING_SUSPECT_RATIO = 0.75

# 像素空间容差：拍照/局部视图归一化到 6 位小数后仍能识别为同一几何
_DISTINCT_EPS_PX = 0.05
_EXACT_GEOMETRY_TOL_PX = 0.05
_APPROX_IOU_MIN = 0.90
_APPROX_CORNER_DIST_RATIO = 0.10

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


def _dist(a: Corner, b: Corner, width: int, height: int) -> float:
    """像素空间欧氏距离；width/height 为原图尺寸。"""
    return math.hypot((b.x - a.x) * width, (b.y - a.y) * height)


def _pixel_dist(a: tuple[float, float], b: tuple[float, float]) -> float:
    return math.hypot(b[0] - a[0], b[1] - a[1])


def _pixel_points(obj: ResolvedObject, width: int, height: int) -> list[tuple[float, float]]:
    return [(c.x * width, c.y * height) for c in obj.corners]


def _cross(a: Corner, b: Corner, c: Corner) -> float:
    return (b.x - a.x) * (c.y - b.y) - (b.y - a.y) * (c.x - b.x)


def _signed_area(points: Sequence[tuple[float, float]]) -> float:
    return sum(points[k][0] * points[(k + 1) % len(points)][1] - points[(k + 1) % len(points)][0] * points[k][1] for k in range(len(points))) / 2.0


def _polygon_area(points: Sequence[tuple[float, float]]) -> float:
    return abs(_signed_area(points))


def _ensure_ccw(points: Sequence[tuple[float, float]]) -> list[tuple[float, float]]:
    pts = list(points)
    return list(reversed(pts)) if _signed_area(pts) < 0 else pts


def _line_intersection(p1: tuple[float, float], p2: tuple[float, float], p3: tuple[float, float], p4: tuple[float, float]) -> tuple[float, float]:
    x1, y1 = p1
    x2, y2 = p2
    x3, y3 = p3
    x4, y4 = p4
    den = (x2 - x1) * (y4 - y3) - (y2 - y1) * (x4 - x3)
    if abs(den) < 1e-12:
        return p2
    t = ((x3 - x1) * (y4 - y3) - (y3 - y1) * (x4 - x3)) / den
    return (x1 + t * (x2 - x1), y1 + t * (y2 - y1))


def _inside(p: tuple[float, float], a: tuple[float, float], b: tuple[float, float]) -> bool:
    return (b[0] - a[0]) * (p[1] - a[1]) - (b[1] - a[1]) * (p[0] - a[0]) >= -1e-9


def _convex_intersection(subject: Sequence[tuple[float, float]], clip: Sequence[tuple[float, float]]) -> list[tuple[float, float]]:
    clip_ccw = _ensure_ccw(clip)
    out = list(subject)
    for i in range(len(clip_ccw)):
        a = clip_ccw[i]
        b = clip_ccw[(i + 1) % len(clip_ccw)]
        inp = out
        out = []
        if not inp:
            break
        s = inp[-1]
        for e in inp:
            e_in = _inside(e, a, b)
            s_in = _inside(s, a, b)
            if e_in:
                if not s_in:
                    out.append(_line_intersection(s, e, a, b))
                out.append(e)
            elif s_in:
                out.append(_line_intersection(s, e, a, b))
            s = e
    return out


def _polygon_iou(a: Sequence[tuple[float, float]], b: Sequence[tuple[float, float]]) -> float:
    inter = _polygon_area(_convex_intersection(a, b))
    union = _polygon_area(a) + _polygon_area(b) - inter
    return inter / union if union > 0 else 0.0


def _corner_alignment(a: Sequence[tuple[float, float]], b: Sequence[tuple[float, float]]) -> tuple[float, float, int]:
    """四种循环对齐的最小平均/最大角点距离；仅用于重复与冲突检测，不改写标签。"""
    best: tuple[float, float, int] | None = None
    for shift in range(4):
        dists = [_pixel_dist(a[i], b[(i + shift) % 4]) for i in range(4)]
        mean_d = sum(dists) / 4.0
        max_d = max(dists)
        key = (mean_d, max_d, shift)
        if best is None or key < best:
            best = key
    assert best is not None
    return best[0], best[1], best[2]


def _short_edge(points: Sequence[tuple[float, float]]) -> float:
    return min(_pixel_dist(points[k], points[(k + 1) % 4]) for k in range(4))


def _bbox_iou(a: ResolvedObject, b: ResolvedObject, width: int, height: int) -> float:
    ax0, ay0, ax1, ay1 = a.bbox[0] * width, a.bbox[1] * height, a.bbox[2] * width, a.bbox[3] * height
    bx0, by0, bx1, by1 = b.bbox[0] * width, b.bbox[1] * height, b.bbox[2] * width, b.bbox[3] * height
    ix0, iy0 = max(ax0, bx0), max(ay0, by0)
    ix1, iy1 = min(ax1, bx1), min(ay1, by1)
    inter = max(0.0, ix1 - ix0) * max(0.0, iy1 - iy0)
    union = max(0.0, ax1 - ax0) * max(0.0, ay1 - ay0) + max(0.0, bx1 - bx0) * max(0.0, by1 - by0) - inter
    return inter / union if union > 0 else 0.0


def validate_geometry(
    objects: Sequence[ResolvedObject],
    width: int,
    height: int,
    *,
    corner_min_vector_px: float = DEFAULT_CORNER_MIN_VECTOR_PX,
    corner_axis_min_cos: float = DEFAULT_CORNER_AXIS_MIN_COS,
    edge_pairing_suspect_ratio: float = DEFAULT_EDGE_PAIRING_SUSPECT_RATIO,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """硬错误 + 不阻止提交的告警；坐标绕向按图像坐标系（y 向下）的 lt→lb→rb→rt 为负号。"""
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    pixel_points = [_pixel_points(obj, width, height) for obj in objects]
    for i, obj in enumerate(objects):
        cs = obj.corners
        p = pixel_points[i]
        if any(_pixel_dist(p[a], p[b]) < _DISTINCT_EPS_PX for a in range(4) for b in range(a + 1, 4)):
            errors.append({"code": "GEOMETRY_INVALID", "message": "corners must be distinct", "object_index": i})
        crosses = [_cross(cs[k], cs[(k + 1) % 4], cs[(k + 2) % 4]) for k in range(4)]
        if all(c < -1e-9 for c in crosses):
            pass
        elif all(c > 1e-9 for c in crosses):
            errors.append({"code": "GEOMETRY_INVALID", "message": "corner order must be lt -> lb -> rb -> rt (reversed winding)", "object_index": i})
        else:
            errors.append({"code": "GEOMETRY_INVALID", "message": "corners must form a strict convex quadrilateral in lt->lb->rb->rt order", "object_index": i})
        area = _polygon_area([(c.x, c.y) for c in cs])
        if area <= 1e-8:
            errors.append({"code": "GEOMETRY_INVALID", "message": "polygon area is too small", "object_index": i})
        if sum(1 for c in cs if c.v > 0) < 3:
            warnings.append({"code": "FEW_VISIBLE_CORNERS", "message": "fewer than 3 corners have v > 0", "object_index": i})
        long_px = max(obj.w * width, obj.h * height)
        if long_px < 8.0:
            warnings.append({"code": "OBJECT_TOO_SMALL", "message": f"object long edge is only {long_px:.2f} source px", "object_index": i})

        # 角点方向语义：right 应指向图像 +x，down 应指向图像 +y（lt→lb→rb→rt）。
        right = ((p[2][0] + p[3][0] - p[0][0] - p[1][0]) / 2.0, (p[2][1] + p[3][1] - p[0][1] - p[1][1]) / 2.0)
        down = ((p[1][0] + p[2][0] - p[0][0] - p[3][0]) / 2.0, (p[1][1] + p[2][1] - p[0][1] - p[3][1]) / 2.0)
        rlen = math.hypot(*right)
        dlen = math.hypot(*down)
        order_info: dict[str, Any] = {
            "right": [round(right[0], 3), round(right[1], 3)],
            "down": [round(down[0], 3), round(down[1], 3)],
            "right_len_px": round(rlen, 3),
            "down_len_px": round(dlen, 3),
        }
        all_visible = all(c.v == 2 for c in cs)
        if all_visible:
            if rlen > corner_min_vector_px and dlen > corner_min_vector_px:
                right_cos = abs(right[0]) / rlen
                down_cos = abs(down[1]) / dlen
                order_info["right_x_cos"] = round(right_cos, 4)
                order_info["down_y_cos"] = round(down_cos, 4)
                if right[0] < 0 and down[1] < 0 and right_cos >= corner_axis_min_cos and down_cos >= corner_axis_min_cos:
                    errors.append({
                        "code": "CORNER_ORDER_CONFLICT",
                        "message": "corner order looks rotated 180 degrees (right points left and down points up); re-check lt→lb→rb→rt at the light-bar short-edge midpoints",
                        "object_index": i,
                        **order_info,
                    })
                elif right[0] < 0 or down[1] < 0 or right_cos < corner_axis_min_cos or down_cos < corner_axis_min_cos:
                    warnings.append({
                        "code": "CORNER_ORDER_AMBIGUOUS",
                        "message": "corner order direction is oblique or partially reversed; re-check the four light-bar short-edge midpoints before submitting",
                        "object_index": i,
                        **order_info,
                    })
            else:
                warnings.append({
                    "code": "CORNER_ORDER_AMBIGUOUS",
                    "message": "object is too small to verify corner orientation from geometry alone",
                    "object_index": i,
                    **order_info,
                })
        else:
            warnings.append({
                "code": "CORNER_ORDER_AMBIGUOUS",
                "message": "not all four corners are fully visible (v=2); corner orientation cannot be fully verified",
                "object_index": i,
                **order_info,
            })

        top_bottom = _dist(cs[0], cs[3], width, height) + _dist(cs[1], cs[2], width, height)
        left_right = _dist(cs[0], cs[1], width, height) + _dist(cs[2], cs[3], width, height)
        if left_right > 0 and top_bottom <= left_right * edge_pairing_suspect_ratio:
            warnings.append({
                "code": "EDGE_PAIRING_SUSPECT",
                "message": "lt-rt/lb-rb should usually be the two longer horizontal edges; check the light-bar short-edge midpoints",
                "object_index": i,
                "top_bottom_px": round(top_bottom, 3),
                "left_right_px": round(left_right, 3),
            })
        if any(c.x <= 1e-9 or c.x >= 1 - 1e-9 or c.y <= 1e-9 or c.y >= 1 - 1e-9 for c in cs):
            warnings.append({"code": "BOUNDARY_CLAMPED", "message": "one or more corners lie on the image boundary", "object_index": i})

        for j in range(i):
            other = objects[j]
            other_p = pixel_points[j]
            mean_d, max_d, _shift = _corner_alignment(p, other_p)
            same_label = (other.color_id, other.vehicle_id) == (obj.color_id, obj.vehicle_id)
            if max_d <= _EXACT_GEOMETRY_TOL_PX:
                if same_label:
                    errors.append({
                        "code": "DUPLICATE_OBJECT",
                        "message": f"object[{i}] duplicates object[{j}]",
                        "object_index": i,
                        "duplicate_index": j,
                    })
                else:
                    errors.append({
                        "code": "LABEL_CONFLICT",
                        "message": f"object[{i}] and object[{j}] share the same quadrilateral but conflict on color/vehicle",
                        "object_index": i,
                        "conflict_index": j,
                        "label": {"color_id": obj.color_id, "vehicle_id": obj.vehicle_id},
                        "conflicting_label": {"color_id": other.color_id, "vehicle_id": other.vehicle_id},
                    })
                continue
            if not same_label:
                iou = _polygon_iou(p, other_p)
                short_edge = _short_edge(p)
                if iou >= _APPROX_IOU_MIN and mean_d <= _APPROX_CORNER_DIST_RATIO * short_edge:
                    warnings.append({
                        "code": "LABEL_CONFLICT_SUSPECT",
                        "message": f"object[{i}] and object[{j}] nearly coincide but conflict on color/vehicle; human review recommended",
                        "object_index": i,
                        "conflict_index": j,
                        "polygon_iou": round(iou, 4),
                        "mean_corner_distance_px": round(mean_d, 3),
                        "short_edge_px": round(short_edge, 3),
                        "label": {"color_id": obj.color_id, "vehicle_id": obj.vehicle_id},
                        "conflicting_label": {"color_id": other.color_id, "vehicle_id": other.vehicle_id},
                    })
            elif _bbox_iou(obj, other, width, height) > 0.95:
                errors.append({
                    "code": "DUPLICATE_OBJECT",
                    "message": f"object[{i}] duplicates object[{j}]",
                    "object_index": i,
                    "duplicate_index": j,
                })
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
