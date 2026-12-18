from __future__ import annotations

import math
from typing import Any

# code -> (默认说明/修复建议, HTTP 状态码)
ERROR_CODES: dict[str, tuple[str, int]] = {
    "CLAIM_LOST": ("claim 不存在、已结束或不属于该条目；请重新调用 claim_items", 409),
    "LEASE_EXPIRED": ("claim 租约已过期，条目已回到队列；请重新调用 claim_items", 409),
    "STALE_REVISION": ("expected_revision 与条目当前修订不一致；请先 get_item 再基于最新修订处理", 409),
    "COVERAGE_INCOMPLETE": ("当前 claim 尚未以足够清晰度查看全图或全部必需分块；按 details.low_resolution_views[].retry_max_side 或 details.missing_tiles 补看", 409),
    "INSUFFICIENT_ZOOM": ("小目标缺少合格放大视图：四角完整、按项目配置留足边距、对象在返回图中的长边达到配置阈值；按 details.objects[*].suggested_max_side 与 min_region 重新 view_image", 409),
    "PREVIEW_REQUIRED": ("当前对象集合缺少成功且最新的 preview_annotation；先重新预览", 409),
    "OBJECT_INVALID": ("对象字段/取值/坐标不合法；按 details 修正后重新调用", 422),
    "GEOMETRY_INVALID": ("角点几何不合法（顺序/凸性/退化/重复/标签冲突）；修正角点后重新预览并提交", 422),
    "CORNER_ORDER_CONFLICT": ("角点顺序疑似旋转 180°（right 指向左且 down 指向上）；按灯条短边中点重新取 lt→lb→rb→rt", 422),
    "LABEL_CONFLICT": ("同一四边形出现冲突的颜色或车型；合并重复对象或修正类别后再提交", 422),
    "BUDGET_EXCEEDED": ("批量请求超过图像数量或字节预算；缩小批次或分批调用", 413),
    "DISCARD_NOT_ALLOWED": ("仅当 rework claim 且最近一次人工驳回包含 IMAGE_UNUSABLE 时才能 confirm_discard", 409),
    "NOT_FOUND": ("对象不存在；检查 item_id 或路径", 404),
    "INVALID_ARGUMENT": ("参数缺失或超出允许范围；按 fix 修正", 422),
    "INVALID_REVIEW": ("审核决定/原因/细化原因/审核者不合法", 400),
    "REVIEW_CONFLICT": ("条目已被处理或修订已变化；刷新后重新审核", 409),
    "ITEM_STATE_INVALID": ("条目当前状态不允许该操作", 409),
    "VIEW_INVALID": ("region/max_side 不合法；region 为整图归一化 [x0,y0,x1,y1]", 422),
    "SUBMISSION_CONFLICT": ("submission_id 已被不同请求内容使用；换新的 submission_id", 409),
    "CONFIG_INVALID": ("项目配置不合法；检查 project.yaml 字段与范围", 422),
    "PROJECT_EXISTS": ("目标目录已存在项目；换目录或直接加载", 409),
    "PROJECT_NOT_FOUND": ("目录中没有 project.yaml；先 atlabel init", 404),
    "INPUT_INVALID": ("摄入输入不存在或不支持；传入目录或 .zip", 422),
    "EXPORT_INVALID": ("导出或导出校验失败；按 details 修复后重新导出到新 export_id", 422),
    "INTERNAL": ("内部错误；查看服务日志", 500),
}


def _sanitize_detail(value: Any) -> Any:
    """把 details 转成严格 JSON 可序列化的值：非有限浮点转字符串，未知对象转字符串。"""
    if isinstance(value, float):
        if math.isfinite(value):
            return value
        if math.isnan(value):
            return "NaN"
        return "Infinity" if value > 0 else "-Infinity"
    if isinstance(value, dict):
        return {str(k): _sanitize_detail(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_sanitize_detail(v) for v in value]
    if value is None or isinstance(value, (bool, int, str)):
        return value
    return str(value)


class AppError(Exception):
    def __init__(self, code: str, message: str | None = None, details: dict[str, Any] | None = None, fix: str | None = None):
        default_msg, self.status_code = ERROR_CODES.get(code, ("unknown error", 500))
        self.code = code
        self.message = message or default_msg
        self.fix = fix or default_msg
        self.details = details or {}
        super().__init__(f"{self.code}: {self.message}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": False,
            "error": {
                "code": self.code,
                "message": self.message,
                "fix": self.fix,
                "details": _sanitize_detail(self.details),
            },
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "AppError":
        err = payload.get("error") or {}
        return cls(
            str(err.get("code", "INTERNAL")),
            err.get("message"),
            err.get("details") if isinstance(err.get("details"), dict) else {},
            err.get("fix"),
        )
