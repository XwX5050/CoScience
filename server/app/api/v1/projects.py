"""Project, import, analysis and matrix routes."""

from __future__ import annotations

import hashlib
import json
import pathlib
from typing import Any

from fastapi import APIRouter, File, Header, Request, UploadFile
from fastapi.responses import JSONResponse
from sqlalchemy import select

from ...errors import CoScienceError
from ...ids import new_id
from ...models import Document, IdempotencyKey, Matrix, MatrixCell, PaperCard, Revision, Tag, Template
from ...services import documents as documents_service
from ...services import import_restore, views
from ...services import projects as projects_service
from .common import (
    MAX_DEADLINE_SECONDS,
    acceptance_mapping,
    db_for,
    faults_mapping,
    optional_int,
    optional_string,
    settings_for,
    string_list,
    task_payload,
    trace_id_for,
)

router = APIRouter()


@router.post("/projects", status_code=201)
async def create_project(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
    with db_for(request).session() as session:
        project = projects_service.create_project(
            session,
            name=payload.get("name", ""),
            research_direction=payload.get("research_direction", ""),
            research_question=payload.get("research_question", ""),
            purpose=payload.get("purpose", ""),
        )
        return projects_service.project_payload(project)


@router.post("/projects/restore")
async def restore_project_archive(request: Request) -> JSONResponse:
    """Restore a version-2 project archive in one all-or-nothing transaction."""
    raw = await _read_limited_archive_body(request, import_restore.MAX_ARCHIVE_BYTES)
    payload = import_restore.parse_archive(raw)
    with db_for(request).session() as session:
        result = import_restore.restore_archive(session, settings_for(request), payload)
    return JSONResponse(status_code=200 if result.get("status") == "duplicate" else 201, content=result)


async def _read_limited_archive_body(request: Request, limit: int) -> bytes:
    """Read at most ``limit`` bytes; never buffer an arbitrary archive body."""
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            declared_size = int(declared)
        except ValueError as exc:
            raise CoScienceError("VALIDATION_FAILED", message="Content-Length 不是合法整数。") from exc
        if declared_size < 0:
            raise CoScienceError("VALIDATION_FAILED", message="Content-Length 不能为负数。")
        if declared_size > limit:
            raise CoScienceError(
                "PAYLOAD_TOO_LARGE",
                message="项目归档超过接收上限，已拒绝。",
                detail={"size": declared_size, "max_bytes": limit},
            )
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            raise CoScienceError(
                "PAYLOAD_TOO_LARGE",
                message="项目归档超过接收上限，已拒绝。",
                detail={"max_bytes": limit},
            )
        chunks.append(chunk)
    return b"".join(chunks)


@router.get("/projects")
async def list_projects(request: Request) -> dict[str, Any]:
    with db_for(request).session() as session:
        return {"items": [projects_service.project_payload(p) for p in projects_service.list_projects(session)]}


@router.get("/projects/{project_id}")
async def get_project(request: Request, project_id: str) -> dict[str, Any]:
    with db_for(request).session() as session:
        project = projects_service.get_project(session, project_id)
        documents = documents_service.list_documents(session, project_id)
        matrix = session.execute(
            select(Matrix).where(Matrix.project_id == project_id, Matrix.is_current.is_(True))
        ).scalars().first()
        return {
            **projects_service.project_payload(project),
            "documents": documents,
            "matrix": {"id": matrix.id, "status": matrix.status, "artifact_version": matrix.artifact_version} if matrix else None,
        }


@router.patch("/projects/{project_id}")
async def patch_project(request: Request, project_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    reason = optional_string(payload.get("reason"), "reason")
    with db_for(request).session() as session:
        result = projects_service.update_project(session, project_id, payload)
        if result.get("previous"):
            session.add(
                Revision(
                    id=new_id("rev"),
                    project_id=project_id,
                    entity_type="project",
                    entity_id=project_id,
                    actor="user",
                    previous_json=result["previous"],
                    next_json={k: getattr(projects_service.get_project(session, project_id), k) for k in result["changed"]},
                    reason=reason or "用户修改研究方向",
                )
            )
        return result


@router.post("/projects/{project_id}/imports")
async def import_documents(request: Request, project_id: str, files: list[UploadFile] = File(...)) -> dict[str, Any]:
    results: list[dict[str, Any]] = []
    db = db_for(request)
    trace_id = trace_id_for(request)
    with db.session() as session:
        projects_service.get_project(session, project_id)
    for upload in files:
        content = await upload.read()
        try:
            with db.session() as session:
                result = documents_service.import_bytes(session, settings_for(request), project_id, upload.filename or "upload.pdf", content)
            results.append(result)
        except CoScienceError as exc:
            results.append(
                {
                    "filename": upload.filename,
                    "status": "failed",
                    "error": exc.to_problem(trace_id),
                }
            )
    return {"project_id": project_id, "files": results, "imported": sum(1 for r in results if r["status"] == "imported")}


@router.post("/projects/{project_id}/imports/paths")
async def import_documents_from_paths(request: Request, project_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Desktop-native multi-select import.

    The Tauri shell's native open dialog returns absolute paths; the sidecar
    reads them directly (same machine) so large PDFs never round-trip through
    the WebView as multipart uploads. Validation reuses import_bytes.
    """
    raw_paths = payload.get("paths")
    if not isinstance(raw_paths, list) or not raw_paths:
        raise CoScienceError("VALIDATION_FAILED", message="未提供要导入的 PDF 路径。")
    results: list[dict[str, Any]] = []
    db = db_for(request)
    trace_id = trace_id_for(request)
    with db.session() as session:
        projects_service.get_project(session, project_id)
    for raw in raw_paths:
        path = pathlib.Path(str(raw))
        filename = path.name or "upload.pdf"
        try:
            if not path.is_file():
                raise CoScienceError("NOT_FOUND", message=f"文件不存在或不可读：{filename}", scope={"filename": filename})
            content = path.read_bytes()
            with db.session() as session:
                result = documents_service.import_bytes(session, settings_for(request), project_id, filename, content)
            results.append(result)
        except CoScienceError as exc:
            results.append({"filename": filename, "status": "failed", "error": exc.to_problem(trace_id)})
        except OSError:
            error = CoScienceError("NOT_FOUND", message=f"无法读取文件：{filename}", scope={"filename": filename})
            results.append({"filename": filename, "status": "failed", "error": error.to_problem(trace_id)})
    return {"project_id": project_id, "files": results, "imported": sum(1 for r in results if r["status"] == "imported")}


@router.get("/projects/{project_id}/documents")
async def list_documents(
    request: Request,
    project_id: str,
    include_deleted: bool = False,
    title: str | None = None,
    query: str | None = None,
    author: str | None = None,
    year_from: str | None = None,
    year_to: str | None = None,
    tag: str | None = None,
    tag_id: str | None = None,
    reading_status: str | None = None,
    parse_status: str | None = None,
    has_annotation: str | None = None,
    has_annotations: str | None = None,
    evidence_state: str | None = None,
) -> dict[str, Any]:
    # strict validation BEFORE the service so illegal values return readable
    # 422 errors instead of being silently ignored
    def _parse_year(value: str | None, label: str) -> int | None:
        if value in (None, ""):
            return None
        try:
            parsed = int(str(value).strip())
        except ValueError:
            raise CoScienceError("VALIDATION_FAILED", message=f"{label} 必须是整数年份。") from None
        if parsed < 1400 or parsed > 2200:
            raise CoScienceError("VALIDATION_FAILED", message=f"{label} 超出合法年份范围。")
        return parsed

    year_from_value = _parse_year(year_from, "year_from")
    year_to_value = _parse_year(year_to, "year_to")
    annotation_flag: bool | None = None
    annotation_input = has_annotation if has_annotation not in (None, "") else has_annotations
    if annotation_input not in (None, ""):
        if annotation_input not in ("true", "false"):
            raise CoScienceError("VALIDATION_FAILED", message="has_annotation 仅支持 true/false。")
        annotation_flag = annotation_input == "true"
    if year_from_value is not None and year_to_value is not None and year_from_value > year_to_value:
        raise CoScienceError("VALIDATION_FAILED", message="年份区间非法：起始大于结束。")

    with db_for(request).session() as session:
        tag_name = tag
        if tag_id:
            tag_row = session.get(Tag, tag_id)
            if tag_row is None or tag_row.project_id != project_id:
                return {"items": [], "total": 0}
            tag_name = tag_row.name
        items = documents_service.list_documents_filtered(
            session,
            project_id,
            title=title,
            query=query,
            author=author,
            year_from=year_from_value,
            year_to=year_to_value,
            tag=tag_name,
            reading_status=reading_status,
            parse_status=parse_status,
            has_annotation=annotation_flag,
            evidence_state=evidence_state,
            include_deleted=include_deleted,
        )
        return {"items": items, "total": len(items)}


@router.post("/projects/{project_id}/analyze", status_code=202)
async def analyze(
    request: Request,
    project_id: str,
    payload: dict[str, Any],
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> JSONResponse:
    db = db_for(request)
    with db.session() as session:
        projects_service.get_project(session, project_id)
    template_id = payload.get("template_id")
    if template_id not in (None, "") and not isinstance(template_id, str):
        raise CoScienceError("VALIDATION_FAILED", message="template_id 必须是字符串。")
    body = {
        "project_id": project_id,
        "document_ids": string_list(payload.get("document_ids"), "document_ids"),
        "template_id": template_id,
        "deadline_seconds": optional_int(
            payload.get("deadline_seconds"),
            "deadline_seconds",
            minimum=-1,
            maximum=MAX_DEADLINE_SECONDS,
        ),
        "faults": faults_mapping(payload.get("faults"), "faults"),
        "acceptance": acceptance_mapping(payload.get("acceptance"), "acceptance"),
    }
    request_hash = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
    if idempotency_key:
        with db.session() as session:
            existing = session.get(IdempotencyKey, f"local:{idempotency_key}")
            if existing is not None:
                if existing.request_hash == request_hash:
                    return JSONResponse(status_code=202, content=existing.response_json)
                raise CoScienceError(
                    "CONFLICT",
                    message="Idempotency-Key 已用于不同的请求内容，已拒绝重复提交。",
                    scope={"idempotency_key": idempotency_key},
                )
    with db.session() as session:
        document_ids = body["document_ids"]
        if not document_ids:
            document_ids = list(
                session.execute(
                    select(Document.id).where(Document.project_id == project_id, Document.deleted_at.is_(None)).order_by(Document.paper_no)
                ).scalars()
            )
        if body["template_id"]:
            template = session.get(Template, body["template_id"])
            if template is None or template.project_id != project_id:
                raise CoScienceError(
                    "VALIDATION_FAILED",
                    message="模板不存在或不属于当前项目。",
                    scope={"template_id": body["template_id"], "project_id": project_id},
                )
        task = request.app.state.runner.enqueue(
            project_id=project_id,
            kind="literature_review",
            scope={
                "document_ids": document_ids,
                "template_id": body["template_id"],
                "faults": body["faults"],
                "acceptance": body["acceptance"],
            },
            deadline_seconds=body["deadline_seconds"],
        )
        response = task_payload(task)
        if idempotency_key:
            session.add(
                IdempotencyKey(key=f"local:{idempotency_key}", actor="local", request_hash=request_hash, response_json=response)
            )
    return JSONResponse(status_code=202, content=response)


@router.post("/projects/{project_id}/matrix", status_code=202)
async def regenerate_matrix(request: Request, project_id: str, payload: dict[str, Any] | None = None) -> JSONResponse:
    payload = payload or {}
    requested_document_ids = string_list(payload.get("document_ids"), "document_ids")
    faults = faults_mapping(payload.get("faults"), "faults")
    template_id = payload.get("template_id")
    with db_for(request).session() as session:
        projects_service.get_project(session, project_id)
        if template_id not in (None, "") and not isinstance(template_id, str):
            raise CoScienceError("VALIDATION_FAILED", message="template_id 必须是字符串。")
        document_ids = requested_document_ids or list(
            session.execute(
                select(Document.id)
                .where(
                    Document.project_id == project_id,
                    Document.deleted_at.is_(None),
                )
                .order_by(Document.paper_no)
            ).scalars()
        )
        if template_id:
            template = session.get(Template, template_id)
            if template is None or template.project_id != project_id:
                raise CoScienceError(
                    "VALIDATION_FAILED",
                    message="模板不存在或不属于当前项目。",
                    scope={"template_id": template_id, "project_id": project_id},
                )
        task_kind = "matrix"
        if len(document_ids) >= 2:
            existing_card_docs = set(
                session.execute(
                    select(PaperCard.document_id).where(
                        PaperCard.project_id == project_id,
                        PaperCard.document_id.in_(document_ids),
                        PaperCard.is_current.is_(True),
                    )
                ).scalars()
            )
            if len(existing_card_docs) < len(set(document_ids)):
                task_kind = "literature_review"
    task = request.app.state.runner.enqueue(
        project_id=project_id,
        kind=task_kind,
        scope={"document_ids": document_ids, "template_id": template_id, "faults": faults},
    )
    return JSONResponse(status_code=202, content=task_payload(task))


@router.get("/matrices/{matrix_id}")
async def get_matrix(request: Request, matrix_id: str) -> dict[str, Any]:
    with db_for(request).session() as session:
        return views.matrix_view(session, matrix_id)


@router.post("/matrix-cells/{cell_id}/verify")
async def verify_cell(request: Request, cell_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    review_state = payload.get("review_state", "verified")
    if not isinstance(review_state, str):
        raise CoScienceError("VALIDATION_FAILED", message="review_state 必须是字符串。")
    text = payload.get("text")
    if text is not None and not isinstance(text, str):
        raise CoScienceError("VALIDATION_FAILED", message="text 必须是字符串。")
    reason = optional_string(payload.get("reason"), "reason")
    with db_for(request).session() as session:
        cell = session.get(MatrixCell, cell_id)
        if cell is None:
            raise CoScienceError("NOT_FOUND", scope={"cell_id": cell_id})
        previous = {"review_state": cell.review_state, "text": cell.text, "stance": cell.stance}
        cell.review_state = review_state
        if text is not None:
            cell.text = text
        session.add(
            Revision(
                id=new_id("rev"),
                project_id=cell.project_id,
                entity_type="matrix_cell",
                entity_id=cell.id,
                actor="user",
                previous_json=previous,
                next_json={"review_state": cell.review_state, "text": cell.text, "stance": cell.stance},
                reason=reason or "人工核验矩阵单元格",
            )
        )
        return {"id": cell.id, "review_state": cell.review_state, "text": cell.text}
