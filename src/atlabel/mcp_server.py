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
    "get_annotation_batch",
    "view_regions_batch",
    "preview_batch",
    "submit_batch",
)
RESOURCE_URIS = ("atlabel://guideline", "atlabel://schema", "atlabel://project")
PROMPT_NAMES = ("annotate-next", "reannotate-rejected")
DEFAULT_URL = "http://127.0.0.1:8765"

SERVER_INSTRUCTIONS = (
    "atlabel 装甲板标注服务：先读取 atlabel://guideline 与 atlabel://schema。"
    "单张用 claim_items → scan_plan → view_image(全图 + 全部分块 + 最小必要放大) → preview_annotation → submit_annotation；"
    "多张优先 get_annotation_batch → view_regions_batch 补图 → preview_batch → submit_batch；同批认领的条目必须合并为一次 preview_batch 与一次 submit_batch，不要逐项调用。"
    "只标同一块装甲板的中央面板 + 左右成对灯条；四个角点是两条灯条短边中点（lt→lb→rb→rt）；"
    "小目标只用达到闸门所需的最小 max_side；preview 只在最终检查时调用，不要为了读取 min_region 提前 preview。"
    "rework 任务先看驳回原因并重新看图；没有任务时停止。服务端不运行任何模型，也不提供导出、删除、接受或审核工具。"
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


def _split_image_optional(data: dict[str, Any]) -> tuple[dict[str, Any], bytes | None]:
    if data.get("image_base64") is None:
        payload = dict(data)
        payload.pop("image_mime", None)
        payload.pop("image_base64", None)
        return payload, None
    return _split_image(data)


def _split_images(data: dict[str, Any]) -> tuple[dict[str, Any], list[bytes]]:
    payload = dict(data)
    mime = payload.pop("image_mime", None) or "image/jpeg"
    raw_items = payload.pop("images_base64", [])
    if not isinstance(raw_items, list):
        raise AppError("INTERNAL", "daemon returned malformed images_base64", {})
    if mime != "image/jpeg":
        raise AppError("INTERNAL", f"unexpected image mime type {mime!r}", {"image_mime": mime})
    images: list[bytes] = []
    for idx, raw in enumerate(raw_items):
        if not isinstance(raw, str):
            raise AppError("INTERNAL", "daemon returned a non-string batch image", {"index": idx})
        try:
            images.append(base64.b64decode(raw, validate=True))
        except Exception as exc:
            raise AppError("INTERNAL", "daemon returned invalid base64 batch image data", {"index": idx}) from exc
    meta = payload.get("images")
    expected = len(meta) if isinstance(meta, list) else len(images)
    if len(images) != expected:
        raise AppError("INTERNAL", "batch image count does not match images metadata", {"images": len(images), "metadata": expected})
    return payload, images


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

    async def preview(
        self, item_id: str, claim_id: str, objects: list[dict[str, Any]], include_image: bool = True
    ) -> tuple[dict[str, Any], bytes | None]:
        return await asyncio.to_thread(
            workflow.preview_annotation, self.project, item_id, claim_id, objects, include_image=include_image
        )

    async def get_annotation_batch(
        self,
        strategy: str = "auto",
        limit: int = 1,
        lease_seconds: int | None = None,
        max_images: int = workflow.DEFAULT_BATCH_MAX_IMAGES,
        max_bytes: int = workflow.DEFAULT_BATCH_MAX_BYTES,
    ) -> tuple[dict[str, Any], list[bytes]]:
        return await asyncio.to_thread(
            workflow.get_annotation_batch,
            self.project,
            strategy=strategy,
            limit=limit,
            lease_seconds=lease_seconds,
            max_images=max_images,
            max_bytes=max_bytes,
            actor=self.actor,
            model=self.model,
            run_id=self.run_id,
        )

    async def view_regions_batch(
        self, requests: list[dict[str, Any]], max_bytes: int = workflow.DEFAULT_BATCH_MAX_BYTES
    ) -> tuple[dict[str, Any], list[bytes]]:
        return await asyncio.to_thread(workflow.view_regions_batch, self.project, requests, max_bytes=max_bytes)

    async def preview_batch(
        self,
        requests: list[dict[str, Any]],
        include_image: bool = True,
        max_bytes: int = workflow.DEFAULT_BATCH_MAX_BYTES,
    ) -> tuple[dict[str, Any], list[bytes]]:
        return await asyncio.to_thread(
            workflow.preview_batch, self.project, requests, include_image=include_image, max_bytes=max_bytes
        )

    async def submit_batch(self, requests: list[dict[str, Any]]) -> dict[str, Any]:
        return await asyncio.to_thread(workflow.submit_batch, self.project, requests)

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
        self, item_id: str, claim_id: str, objects: list[dict[str, Any]], include_image: bool = True
    ) -> tuple[dict[str, Any], bytes | None]:
        data = await self._request(
            "POST", "/api/items/" + item_id + "/preview",
            {"claim_id": claim_id, "objects": objects, "include_image": bool(include_image)},
        )
        return _split_image_optional(data)

    async def get_annotation_batch(
        self,
        strategy: str = "auto",
        limit: int = 1,
        lease_seconds: int | None = None,
        max_images: int = workflow.DEFAULT_BATCH_MAX_IMAGES,
        max_bytes: int = workflow.DEFAULT_BATCH_MAX_BYTES,
    ) -> tuple[dict[str, Any], list[bytes]]:
        body: dict[str, Any] = {
            "strategy": strategy, "limit": limit, "lease_seconds": lease_seconds,
            "max_images": max_images, "max_bytes": max_bytes,
        }
        if self.actor:
            body["actor"] = self.actor
        if self.model:
            body["model"] = self.model
        if self.run_id:
            body["run_id"] = self.run_id
        data = await self._request("POST", "/api/batches/claim", body)
        return _split_images(data)

    async def view_regions_batch(
        self, requests: list[dict[str, Any]], max_bytes: int = workflow.DEFAULT_BATCH_MAX_BYTES
    ) -> tuple[dict[str, Any], list[bytes]]:
        data = await self._request("POST", "/api/batches/views", {"requests": requests, "max_bytes": max_bytes})
        return _split_images(data)

    async def preview_batch(
        self,
        requests: list[dict[str, Any]],
        include_image: bool = True,
        max_bytes: int = workflow.DEFAULT_BATCH_MAX_BYTES,
    ) -> tuple[dict[str, Any], list[bytes]]:
        data = await self._request(
            "POST", "/api/batches/previews",
            {"requests": requests, "include_image": bool(include_image), "max_bytes": max_bytes},
        )
        return _split_images(data)

    async def submit_batch(self, requests: list[dict[str, Any]]) -> dict[str, Any]:
        return await self._request("POST", "/api/batches/submits", {"requests": requests})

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
    """Build the fixed 12-tool MCP server over a LocalBackend or HttpBackend."""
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
            "max_side 为返回图长边（256-1600）。省略 max_side 时取 min(默认 1280, 请求区域原生长边)，不做无信息上采样；"
            "需要放大时显式指定 max_side（小目标用达到闸门所需的最小值）。返回一张严格等于请求区域、无白边无拉伸的 JPEG 图，"
            "以及文本元数据（view_id、实际 region、输出宽高、缩放比例、image_bytes、覆盖进度与 low_resolution_views）。查看会记录覆盖证据并续租。"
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
            "最终检查用：渲染整图只读叠加预览（输出长边封顶为 min(view_default_max_side, 原图长边)，不再上采样），"
            "返回叠加图与解析后的整图归一化对象（含 bbox）、pixel_size、errors、warnings、objects_digest、"
            "evidence（覆盖/低清明细/小目标放大/预览）与 can_submit。include_image=false 时只返回摘要不含图片，节省 token。"
            "不要为了读取 min_region 提前调用 preview；小目标区域可按 guideline 公式自行计算。不生成修订；"
            "随后提交的对象必须与最近一次成功预览的 objects_digest 完全一致。"
        ),
        structured_output=False,
    )
    async def preview_annotation(
        item_id: str, claim_id: str, objects: list[dict[str, Any]], include_image: bool = True
    ) -> Any:
        async def run():
            payload, image = await backend.preview(item_id, claim_id, objects, include_image=include_image)
            if image is None:
                return payload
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

    @mcp.tool(
        name="get_annotation_batch",
        description=(
            "批量领取并取图（E1）：短事务原子认领 1-4 条任务（rework 优先），按图像数量 max_images 先缩小批宽，"
            "再按字节预算 max_bytes 返回全图与分块图。返回前 N 个 content 为图片、按 payload.images[].image_index 0..N-1 顺序排列，"
            "最后是文本清单（含 batch_id、每项 claim/修订/scan_plan/images/pending_images/覆盖摘要、预算与耗时）。"
            "未返回的 pending_images 未计入覆盖，必须用 view_regions_batch 补取；预算不足时不会偷偷降低分辨率。"
        ),
        structured_output=False,
    )
    async def get_annotation_batch(
        strategy: str = "auto",
        limit: int = 1,
        lease_seconds: int | None = None,
        max_images: int = 16,
        max_bytes: int = 6_000_000,
    ) -> Any:
        async def run():
            payload, images = await backend.get_annotation_batch(
                strategy=strategy, limit=limit, lease_seconds=lease_seconds,
                max_images=max_images, max_bytes=max_bytes,
            )
            if not images:
                return payload
            return [Image(data=b, format="jpeg") for b in images] + [payload]

        return await _call(run)

    @mcp.tool(
        name="view_regions_batch",
        description=(
            "批量查看局部区域（1-12 项）：每项含 item_id、claim_id、可选 region、max_side、grid。逐项隔离失败，"
            "返回前 N 个 content 为图片（对应 payload.images[].image_index 顺序）与文本清单 results（独立 view_id、覆盖进度或 error.code/fix）。"
            "超过字节预算 max_bytes 的请求不返回图片、不记录覆盖，返回 BUDGET_EXCEEDED；缩小批次或提高 max_bytes 后重发。"
        ),
        structured_output=False,
    )
    async def view_regions_batch(requests: list[dict[str, Any]], max_bytes: int = 6_000_000) -> Any:
        async def run():
            payload, images = await backend.view_regions_batch(requests, max_bytes=max_bytes)
            if not images:
                return payload
            return [Image(data=b, format="jpeg") for b in images] + [payload]

        return await _call(run)

    @mcp.tool(
        name="preview_batch",
        description=(
            "批量最终检查（1-8 项）：同批认领的条目应合并为一次调用；每项含 item_id、claim_id、objects、可选 include_image。逐项隔离失败，"
            "返回预览摘要（errors、warnings、evidence 含覆盖/低清明细/小目标放大、objects_digest、can_submit）与可选叠加图，"
            "图片按 payload.images[].image_index 顺序排在文本前。include_image=false 不渲染图片，节省 token；"
            "可以只对最终确认的对象调用。提交对象必须与最近一次成功预览摘要一致。"
        ),
        structured_output=False,
    )
    async def preview_batch(
        requests: list[dict[str, Any]], include_image: bool = True, max_bytes: int = 6_000_000
    ) -> Any:
        async def run():
            payload, images = await backend.preview_batch(requests, include_image=include_image, max_bytes=max_bytes)
            if not images:
                return payload
            return [Image(data=b, format="jpeg") for b in images] + [payload]

        return await _call(run)

    @mcp.tool(
        name="submit_batch",
        description=(
            "批量提交（1-8 项）：同批认领的条目应合并为一次调用；每项含 item_id、claim_id、expected_revision、submission_id、objects、可选 notes。"
            "逐项隔离成功或失败并返回 error.code/message/fix/details；内容相同的 submission_id 重放返回首次成功响应，不产生重复修订；"
            "内容变更需重新预览并换新 submission_id。"
        ),
        structured_output=False,
    )
    async def submit_batch(requests: list[dict[str, Any]]) -> Any:
        return await _call(lambda: backend.submit_batch(requests))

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

    @mcp.prompt(name="annotate-next", description="首次标注的标准调用顺序（批量优先，单张回退）。")
    async def annotate_next() -> str:
        return (
            "读取 atlabel://guideline 与 atlabel://schema。对象 = 同一块装甲板的中央面板（1–4 号有数字；0/5/6 按结构）"
            " + 左右成对灯条；四角 = 两条灯条短边中点，顺序 lt→lb→rb→rt。"
            "多张优先 get_annotation_batch(strategy='auto', limit=2~4, max_images=16, max_bytes=6000000) 一次领取并取图："
            "逐项看返回的全图与分块（pending_images 未计入覆盖，用 view_regions_batch 补取；"
            "low_resolution_views 用 retry_max_side 补看）。对候选局部放大时只用达到小目标闸门所需的最小 max_side，"
            "不要为了读取 min_region 提前 preview。全部对象确定后，整组只调用一次 preview_batch（最终检查，可 include_image=true，组内全部条目放进同一个 requests）核对叠加、"
            "errors、warnings、can_submit；需要改对象就重新预览整组，最后整组只调用一次 submit_batch 提交（expected_revision=当前修订，"
            "submission_id=新的唯一值）。单张可用 claim_items→scan_plan→view_image→preview_annotation→submit_annotation。"
            "禁止跳过全图或分块，禁止提交与最近一次成功预览不一致的对象。"
        )

    @mcp.prompt(name="reannotate-rejected", description="二次审查（rework）的标准调用顺序。")
    async def reannotate_rejected() -> str:
        return (
            "读取 atlabel://guideline 与 atlabel://schema。多张 rework 优先 get_annotation_batch(strategy='rework', limit=2~4)；"
            "单张可用 claim_items(kind='rework', limit=1)；没有任务时停止。"
            "对每条 rework 任务：先读上次人工驳回记录 last_rejection 的 reason_code、sub_reasons 与 note，"
            "再从原图重新执行全图 → 全部分块 → 局部放大（不能只改旧修订的一个字段），也可用 get_annotation_batch 一次重新取图。"
            "只有 last_rejection.reason_code 为 IMAGE_UNUSABLE 且本 claim 重新看完全图和全部分块后才可 confirm_discard；"
            "否则 preview_batch/preview_annotation 后 submit_batch/submit_annotation；同批认领的整组条目合并为一次 preview_batch 与一次 submit_batch。"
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
