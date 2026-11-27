"""Document import, lifecycle, progress and compatibility re-exports.

Parse persistence lives in ``documents_persist`` and library filters/read
payloads in ``documents_query``; the historical public imports stay here.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import pathlib
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import Settings
from ..errors import CoScienceError
from ..ids import new_id
from ..models import Document, DocumentVersion, MergeOperation, PaperCard, ParseRun, ReadingProgress, TaskStep
from .datetimes import as_utc
from .documents_persist import (
    _PERSIST_LOCK,
    _assert_inside,
    document_path,
    mark_parse_failed,
    parse_document,
    persist_parse,
)
from .documents_query import (
    EVIDENCE_STATES,
    PARSE_STATUSES,
    READING_STATUSES,
    _as_int,
    document_detail,
    get_progress,
    list_documents,
    list_documents_filtered,
    merge_preview,
    page_payload,
    put_progress,
)

MAX_PDF_BYTES = 80 * 1024 * 1024
_FAILED_QUALITIES = {"corrupted", "encrypted"}
_PAPER_NO_CACHE: dict[str, int] = {}


def _latest_task_parse_failed(session: Session, document_id: str) -> bool:
    """Whether the newest parse step failed after the newest successful run.

    The task runner records parse failures on ``task_steps`` rather than
    ``parse_runs``; without this check a failed reprocess would be hidden by an
    older successful parse when the document is restored.
    """
    latest_step = session.execute(
        select(TaskStep)
        .where(TaskStep.document_id == document_id, TaskStep.stage == "parse")
        .order_by(TaskStep.finished_at.desc(), TaskStep.id.desc())
        .limit(1)
    ).scalars().first()
    if latest_step is None or latest_step.state != "failed":
        return False
    latest_run = session.execute(
        select(ParseRun)
        .where(ParseRun.document_id == document_id, ParseRun.status == "succeeded")
        .order_by(ParseRun.finished_at.desc(), ParseRun.id.desc())
        .limit(1)
    ).scalars().first()
    if latest_run is None:
        return True
    step_finished = as_utc(latest_step.finished_at)
    run_finished = as_utc(latest_run.finished_at)
    return step_finished is not None and (run_finished is None or step_finished > run_finished)


def _restored_status(session: Session, document: Document) -> str:
    """Status to show after restoring a soft-deleted document.

    The last parse outcome wins over older artifacts: a failed parse must not
    be reported as ``parsed``/``analyzed`` just because an earlier successful
    run or card still exists. Successful parses keep their recorded quality,
    which also covers ``parsed_degraded``.
    """
    if document.status == "failed" or document.quality in _FAILED_QUALITIES:
        return "failed"
    if _latest_task_parse_failed(session, document.id):
        return "failed"
    has_card = session.execute(
        select(PaperCard.id).where(PaperCard.document_id == document.id, PaperCard.is_current.is_(True)).limit(1)
    ).first()
    latest_run = session.execute(
        select(ParseRun)
        .where(ParseRun.document_id == document.id, ParseRun.status == "succeeded")
        .order_by(ParseRun.started_at.desc(), ParseRun.id.desc())
        .limit(1)
    ).scalars().first()
    if has_card is not None:
        return "analyzed"
    if latest_run is None:
        return "imported"
    return "parsed" if document.quality in ("good", "partial") else "parsed_degraded"


__all__ = [
    "EVIDENCE_STATES",
    "MAX_PDF_BYTES",
    "PARSE_STATUSES",
    "READING_STATUSES",
    "_PERSIST_LOCK",
    "_as_int",
    "_assert_inside",
    "_next_paper_no",
    "_quick_metadata",
    "document_detail",
    "document_path",
    "get_progress",
    "import_bytes",
    "list_documents",
    "list_documents_filtered",
    "mark_parse_failed",
    "merge_preview",
    "page_payload",
    "parse_document",
    "persist_parse",
    "put_progress",
    "soft_delete",
]


def import_bytes(session: Session, settings: Settings, project_id: str, filename: str, content: bytes) -> dict[str, Any]:
    if not filename.lower().endswith(".pdf"):
        raise CoScienceError("UNSUPPORTED_MEDIA_TYPE", scope={"filename": filename})
    if not content.startswith(b"%PDF"):
        raise CoScienceError("PDF_CORRUPTED", message="文件不是有效的 PDF（缺少 %PDF 头）。", scope={"filename": filename})
    if len(content) > MAX_PDF_BYTES:
        raise CoScienceError("PAYLOAD_TOO_LARGE", detail={"size": len(content)})

    digest = hashlib.sha256(content).hexdigest()
    existing = session.execute(
        select(Document).where(
            Document.project_id == project_id,
            Document.file_sha256 == digest,
            Document.deleted_at.is_(None),
        )
    ).scalars().first()
    if existing:
        return {
            "filename": filename,
            "status": "duplicate",
            "sha256": digest,
            "document_id": existing.id,
            "paper_no": existing.paper_no,
            "message": f"与已导入的 {existing.paper_no} 完全相同，已跳过重复文件。",
        }

    project_dir = settings.projects_dir / project_id
    files_dir = project_dir / "files"
    files_dir.mkdir(parents=True, exist_ok=True)
    stored = files_dir / f"{digest}.pdf"
    stored.write_bytes(content)
    _assert_inside(stored, project_dir)

    metadata = _quick_metadata(stored)
    paper_no = _next_paper_no(session, project_id)
    document = Document(
        id=new_id("doc"),
        project_id=project_id,
        work_id=digest[:16],
        paper_no=paper_no,
        title=metadata["title"] or pathlib.Path(filename).stem,
        authors_json=metadata["authors"],
        year=metadata["year"],
        doi=metadata["doi"],
        file_sha256=digest,
        file_size=len(content),
        stored_path=str(stored),
        page_count=metadata["page_count"],
        status="imported",
        quality="unknown",
    )
    session.add(document)
    session.flush()
    session.add(
        DocumentVersion(
            id=new_id("dv"),
            document_id=document.id,
            file_sha256=digest,
            stored_path=str(stored),
            version_kind="published",
            is_current=True,
        )
    )
    session.add(
        ReadingProgress(document_id=document.id, project_id=project_id, last_page_index=0, max_page_read=0, status="unread")
    )
    return {
        "filename": filename,
        "status": "imported",
        "sha256": digest,
        "document_id": document.id,
        "paper_no": paper_no,
        "title": document.title,
        "page_count": document.page_count,
    }


def _quick_metadata(path: pathlib.Path) -> dict[str, Any]:
    try:
        from pypdf import PdfReader

        reader = PdfReader(str(path))
        if reader.is_encrypted:
            raise CoScienceError("PDF_ENCRYPTED")
        meta = reader.metadata or {}
        title = str(meta.get("/Title") or "").strip()
        author = str(meta.get("/Author") or "").strip()
        authors = [a.strip() for a in author.replace(";", ",").split(",") if a.strip()]
        year = None
        for key in ("/CreationDate", "/ModDate"):
            raw = str(meta.get(key) or "")
            digits = "".join(ch for ch in raw if ch.isdigit())
            if len(digits) >= 4:
                year = int(digits[:4])
                break
        return {"title": title, "authors": authors, "year": year, "doi": None, "page_count": len(reader.pages)}
    except CoScienceError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise CoScienceError("PDF_CORRUPTED", detail={"reason": str(exc)[:120]}) from exc


def _next_paper_no(session: Session, project_id: str) -> str:
    """Allocate the next display number under the shared persistence lock.

    The caller commits after ``import_bytes`` returns, so a database max query
    alone would let concurrent sessions choose the same number. The process
    counter bridges that uncommitted window; a rolled back import only leaves a
    harmless gap in a display-only identifier.
    """
    with _PERSIST_LOCK:
        existing = session.execute(select(Document.paper_no).where(Document.project_id == project_id)).scalars().all()
        numbers = [int(no[1:]) for no in existing if no and no.startswith("P") and no[1:].isdigit()]
        next_number = max(max(numbers, default=0), _PAPER_NO_CACHE.get(project_id, 0)) + 1
        _PAPER_NO_CACHE[project_id] = next_number
    return f"P{next_number}"


def _restore_would_reverse_merge(session: Session, document: Document) -> bool:
    """Whether a restore would un-archive a document still held by an active merge.

    A merge archives the source itself. Restoring that archive silently breaks
    the merge snapshot, so it must go through undo. A source the user archived
    again *after* the merge carries a newer deletion and restoring that later
    deletion is the user's own action, so it stays allowed.
    """
    if document.merged_into is None or document.deleted_at is None:
        return False
    deleted_at = as_utc(document.deleted_at)
    if deleted_at is None:
        return False
    operations = session.execute(
        select(MergeOperation).where(
            MergeOperation.project_id == document.project_id,
            MergeOperation.undone_at.is_(None),
        )
    ).scalars().all()
    snapshots = [
        (operation.undo_json or {}).get("documents", {}).get(document.id)
        for operation in operations
    ]
    snapshots = [snapshot for snapshot in snapshots if snapshot]
    if not snapshots:
        return True
    return any(snapshot.get("merged_at") == deleted_at.isoformat() for snapshot in snapshots)


def soft_delete(session: Session, document_id: str, deleted: bool = True) -> dict[str, Any]:
    document = session.get(Document, document_id)
    if document is None:
        raise CoScienceError("NOT_FOUND", scope={"document_id": document_id})
    if not deleted and _restore_would_reverse_merge(session, document):
        raise CoScienceError(
            "CONFLICT",
            message="该文献已被合并到其他版本，恢复会破坏合并快照；请通过撤销合并恢复。",
            scope={"document_id": document_id, "merged_into": document.merged_into},
        )
    document.deleted_at = dt.datetime.now(dt.UTC) if deleted else None
    if deleted:
        document.status = "deleted"
    elif document.status == "deleted":
        document.status = _restored_status(session, document)
    return {"id": document.id, "deleted": deleted, "status": document.status}




