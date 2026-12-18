from __future__ import annotations

import base64
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from . import workflow
from .contracts import (
    COLOR_NAMES,
    COLOR_NAMES_ZH,
    CONTRACT_VERSION,
    CORNER_NAMES,
    DISCARD_REASONS,
    REVIEW_REASONS,
    VEHICLE_NAMES,
    VEHICLE_NAMES_ZH,
    ArmorInput,
)
from .errors import ERROR_CODES, AppError
from .project import Project, get_guideline
from .workflow import IMAGE_UNUSABLE_SUBREASONS


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ClaimRequest(StrictModel):
    kind: Literal["auto", "first", "rework"] = "auto"
    limit: int = 1
    lease_seconds: int | None = None
    actor: str | None = None
    model: str | None = None
    run_id: str | None = None


class ViewRequest(StrictModel):
    claim_id: str
    region: list[float] | None = None
    max_side: int | None = None
    grid: bool = False


class PreviewRequest(StrictModel):
    claim_id: str
    objects: list[dict[str, Any]] = Field(default_factory=list)
    include_image: bool = True


class SubmitRequest(StrictModel):
    claim_id: str
    expected_revision: int
    submission_id: str
    objects: list[dict[str, Any]] = Field(default_factory=list)
    notes: str | None = None


class DiscardRequest(StrictModel):
    claim_id: str
    reason_code: str
    note: str | None = None


class ReviewRequest(StrictModel):
    decision: Literal["accepted", "rejected"]
    reason_code: str | None = None
    sub_reasons: list[str] = Field(default_factory=list)
    note: str | None = None
    reviewer: str = "local"
    expected_revision: int | None = None


class BatchClaimRequest(StrictModel):
    strategy: Literal["auto", "first", "rework"] = "auto"
    limit: int = 1
    lease_seconds: int | None = None
    max_images: int = 16
    max_bytes: int = 6_000_000
    actor: str | None = None
    model: str | None = None
    run_id: str | None = None


class BatchViewRequest(StrictModel):
    requests: list[dict[str, Any]] = Field(min_length=1, max_length=12)
    max_bytes: int = 6_000_000


class BatchPreviewRequest(StrictModel):
    requests: list[dict[str, Any]] = Field(min_length=1, max_length=8)
    include_image: bool = True
    max_bytes: int = 6_000_000


class BatchSubmitRequest(StrictModel):
    requests: list[dict[str, Any]] = Field(min_length=1, max_length=8)


def _with_image(payload: dict[str, Any], image_bytes: bytes) -> dict[str, Any]:
    out = dict(payload)
    out["image_mime"] = "image/jpeg"
    out["image_base64"] = base64.b64encode(image_bytes).decode("ascii")
    return out


def _with_images(payload: dict[str, Any], images: list[bytes]) -> dict[str, Any]:
    out = dict(payload)
    out["image_mime"] = "image/jpeg"
    out["images_base64"] = [base64.b64encode(image).decode("ascii") for image in images]
    return out


def schema_payload() -> dict[str, Any]:
    return {
        "ok": True,
        "contract_version": CONTRACT_VERSION,
        "object_schema": ArmorInput.model_json_schema(),
        "object_example": {
            "color_id": 0,
            "vehicle_id": 5,
            "view_id": "optional-view-id-from-view_image",
            "corners": [
                {"x": 0.493350, "y": 0.345232, "v": 2},
                {"x": 0.493089, "y": 0.353181, "v": 2},
                {"x": 0.508384, "y": 0.353623, "v": 2},
                {"x": 0.508471, "y": 0.345461, "v": 2},
            ],
        },
        "colors": {str(k): {"name": COLOR_NAMES[k], "zh": COLOR_NAMES_ZH[k]} for k in COLOR_NAMES},
        "vehicles": {str(k): {"name": VEHICLE_NAMES[k], "zh": VEHICLE_NAMES_ZH[k]} for k in VEHICLE_NAMES},
        "corner_order": list(CORNER_NAMES),
        "corner_semantics": "四个角点为两条灯条短边中点：lt=左灯条上端短边中点，lb=左灯条下端，rb=右灯条下端，rt=右灯条上端；lt-rt/lb-rb 是横向长边。一个对象=同一块装甲板的中央面板（数字/图案，1-4 看数字，0/5/6 按结构）+ 左右成对灯条，不要把不同装甲板的灯条连在一起。",
        "review_reasons": list(REVIEW_REASONS),
        "image_unusable_sub_reasons": list(IMAGE_UNUSABLE_SUBREASONS),
        "discard_reasons": list(DISCARD_REASONS),
        "batch_limits": {
            "claim_items": 4, "view_regions": 12, "preview_items": 8, "submit_items": 8,
            "default_max_images": 16, "default_max_bytes": 6_000_000,
        },
        "error_codes": {code: {"message": msg, "http_status": http} for code, (msg, http) in ERROR_CODES.items()},
    }


def create_app(project: Project, *, mount_mcp: bool = True, web_dir: str | Path | None = None) -> FastAPI:
    mcp_server = None
    mcp_app = None
    if mount_mcp:
        from .mcp_server import LocalBackend, build_mcp_server

        mcp_server = build_mcp_server(LocalBackend(project))
        mcp_app = mcp_server.streamable_http_app()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if mcp_server is not None:
            async with mcp_server.session_manager.run():
                yield
        else:
            yield

    app = FastAPI(title="atlabel", version="0.1.0", lifespan=lifespan)
    app.state.project = project
    app.state.mcp_server = mcp_server

    @app.exception_handler(AppError)
    async def _app_error(_request: Request, exc: AppError):
        return JSONResponse(status_code=exc.status_code, content=exc.to_dict())

    @app.exception_handler(RequestValidationError)
    async def _validation_error(_request: Request, exc: RequestValidationError):
        err = AppError("INVALID_ARGUMENT", "request validation failed", {"errors": jsonable_encoder(exc.errors())})
        return JSONResponse(status_code=422, content=err.to_dict())

    @app.exception_handler(Exception)
    async def _unhandled_error(_request: Request, _exc: Exception):
        return JSONResponse(status_code=500, content=AppError("INTERNAL").to_dict())

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return {
            "ok": True,
            "service": "atlabel",
            "contract_version": CONTRACT_VERSION,
            "guideline_version": project.config.guideline_version,
        }

    @app.get("/api/status")
    def status() -> dict[str, Any]:
        return workflow.project_status(project)

    @app.get("/api/guideline")
    def guideline() -> dict[str, Any]:
        return {"ok": True, **get_guideline(project)}

    @app.get("/api/schema")
    def schema() -> dict[str, Any]:
        return schema_payload()

    @app.get("/api/items")
    def list_items(
        status: str | None = Query(None),
        limit: int = Query(50),
        offset: int = Query(0),
        flag: str | None = Query(None),
        source: str | None = Query(None),
        round: str | None = Query(None),
        has_warnings: bool | None = Query(None),
        is_empty: bool | None = Query(None),
    ) -> dict[str, Any]:
        return workflow.list_items(
            project, status=status, limit=limit, offset=offset, flag=flag, source=source,
            round_filter=round, has_warnings=has_warnings, is_empty=is_empty,
        )

    @app.get("/api/items/{item_id}")
    def item_detail(item_id: str) -> dict[str, Any]:
        return workflow.get_item(project, item_id)

    @app.get("/api/items/{item_id}/image")
    def item_image(item_id: str):
        conn = project.db()
        try:
            row = conn.execute("SELECT rel_path FROM items WHERE item_id = ?", (item_id,)).fetchone()
        finally:
            conn.close()
        if row is None:
            raise AppError("NOT_FOUND", f"item {item_id!r} not found")
        path = project.image_path(row["rel_path"])
        if not path.is_file():
            raise AppError("INTERNAL", f"canonical image file is missing for {item_id}")
        return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})

    @app.get("/api/items/{item_id}/scan-plan")
    def item_scan_plan(item_id: str) -> dict[str, Any]:
        return workflow.get_scan_plan(project, item_id)

    @app.post("/api/claims")
    def create_claims(req: ClaimRequest) -> dict[str, Any]:
        return workflow.claim_items(
            project, kind=req.kind, limit=req.limit, lease_seconds=req.lease_seconds,
            actor=req.actor, model=req.model, run_id=req.run_id,
        )

    @app.post("/api/items/{item_id}/views")
    def create_view(item_id: str, req: ViewRequest) -> dict[str, Any]:
        payload, image = workflow.view_image(
            project, item_id, req.claim_id, region=req.region, max_side=req.max_side, grid=req.grid
        )
        return _with_image(payload, image)

    @app.post("/api/items/{item_id}/preview")
    def create_preview(item_id: str, req: PreviewRequest) -> dict[str, Any]:
        payload, image = workflow.preview_annotation(
            project, item_id, req.claim_id, req.objects, include_image=req.include_image
        )
        return _with_image(payload, image) if image is not None else payload

    @app.post("/api/batches/claim")
    def create_annotation_batch(req: BatchClaimRequest) -> dict[str, Any]:
        payload, images = workflow.get_annotation_batch(
            project,
            strategy=req.strategy,
            limit=req.limit,
            lease_seconds=req.lease_seconds,
            max_images=req.max_images,
            max_bytes=req.max_bytes,
            actor=req.actor,
            model=req.model,
            run_id=req.run_id,
        )
        return _with_images(payload, images)

    @app.post("/api/batches/views")
    def create_view_batch(req: BatchViewRequest) -> dict[str, Any]:
        payload, images = workflow.view_regions_batch(project, req.requests, max_bytes=req.max_bytes)
        return _with_images(payload, images)

    @app.post("/api/batches/previews")
    def create_preview_batch(req: BatchPreviewRequest) -> dict[str, Any]:
        payload, images = workflow.preview_batch(
            project, req.requests, include_image=req.include_image, max_bytes=req.max_bytes
        )
        return _with_images(payload, images)

    @app.post("/api/batches/submits")
    def create_submit_batch(req: BatchSubmitRequest) -> dict[str, Any]:
        return workflow.submit_batch(project, req.requests)

    @app.post("/api/items/{item_id}/submit")
    def create_submission(item_id: str, req: SubmitRequest) -> dict[str, Any]:
        return workflow.submit_annotation(
            project, item_id, req.claim_id, req.expected_revision, req.submission_id, req.objects, notes=req.notes
        )

    @app.post("/api/items/{item_id}/discard")
    def create_discard(item_id: str, req: DiscardRequest) -> dict[str, Any]:
        return workflow.confirm_discard(project, item_id, req.claim_id, req.reason_code, note=req.note)

    @app.post("/api/items/{item_id}/reviews")
    def create_review(item_id: str, req: ReviewRequest) -> dict[str, Any]:
        return workflow.review_item(
            project, item_id, req.decision, reason_code=req.reason_code, sub_reasons=req.sub_reasons,
            note=req.note, reviewer=req.reviewer, expected_revision=req.expected_revision,
        )

    web_root = Path(web_dir) if web_dir is not None else Path(__file__).resolve().parents[2] / "web"
    if (web_root / "index.html").is_file():
        @app.get("/", include_in_schema=False)
        def index():
            return FileResponse(web_root / "index.html", media_type="text/html; charset=utf-8")

    if web_root.is_dir():
        app.mount("/static", StaticFiles(directory=str(web_root)), name="static")

    if mcp_app is not None:
        app.mount("/", mcp_app)
    return app
