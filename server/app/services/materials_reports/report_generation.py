"""On-demand deep-read report generation and restore."""

from __future__ import annotations

import datetime as dt
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ...config import Settings
from ...db import Database
from ...errors import CoScienceError
from ...ids import new_id
from ...llm.gateway import ModelGateway
from ...models import Artifact, Document, Evidence, Report
from ...observability import log
from ..datetimes import isoformat_utc
from ..evidence import AliasMap, clean_and_validate
from ..retrieval import candidates_for_document
from .artifacts import demote_current, discard_artifact_file, load_artifact_json, write_artifact
from .identity import normalize_focus, report_identity, report_key, sha
from .schema import report_shape_violations, validate_report_payload


def _error_payload(exc: BaseException) -> dict[str, Any]:
    """Keep failed-report diagnostics readable even for message-less errors."""
    code = exc.code if isinstance(exc, CoScienceError) else type(exc).__name__
    message = str(exc).strip() or code
    return {"error": code, "message": message[:500]}


async def generate_report(
    db: Database,
    gateway: ModelGateway,
    settings: Settings,
    *,
    project_id: str,
    document_id: str,
    focus: str = "",
) -> dict[str, Any]:
    normalized_focus = normalize_focus(focus)
    model_id = settings.llm_model
    with db.session() as session:
        document = session.get(Document, document_id)
        if document is None or document.project_id != project_id or document.deleted_at is not None:
            raise CoScienceError("NOT_FOUND", scope={"document_id": document_id})
        rows = candidates_for_document(session, project_id, document_id, limit=10)
        if not rows:
            raise CoScienceError("VALIDATION_FAILED", message="该论文尚未解析出可引用文本，无法生成报告。")
        alias_map = AliasMap()
        payload = {
            "document_id": document_id,
            "paper_no": document.paper_no,
            "title": document.title,
            "focus": normalized_focus,
            "evidence": [{"alias": alias_map.add(e.id), "page_index": e.page_index, "text": e.quote_raw} for e in rows],
        }
        evidence_digest = sha("\x1f".join(f"{e.id}:{e.quote_raw}:{e.page_index}" for e in rows))
        identity = report_identity(
            document_id=document_id,
            focus=normalized_focus,
            evidence_digest=evidence_digest,
            model_id=model_id,
        )

    # reuse: same document/focus/evidence/model/logic -> same report, no call.
    # Cached content still has to pass the current structural contract.
    with db.session() as session:
        cached = (
            session.execute(
                select(Artifact).where(
                    Artifact.project_id == project_id,
                    Artifact.kind == "report",
                    Artifact.key == report_key(document_id, normalized_focus),
                    Artifact.is_current.is_(True),
                )
            )
            .scalars()
            .first()
        )
        if cached is not None and cached.validity_key == identity:
            content = load_artifact_json(session, cached, project_id=project_id, kind="report")
            if content is not None and not report_shape_violations(content, document_id=document_id):
                report_rows = list(
                    session.execute(
                        select(Report)
                        .where(Report.artifact_id == cached.id, Report.status == "ready")
                        .order_by(Report.created_at.desc())
                    ).scalars()
                )
                report_row = next(
                    (row for row in report_rows if normalize_focus(row.focus) == normalized_focus),
                    None,
                )
                if report_row is not None:
                    return {
                        "report_id": report_row.id,
                        "artifact_id": cached.id,
                        "reused": True,
                        "content": content,
                        "provider_mode": (cached.metadata_json or {}).get("provider_mode"),
                        "violations": [],
                    }

    # a fresh generation gets a running row first so failures are diagnosable
    with db.session() as session:
        report = Report(
            id=new_id("rpt"),
            project_id=project_id,
            document_id=document_id,
            focus=normalized_focus,
            status="running",
            requested_by="user",
        )
        session.add(report)
        session.flush()
        report_id = report.id

    artifact_path: str | None = None
    committed = False
    try:
        raw = await gateway.complete_json(
            stage="report",
            payload=payload,
            alias_map=alias_map.as_dict(),
            project_id=project_id,
        )
        raw = validate_report_payload(raw, document_id=document_id)
        meta = raw.pop("_meta", {})
        if not isinstance(meta, dict):
            meta = {}
        with db.session() as session:
            evidence_rows = {
                e.id: e
                for e in session.execute(select(Evidence).where(Evidence.document_id == document_id)).scalars().all()
            }
            cleaned, report_result = clean_and_validate(
                raw,
                alias_map=alias_map,
                evidence_by_id=evidence_rows,
                project_id=project_id,
                allowed_document_ids={document_id},
            )
            if report_result.violations:
                # violations must be rejected BEFORE writing files or marking
                # ready; empty evidence references never pass as a report.
                raise CoScienceError(
                    "MODEL_SCHEMA_VIOLATION",
                    message="精读报告引用校验失败。",
                    detail={"violations": report_result.violations[:8]},
                    scope={"stage": "report", "document_id": document_id},
                )
            artifact_path, digest, name = write_artifact(settings, project_id, "report", cleaned)
            key = report_key(document_id, normalized_focus)
            demote_current(session, project_id, "report", key)
            artifact = Artifact(
                id=new_id("art"),
                project_id=project_id,
                kind="report",
                key=key,
                path=artifact_path,
                content_hash=digest,
                validity_key=identity,
                validated_at=dt.datetime.now(dt.UTC),
                is_current=True,
                metadata_json={
                    "file": name,
                    "provider_mode": meta.get("provider_mode"),
                    "focus": normalized_focus,
                },
            )
            session.add(artifact)
            session.flush()
            row = session.get(Report, report_id)
            row.status = "ready"
            row.artifact_id = artifact.id
            row.content_json = cleaned
            result = {
                "report_id": report_id,
                "artifact_id": artifact.id,
                "reused": False,
                "content": cleaned,
                "provider_mode": meta.get("provider_mode"),
                "violations": [],
            }
        committed = True
        return result
    except BaseException as exc:  # noqa: BLE001 - failures must never be swallowed
        # The final file is only valid together with its Artifact row; if the
        # commit rolled back, remove the file instead of leaving an orphan.
        if not committed:
            discard_artifact_file(artifact_path)
        # model/validation/write failures mark THIS report failed with a
        # diagnosable message; no running row is left behind and no ready
        # artifact is created. The original error is re-raised unchanged.
        try:
            with db.session() as session:
                row = session.get(Report, report_id)
                if row is not None and row.status == "running":
                    row.status = "failed"
                    row.error_json = _error_payload(exc)
        except Exception as metadata_error:
            # Best-effort: tasks recovery owns a running row that could not be
            # marked here, and the original failure must not be masked.
            try:
                log(
                    "report.failure_metadata_unavailable",
                    level="error",
                    report_id=report_id,
                    error=f"{type(metadata_error).__name__}: {metadata_error}"[:300],
                )
            except Exception:
                pass
        raise


def current_report(session: Session, document_id: str, focus: str = "", model_id: str = "") -> dict[str, Any]:
    """Restore the current ready report for this document+focus without a call.

    The stored identity must still match the CURRENT evidence content: a
    report over stale evidence is NOT_FOUND instead of being restored."""
    normalized_focus = normalize_focus(focus)
    document = session.get(Document, document_id)
    if document is None or document.deleted_at is not None:
        raise CoScienceError(
            "NOT_FOUND",
            message="文献不存在或已归档，无法读取精读报告。",
            scope={"document_id": document_id},
        )
    rows = list(
        session.execute(
            select(Report)
            .where(
                Report.document_id == document_id,
                Report.status == "ready",
            )
            .order_by(Report.created_at.desc())
        ).scalars()
    )
    row = next(
        (
            candidate
            for candidate in rows
            if candidate.artifact_id and normalize_focus(candidate.focus) == normalized_focus
        ),
        None,
    )
    if row is None:
        raise CoScienceError(
            "NOT_FOUND",
            message="尚未生成该焦点的精读报告；报告只在用户主动请求时生成。",
            scope={"document_id": document_id, "focus": normalized_focus},
        )
    artifact = session.get(Artifact, row.artifact_id)
    if artifact is None:
        raise CoScienceError("NOT_FOUND", message="精读报告产物缺失或已失效。", scope={"document_id": document_id})
    evidence = candidates_for_document(session, artifact.project_id, document_id, limit=10)
    evidence_digest = sha("\x1f".join(f"{e.id}:{e.quote_raw}:{e.page_index}" for e in evidence))
    expected = report_identity(
        document_id=document_id,
        focus=normalized_focus,
        evidence_digest=evidence_digest,
        model_id=model_id,
    )
    if artifact.validity_key != expected:
        raise CoScienceError(
            "NOT_FOUND",
            message="该焦点的精读报告基于旧版证据，请重新生成。",
            scope={"document_id": document_id, "focus": normalized_focus},
        )
    content = load_artifact_json(session, artifact, project_id=artifact.project_id, kind="report")
    if content is None or report_shape_violations(content, document_id=document_id):
        raise CoScienceError(
            "NOT_FOUND",
            message="精读报告产物缺失、已失效或结构不符合契约，请重新生成。",
            scope={"document_id": document_id},
        )
    return {
        "report_id": row.id,
        "document_id": row.document_id,
        "focus": normalized_focus,
        "status": row.status,
        "artifact_id": artifact.id,
        "reused": True,
        "content": content,
        "provider_mode": (artifact.metadata_json or {}).get("provider_mode"),
        "created_at": isoformat_utc(row.created_at),
    }
