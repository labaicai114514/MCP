from __future__ import annotations

import asyncio
import base64
import json
import os
from typing import Any

import httpx

from . import workflow
from .errors import AppError
from .project import Project, get_guideline

__all__ = [
    "TOOL_NAMES",
    "RESOURCE_URIS",
    "PROMPT_NAMES",
    "LocalBackend",
    "HttpBackend",
    "build_mcp_server",
    "main_stdio",
]

TOOL_NAMES = (
    "project_status",
    "claim_items",
    "get_item",
    "scan_plan",
    "view_image",
    "preview_annotation",
    "submit_annotation",
    "confirm_discard",
)
RESOURCE_URIS = ("atlabel://guideline", "atlabel://schema", "atlabel://project")
PROMPT_NAMES = ("annotate-next", "reannotate-rejected")
DEFAULT_URL = "http://127.0.0.1:8765"

SERVER_INSTRUCTIONS = (
    "atlabel 装甲板标注服务：先读取 atlabel://guideline 与 atlabel://schema，"
    "然后循环 claim_items → scan_plan → view_image(全图 + 全部分块 + 候选局部放大) → "
    "preview_annotation → submit_annotation；rework 任务先看驳回原因并重新看图；没有任务时停止。"
    "服务端不运行任何模型，也不提供导出、删除、接受或审核工具。"
)


def _split_image(data: dict[str, Any]) -> tuple[dict[str, Any], bytes]:
    payload = dict(data)
    mime = payload.pop("image_mime", None) or "image/jpeg"
    raw = payload.pop("image_base64", None)
    if not isinstance(raw, str):
        raise AppError("INTERNAL", "daemon response is missing image_base64", {"image_mime": mime})
    try:
        image = base64.b64decode(raw, validate=True)
    except Exception as exc:
        raise AppError("INTERNAL", "daemon returned invalid base64 image data", {}) from exc
    if mime != "image/jpeg":
        raise AppError("INTERNAL", f"unexpected image mime type {mime!r}", {"image_mime": mime})
    return payload, image


class LocalBackend:
    """In-process backend used when MCP is mounted inside the atlabel daemon."""

    def __init__(
        self,
        project: Project,
        actor: str | None = None,
        model: str | None = None,
        run_id: str | None = None,
    ):
        self.project = project
        self.actor = actor
        self.model = model
        self.run_id = run_id

    async def status(self) -> dict[str, Any]:
        return await asyncio.to_thread(workflow.project_status, self.project)

    async def claim(self, kind: str = "auto", limit: int = 1, lease_seconds: int | None = None) -> dict[str, Any]:
        return await asyncio.to_thread(
            workflow.claim_items,
            self.project,
            kind=kind,
            limit=limit,
            lease_seconds=lease_seconds,
            actor=self.actor,
            model=self.model,
            run_id=self.run_id,
        )

    async def get_item(self, item_id: str) -> dict[str, Any]:
        return await asyncio.to_thread(workflow.get_item, self.project, item_id)

    async def scan_plan(self, item_id: str) -> dict[str, Any]:
        return await asyncio.to_thread(workflow.get_scan_plan, self.project, item_id)

    async def view(
        self,
        item_id: str,
        claim_id: str,
        region: list[float] | None = None,
        max_side: int | None = None,
        grid: bool = False,
    ) -> tuple[dict[str, Any], bytes]:
        return await asyncio.to_thread(
            workflow.view_image, self.project, item_id, claim_id, region=region, max_side=max_side, grid=grid
        )

    async def preview(self, item_id: str, claim_id: str, objects: list[dict[str, Any]]) -> tuple[dict[str, Any], bytes]:
        return await asyncio.to_thread(workflow.preview_annotation, self.project, item_id, claim_id, objects)

    async def submit(
        self,
        item_id: str,
        claim_id: str,
        expected_revision: int,
        submission_id: str,
        objects: list[dict[str, Any]],
        notes: str | None = None,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            workflow.submit_annotation,
            self.project,
            item_id,
            claim_id,
            expected_revision,
            submission_id,
            objects,
            notes=notes,
        )

    async def discard(self, item_id: str, claim_id: str, reason_code: str, note: str | None = None) -> dict[str, Any]:
        return await asyncio.to_thread(
            workflow.confirm_discard, self.project, item_id, claim_id, reason_code, note=note
        )

    async def guideline(self) -> dict[str, Any]:
        data = await asyncio.to_thread(get_guideline, self.project)
        return {"ok": True, **data}

    async def schema(self) -> dict[str, Any]:
        from .api import schema_payload

        return schema_payload()


class HttpBackend:
    """Thin REST client used by the stdio bridge. Keeps no business rules."""

    def __init__(
        self,
        base_url: str,
        actor: str | None = None,
        model: str | None = None,
        run_id: str | None = None,
        timeout: float = 120.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.actor = actor
        self.model = model
        self.run_id = run_id
        self.timeout = timeout
        self.transport = transport

    async def _request(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        url = self.base_url + path
        try:
            async with httpx.AsyncClient(timeout=self.timeout, transport=self.transport) as client:
                response = await client.request(method, url, json=body)
        except httpx.HTTPError as exc:
            raise AppError(
                "INTERNAL",
                f"cannot reach atlabel daemon at {self.base_url}: {exc}",
                {"url": url},
                fix="先运行 atlabel serve <project_dir>，并确认 ATLABEL_URL 指向该服务",
            ) from exc
        if response.status_code >= 400:
            try:
                parsed = response.json()
            except ValueError:
                parsed = None
            if isinstance(parsed, dict) and parsed.get("ok") is False and isinstance(parsed.get("error"), dict):
                raise AppError.from_dict(parsed)
            raise AppError(
                "INTERNAL",
                f"atlabel daemon returned HTTP {response.status_code}",
                {"status_code": response.status_code, "body": response.text[:500]},
                fix="检查 atlabel serve 日志与版本是否匹配",
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise AppError(
                "INTERNAL", "atlabel daemon returned a non-JSON response", {"status_code": response.status_code}
            ) from exc
        if not isinstance(data, dict):
            raise AppError("INTERNAL", "atlabel daemon returned an unexpected payload", {})
        return data

    async def status(self) -> dict[str, Any]:
        return await self._request("GET", "/api/status")

    async def guideline(self) -> dict[str, Any]:
        return await self._request("GET", "/api/guideline")

    async def schema(self) -> dict[str, Any]:
        return await self._request("GET", "/api/schema")

    async def get_item(self, item_id: str) -> dict[str, Any]:
        return await self._request("GET", "/api/items/" + item_id)

    async def scan_plan(self, item_id: str) -> dict[str, Any]:
        return await self._request("GET", "/api/items/" + item_id + "/scan-plan")

    async def claim(self, kind: str = "auto", limit: int = 1, lease_seconds: int | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {"kind": kind, "limit": limit, "lease_seconds": lease_seconds}
        if self.actor:
            body["actor"] = self.actor
        if self.model:
            body["model"] = self.model
        if self.run_id:
            body["run_id"] = self.run_id
        return await self._request("POST", "/api/claims", body)

    async def view(
        self,
        item_id: str,
        claim_id: str,
        region: list[float] | None = None,
        max_side: int | None = None,
        grid: bool = False,
    ) -> tuple[dict[str, Any], bytes]:
        body = {"claim_id": claim_id, "region": region, "max_side": max_side, "grid": bool(grid)}
        data = await self._request("POST", "/api/items/" + item_id + "/views", body)
        return _split_image(data)

    async def preview(
        self, item_id: str, claim_id: str, objects: list[dict[str, Any]]
    ) -> tuple[dict[str, Any], bytes]:
        data = await self._request("POST", "/api/items/" + item_id + "/preview", {"claim_id": claim_id, "objects": objects})
        return _split_image(data)

    async def submit(
        self,
        item_id: str,
        claim_id: str,
        expected_revision: int,
        submission_id: str,
        objects: list[dict[str, Any]],
        notes: str | None = None,
    ) -> dict[str, Any]:
        body = {
            "claim_id": claim_id,
            "expected_revision": expected_revision,
            "submission_id": submission_id,
            "objects": objects,
            "notes": notes,
        }
        return await self._request("POST", "/api/items/" + item_id + "/submit", body)

    async def discard(self, item_id: str, claim_id: str, reason_code: str, note: str | None = None) -> dict[str, Any]:
        body = {"claim_id": claim_id, "reason_code": reason_code, "note": note}
        return await self._request("POST", "/api/items/" + item_id + "/discard", body)


def build_mcp_server(backend: Any):
    """Build the fixed 8-tool MCP server over a LocalBackend or HttpBackend."""
    from mcp.server import MCPServer
    from mcp.server.mcpserver import Image

    async def _call(fn):
        try:
            return await fn()
        except AppError as exc:
            return exc.to_dict()
        except Exception as exc:  # noqa: BLE001 - structured error instead of protocol failure
            err = AppError("INTERNAL", f"unexpected tool failure: {type(exc).__name__}: {exc}")
            return err.to_dict()

    mcp = MCPServer(name="atlabel", instructions=SERVER_INSTRUCTIONS, version="0.1.0")

    @mcp.tool(
        name="project_status",
        description=(
            "只读：查看项目队列各状态计数、可认领数量、活跃/过期租约数、规范版本、租约/扫描/小目标/看图参数与下一步提示。"
            "开始工作或队列空闲时调用。"
        ),
        structured_output=False,
    )
    async def project_status() -> Any:
        return await _call(backend.status)

    @mcp.tool(
        name="claim_items",
        description=(
            "原子认领 1-4 条任务（rework 优先于首次标注）。kind=auto|first|rework，limit 1-4，lease_seconds 可选 1-86400。"
            "返回 claim_id、item_id、task_type、图像宽高、当前修订、历史驳回与上次驳回原因。"
            "每条任务用返回的 claim_id 调用后续工具；租约过期后认领失效，需要重新认领。"
        ),
        structured_output=False,
    )
    async def claim_items(kind: str = "auto", limit: int = 1, lease_seconds: int | None = None) -> Any:
        return await _call(lambda: backend.claim(kind=kind, limit=limit, lease_seconds=lease_seconds))

    @mcp.tool(
        name="get_item",
        description=(
            "只读：重新读取单条任务的当前状态、来源、当前修订（含整图归一化对象与 bbox）、历次修订摘要、"
            "人工审核记录、claim 与事件历史。二次审查前用它核对驳回原因。"
        ),
        structured_output=False,
    )
    async def get_item(item_id: str) -> Any:
        return await _call(lambda: backend.get_item(item_id))

    @mcp.tool(
        name="scan_plan",
        description=(
            "只读：获取该图必须覆盖的分块计划：有序分块列表（region 为整图归一化 [x0,y0,x1,y1]，px_region 为原图像素区域）、"
            "预设与推荐返回长边 return_long_side、分块数、告警。提交前必须先看全图并逐块查看每个分块。"
        ),
        structured_output=False,
    )
    async def scan_plan(item_id: str) -> Any:
        return await _call(lambda: backend.scan_plan(item_id))

    @mcp.tool(
        name="view_image",
        description=(
            "查看全图（省略 region）、扫描分块或任意放大区域；region 为整图归一化 [x0,y0,x1,y1]，"
            "max_side 为返回图长边（256-1600，默认 1280）。返回一张严格等于请求区域、无白边无拉伸的 JPEG 图，"
            "以及文本元数据（view_id、实际 region、输出宽高、缩放比例、覆盖进度）。查看会记录覆盖证据并续租。"
        ),
        structured_output=False,
    )
    async def view_image(
        item_id: str,
        claim_id: str,
        region: list[float] | None = None,
        max_side: int | None = None,
        grid: bool = False,
    ) -> Any:
        async def run():
            payload, image = await backend.view(item_id, claim_id, region=region, max_side=max_side, grid=grid)
            return [Image(data=image, format="jpeg"), payload]

        return await _call(run)

    @mcp.tool(
        name="preview_annotation",
        description=(
            "渲染整图只读叠加预览供提交前核对：返回叠加图与解析后的整图归一化对象（含 bbox）、pixel_size、"
            "errors、warnings、objects_digest、evidence（覆盖/小目标放大/预览）与 can_submit。不生成修订；"
            "随后提交的对象必须与最近一次成功预览的 objects_digest 完全一致。"
        ),
        structured_output=False,
    )
    async def preview_annotation(item_id: str, claim_id: str, objects: list[dict[str, Any]]) -> Any:
        async def run():
            payload, image = await backend.preview(item_id, claim_id, objects)
            return [Image(data=image, format="jpeg"), payload]

        return await _call(run)

    @mcp.tool(
        name="submit_annotation",
        description=(
            "提交首次标注或二次审查修正：需要 expected_revision（首次为 0，二次审查用当前修订号）、新的唯一 submission_id、"
            "本 claim 的全图与全部分块覆盖证据、小目标放大证据，以及与最近一次成功预览一致的对象。"
            "对象可带 view_id 表示角点用该视图局部 [0,1] 坐标；框由服务端按四角 AABB 计算。"
            "成功后生成不可变修订并转 pending_review。"
        ),
        structured_output=False,
    )
    async def submit_annotation(
        item_id: str,
        claim_id: str,
        expected_revision: int,
        submission_id: str,
        objects: list[dict[str, Any]],
        notes: str | None = None,
    ) -> Any:
        return await _call(
            lambda: backend.submit(item_id, claim_id, expected_revision, submission_id, objects, notes=notes)
        )

    @mcp.tool(
        name="confirm_discard",
        description=(
            "二次审查专用：仅当最近一次人工驳回原因为 IMAGE_UNUSABLE（图片不可用）且本 claim 已重新看完全图与全部分块时可用。"
            "reason_code 取 NO_ARMOR|DUPLICATE|TOO_DEGRADED|NOT_TARGET|OTHER（OTHER 必填 note）。"
            "成功后条目转 discarded，保留全部历史，不进入导出。"
        ),
        structured_output=False,
    )
    async def confirm_discard(item_id: str, claim_id: str, reason_code: str, note: str | None = None) -> Any:
        return await _call(lambda: backend.discard(item_id, claim_id, reason_code, note=note))

    @mcp.resource(
        "atlabel://guideline",
        name="guideline",
        description="当前 atlabel 标注规范全文（版本化）。",
        mime_type="text/markdown",
    )
    async def guideline_resource() -> str:
        try:
            data = await backend.guideline()
        except AppError as exc:
            return json.dumps(exc.to_dict(), ensure_ascii=False)
        text = data.get("text")
        return text if isinstance(text, str) else json.dumps(data, ensure_ascii=False, indent=2)

    @mcp.resource(
        "atlabel://schema",
        name="schema",
        description="对象 JSON Schema、类型/角点映射、审核原因与错误码。",
        mime_type="application/json",
    )
    async def schema_resource() -> str:
        try:
            data = await backend.schema()
        except AppError as exc:
            data = exc.to_dict()
        return json.dumps(data, ensure_ascii=False, indent=2)

    @mcp.resource(
        "atlabel://project",
        name="project",
        description="项目配置摘要与实时队列统计。",
        mime_type="application/json",
    )
    async def project_resource() -> str:
        try:
            data = await backend.status()
        except AppError as exc:
            data = exc.to_dict()
        return json.dumps(data, ensure_ascii=False, indent=2)

    @mcp.prompt(name="annotate-next", description="首次标注的标准调用顺序。")
    async def annotate_next() -> str:
        return (
            "读取 atlabel://guideline 与 atlabel://schema。循环调用 claim_items(kind='auto', limit=1)；没有任务时停止。"
            "对每条任务：scan_plan(item_id) -> view_image(item_id, claim_id) 看全图 -> "
            "对每个 tile 调用 view_image(region=tile.region, max_side=preset.return_long_side) -> "
            "对候选放大到 max_side=1600 并用该 view_id 的局部坐标写对象 -> "
            "preview_annotation 核对叠加、errors、warnings 与 can_submit -> "
            "submit_annotation(expected_revision=当前修订, submission_id=新的唯一值)。"
            "禁止跳过全图或分块，禁止提交与最近一次成功预览不一致的对象。"
        )

    @mcp.prompt(name="reannotate-rejected", description="二次审查（rework）的标准调用顺序。")
    async def reannotate_rejected() -> str:
        return (
            "读取 atlabel://guideline 与 atlabel://schema。循环调用 claim_items(kind='rework', limit=1)；没有任务时停止。"
            "对每条 rework 任务：先读 claims[0].last_rejection 中人工驳回的 reason_code、sub_reasons 与 note，"
            "再从原图重新执行 scan_plan -> 全图 -> 全部分块 -> 局部放大，不能只改旧修订的一个字段。"
            "只有 last_rejection.reason_code 为 IMAGE_UNUSABLE 且重新看完全图和全部分块后才可 confirm_discard；"
            "否则 preview_annotation 后 submit_annotation。"
        )

    return mcp


def main_stdio() -> None:
    url = (os.environ.get("ATLABEL_URL") or DEFAULT_URL).strip() or DEFAULT_URL
    backend = HttpBackend(
        url,
        actor=(os.environ.get("ATLABEL_ACTOR") or "").strip() or None,
        model=(os.environ.get("ATLABEL_MODEL") or "").strip() or None,
        run_id=(os.environ.get("ATLABEL_RUN_ID") or "").strip() or None,
    )
    server = build_mcp_server(backend)
    server.run(transport="stdio")


if __name__ == "__main__":
    main_stdio()
