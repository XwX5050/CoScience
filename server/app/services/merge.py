"""Document version merge with one-transaction reversible snapshots.

Policy (round 12):
- Candidate detection is EXPLICIT: exact DOI match or exact file SHA-256
  match. Title similarity never creates a candidate.
- Validation failures are explicit errors; nothing is silently skipped.
- User-linked rows (reading progress, source-independent annotations,
  questions, document tags) migrate to the master version. Evidence-linked
  annotations stay on their actual source version. Every change is recorded
  in a snapshot so undo can revert exactly those changes.
- Original provenance rows (evidence, claims, matrix cells, difference sides,
  message evidence links) are NEVER re-pointed across documents: the quote of
  another version is not the master's text. The affected matrix is marked
  stale ("needs rebuild"); the user reruns explicitly, no model budget is
  spent automatically.
- Undo reverts only what this operation changed. If a later independent
  change touched the same rows, undo aborts with CONFLICT before mutating
  anything. Repeat undo is an explicit conflict.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..errors import CoScienceError
from ..ids import new_id
from ..models import (
    Annotation,
    Document,
    DocumentTag,
    Matrix,
    MergeOperation,
    Question,
    ReadingProgress,
)


def _paper_no_order(paper_no: str | None) -> tuple[int, int, str]:
    """Numeric display order: P2 sorts before P10 and P12."""
    value = paper_no or ""
    digits = value[1:] if value.startswith("P") else ""
    if digits.isdigit():
        return (0, int(digits), "")
    return (1, 0, value)


def merge_preview(session: Session, project_id: str) -> list[dict[str, Any]]:
    """Duplicate candidates with explicit, checkable reasons."""
    documents = list(
        session.execute(
            select(Document).where(Document.project_id == project_id, Document.deleted_at.is_(None))
        ).scalars()
    )
    documents.sort(key=lambda document: _paper_no_order(document.paper_no))
    by_doi: dict[str, list[Document]] = {}
    by_hash: dict[str, list[Document]] = {}
    for document in documents:
        if document.doi:
            by_doi.setdefault(document.doi, []).append(document)
        if document.file_sha256:
            by_hash.setdefault(document.file_sha256, []).append(document)
    groups: list[dict[str, Any]] = []
    for doi, docs in sorted(by_doi.items()):
        if len(docs) > 1:
            groups.append(
                {
                    "key": f"doi:{doi}",
                    "reason": f"DOI 相同（{doi}）",
                    "basis": "doi",
                    "documents": [_document_summary(doc) for doc in docs],
                }
            )
    for digest, docs in sorted(by_hash.items()):
        if len(docs) > 1:
            # the same file may already be grouped by DOI; keep both reasons visible
            groups.append(
                {
                    "key": f"sha256:{digest[:16]}",
                    "reason": f"文件 SHA-256 相同（{digest[:16]}…）",
                    "basis": "file_sha256",
                    "documents": [_document_summary(doc) for doc in docs],
                }
            )
    return groups


def _require_document_id(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CoScienceError("VALIDATION_FAILED", message=f"{field}必须是非空字符串。")
    return value


def _require_document_id_list(value: Any, field: str) -> list[str]:
    if not isinstance(value, (list, tuple)):
        raise CoScienceError("VALIDATION_FAILED", message=f"{field}必须是字符串数组。")
    identifiers: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise CoScienceError("VALIDATION_FAILED", message=f"{field}必须是非空字符串数组。")
        identifiers.append(item)
    return identifiers


def _document_summary(document: Document) -> dict[str, Any]:
    return {
        "id": document.id,
        "paper_no": document.paper_no,
        "title": document.title,
        "year": document.year,
        "file_sha256": document.file_sha256,
        "doi": document.doi,
    }


def _require_document(session: Session, document_id: str, *, project_id: str, label: str) -> Document:
    document = session.get(Document, document_id)
    if document is None:
        raise CoScienceError("NOT_FOUND", message=f"{label}文献不存在。", scope={"document_id": document_id})
    if document.project_id != project_id:
        raise CoScienceError(
            "VALIDATION_FAILED",
            message=f"{label}文献不属于当前项目。",
            scope={"document_id": document_id, "project_id": project_id},
        )
    if document.deleted_at is not None:
        raise CoScienceError(
            "VALIDATION_FAILED",
            message=f"{label}文献已被删除或合并。",
            scope={"document_id": document_id},
        )
    return document


def _progress_state(progress: ReadingProgress | None) -> dict[str, Any] | None:
    if progress is None:
        return None
    return {
        "last_page_index": progress.last_page_index,
        "max_page_read": progress.max_page_read,
        "status": progress.status,
        "last_reviewed_at": progress.last_reviewed_at.isoformat() if progress.last_reviewed_at else None,
    }


def _parse_optional_datetime(raw: str | None) -> dt.datetime | None:
    return dt.datetime.fromisoformat(raw) if raw else None


def _as_utc(value: dt.datetime | None) -> dt.datetime:
    if value is None:
        return dt.datetime.min.replace(tzinfo=dt.UTC)
    return value.replace(tzinfo=dt.UTC) if value.tzinfo is None else value.astimezone(dt.UTC)


def _reviewed_at_utc(state: dict[str, Any]) -> dt.datetime:
    raw = state.get("last_reviewed_at")
    if not raw:
        return dt.datetime.min.replace(tzinfo=dt.UTC)
    return _as_utc(dt.datetime.fromisoformat(raw))


def _progress_states_match(current: dict[str, Any] | None, expected: dict[str, Any] | None) -> bool:
    """Compare progress instants, not their aware/naive string representation.

    SQLite hands back naive datetimes while a snapshot may keep an aware UTC
    timestamp for the same instant; normalising both to aware UTC avoids a
    false conflict on a perfectly clean undo.
    """
    if current is None or expected is None:
        return current is None and expected is None
    return (
        current.get("last_page_index") == expected.get("last_page_index")
        and current.get("max_page_read") == expected.get("max_page_read")
        and current.get("status") == expected.get("status")
        and _reviewed_at_utc(current) == _reviewed_at_utc(expected)
    )


def _progress_rank(state: dict[str, Any]) -> tuple[int, dt.datetime, int]:
    """Authoritative progress: furthest page, then latest review, then most read."""
    return (state["last_page_index"], _reviewed_at_utc(state), state["max_page_read"])


def _merge_progress_rows(
    session: Session,
    project_id: str,
    master: Document,
    merged_documents: list[Document],
    snapshot: dict[str, Any],
) -> None:
    """Fold every version's reading progress into the master deterministically.

    The furthest page wins; ties go to the later review, then the larger
    max_page_read, then the stable input order (master first, then request
    order). max_page_read itself is always the maximum across all versions.
    """
    master_progress = session.get(ReadingProgress, master.id)
    master_state = _progress_state(master_progress)
    snapshot["reading_progress"][master.id] = master_state
    rows: list[tuple[ReadingProgress, dict[str, Any]]] = []
    if master_progress is not None and master_state is not None:
        rows.append((master_progress, master_state))
    merged_progress: list[ReadingProgress] = []
    for document in merged_documents:
        progress = session.get(ReadingProgress, document.id)
        state = _progress_state(progress)
        snapshot["reading_progress"][document.id] = state
        if progress is not None and state is not None:
            rows.append((progress, state))
            merged_progress.append(progress)
    if rows:
        winner, _ = max(rows, key=lambda row: _progress_rank(row[1]))
        last_page_index = max(state["last_page_index"] for _, state in rows)
        max_page_read = max(state["max_page_read"] for _, state in rows)
        if master_progress is None:
            master_progress = ReadingProgress(
                document_id=master.id,
                project_id=project_id,
                last_page_index=last_page_index,
                max_page_read=max_page_read,
                status=winner.status,
                last_reviewed_at=winner.last_reviewed_at,
            )
            session.add(master_progress)
        else:
            master_progress.last_page_index = last_page_index
            master_progress.max_page_read = max_page_read
            master_progress.status = winner.status
            master_progress.last_reviewed_at = winner.last_reviewed_at
    for progress in merged_progress:
        session.delete(progress)
    snapshot["reading_progress_after"] = {document.id: None for document in merged_documents}
    snapshot["reading_progress_after"][master.id] = _progress_state(master_progress)


def _restore_progress_row(
    session: Session, project_id: str, document_id: str, before: dict[str, Any] | None
) -> None:
    existing = session.get(ReadingProgress, document_id)
    if before is None:
        if existing is not None:
            session.delete(existing)
        return
    values = {
        "last_page_index": before["last_page_index"],
        "max_page_read": before["max_page_read"],
        "status": before["status"],
        "last_reviewed_at": _parse_optional_datetime(before.get("last_reviewed_at")),
    }
    if existing is None:
        session.add(ReadingProgress(document_id=document_id, project_id=project_id, **values))
        return
    for field, value in values.items():
        setattr(existing, field, value)


def _ensure_matrix_undo_safe(session: Session, project_id: str, snapshot: dict[str, Any]) -> None:
    """A rebuilt or hand-edited matrix is newer user data; never overwrite it."""
    snapshot_ids = set(snapshot.get("matrix", {}))
    for matrix_id in snapshot_ids:
        matrix = session.get(Matrix, matrix_id)
        if matrix is None:
            raise CoScienceError(
                "CONFLICT",
                message="矩阵在合并后被删除，无法自动撤销。",
                scope={"matrix_id": matrix_id},
            )
        if matrix.status != "stale" or matrix.is_current is not True:
            raise CoScienceError(
                "CONFLICT",
                message="矩阵在合并后已重建或被单独修改，撤销合并不会覆盖新的矩阵结果；请先确认当前矩阵。",
                scope={"matrix_id": matrix_id, "current_status": matrix.status, "current_is_current": matrix.is_current},
            )
    if not snapshot_ids:
        # The merge had no current matrix, so it marked nothing stale. A
        # current matrix appearing afterwards is newer user data (usually a
        # rebuild); undoing now would leave a complete matrix that is missing
        # the restored paper, so follow the same conflict policy as a rebuild.
        current_matrix_id = session.execute(
            select(Matrix.id)
            .where(Matrix.project_id == project_id, Matrix.is_current.is_(True))
            .order_by(Matrix.artifact_version.desc(), Matrix.id.desc())
            .limit(1)
        ).scalars().first()
        if current_matrix_id is not None:
            raise CoScienceError(
                "CONFLICT",
                message="矩阵在合并后已重建或被单独修改，撤销合并不会覆盖新的矩阵结果；请先确认当前矩阵。",
                scope={"matrix_id": current_matrix_id},
            )
        return
    unexpected = sorted(
        session.execute(
            select(Matrix.id).where(
                Matrix.project_id == project_id,
                Matrix.is_current.is_(True),
                Matrix.id.not_in(snapshot_ids),
            )
        ).scalars()
    )
    if unexpected:
        raise CoScienceError(
            "CONFLICT",
            message="矩阵在合并后已重建或被单独修改，撤销合并不会覆盖新的矩阵结果；请先确认当前矩阵。",
            scope={"matrix_id": unexpected[0]},
        )


def merge_documents(session: Session, project_id: str, *, master_document_id: str, merged_ids: list[str]) -> dict[str, Any]:
    master_document_id = _require_document_id(master_document_id, "主文献 ID")
    merged_ids = _require_document_id_list(merged_ids, "被合并文献 ID")
    master = _require_document(session, master_document_id, project_id=project_id, label="主")
    if master_document_id in set(merged_ids):
        raise CoScienceError(
            "VALIDATION_FAILED",
            message="主文献不能同时出现在被合并列表中。",
            scope={"master_document_id": master_document_id},
        )
    # dedupe while preserving order; duplicates in the request are not an error
    deduped: list[str] = []
    seen: set[str] = set()
    for document_id in merged_ids:
        if document_id not in seen:
            deduped.append(document_id)
            seen.add(document_id)
    if not deduped:
        raise CoScienceError("VALIDATION_FAILED", message="被合并文献列表为空。")

    merged_documents = [_require_document(session, document_id, project_id=project_id, label="被合并") for document_id in deduped]

    snapshot: dict[str, Any] = {"documents": {}, "reading_progress": {}, "annotations": {}, "questions": {}, "document_tags": {}, "matrix": {}}
    now = dt.datetime.now(dt.UTC)

    # -- documents: hide version, record explicit version pointer ----------
    for document in merged_documents:
        snapshot["documents"][document.id] = {
            "deleted_at": document.deleted_at.isoformat() if document.deleted_at else None,
            "merged_into": document.merged_into,
            "merged_at": now.isoformat(),
        }
        document.deleted_at = now
        document.merged_into = master.id

    # -- reading progress (PK is document_id): move or merge into master ----
    _merge_progress_rows(session, project_id, master, merged_documents, snapshot)

    # Evidence-linked annotations stay with the actual source version. Moving
    # their document without moving the quote would misattribute the evidence.
    merged_id_set = {document.id for document in merged_documents}
    annotations = list(
        session.execute(
            select(Annotation).where(Annotation.document_id.in_(merged_id_set), Annotation.evidence_id.is_(None))
        ).scalars()
    )
    for annotation in annotations:
        snapshot["annotations"][annotation.id] = {"document_id": annotation.document_id}
        # an annotation carrying evidence/quote of a specific version is
        # provenance: it stays on that version. Only free annotations follow
        # the chosen master version.
        if not annotation.evidence_id:
            annotation.document_id = master.id

    questions = list(session.execute(select(Question).where(Question.document_id.in_(merged_id_set))).scalars())
    for question in questions:
        snapshot["questions"][question.id] = {"document_id": question.document_id}
        question.document_id = master.id

    # -- tags: move the link, drop duplicates that already exist on master --
    tag_links = list(
        session.execute(select(DocumentTag).where(DocumentTag.document_id.in_(merged_id_set))).scalars()
    )
    master_tag_ids: set[str] = {
        link.tag_id for link in session.execute(select(DocumentTag).where(DocumentTag.document_id == master.id)).scalars()
    }
    for link in tag_links:
        snapshot["document_tags"][link.id] = {"document_id": link.document_id, "dropped": False, "tag_id": link.tag_id}
        if link.tag_id in master_tag_ids:
            snapshot["document_tags"][link.id]["dropped"] = True
            session.delete(link)
        else:
            link.document_id = master.id
            master_tag_ids.add(link.tag_id)

    # -- downstream artifacts: keep history, mark for explicit rebuild ------
    # Evidence/claims/matrix cells/difference sides/message links are NEVER
    # re-pointed: they quote the merged version's own text. The current matrix
    # is marked stale so the user knows an explicit rerun is needed.
    matrices = list(
        session.execute(
            select(Matrix)
            .where(Matrix.project_id == project_id, Matrix.is_current.is_(True))
            .order_by(Matrix.artifact_version.desc(), Matrix.id.desc())
        ).scalars()
    )
    for matrix in matrices:
        snapshot["matrix"][matrix.id] = {"status": matrix.status, "is_current": matrix.is_current}
        matrix.status = "stale"
        matrix.is_current = True  # keep it visible as the "needs rebuild" view

    operation = MergeOperation(
        id=new_id("mrg"),
        project_id=project_id,
        master_document_id=master.id,
        merged_ids_json=[document.id for document in merged_documents],
        undo_json=snapshot,
    )
    session.add(operation)
    session.flush()
    return {
        "operation_id": operation.id,
        "master_document_id": master.id,
        "merged": [document.id for document in merged_documents],
        "needs_rebuild": ["matrix"] if matrices else [],
    }


def _operation_order(operation: MergeOperation) -> tuple[dt.datetime, str]:
    return (_as_utc(operation.created_at), operation.id)


def _is_iso_datetime(value: Any) -> bool:
    if not isinstance(value, str) or not value:
        return False
    try:
        dt.datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


def _undo_conflict(operation: MergeOperation, message: str, **scope: Any) -> None:
    raise CoScienceError(
        "CONFLICT",
        message=message,
        scope={"operation_id": operation.id, **scope},
    )


def _authoritative_merged_ids(operation: MergeOperation) -> list[str]:
    """The operation's own list defines exactly which documents it merged.

    The undo snapshot may be older or damaged; it is never allowed to widen or
    narrow this set. A non-empty list of non-empty strings is the only shape
    ``merge_documents`` writes.
    """
    raw = operation.merged_ids_json
    if not isinstance(raw, (list, tuple)) or not raw:
        _undo_conflict(operation, "合并操作的被合并文献列表缺失或已损坏，无法校验合并快照。")
    merged_ids: list[str] = []
    for document_id in raw:
        if not isinstance(document_id, str) or not document_id.strip():
            _undo_conflict(operation, "合并操作的被合并文献列表已损坏，无法校验合并快照。")
        merged_ids.append(document_id)
    return merged_ids


def _validated_undo_snapshot(operation: MergeOperation) -> dict[str, Any]:
    """Reject malformed snapshots before touching any row.

    A snapshot written by ``merge_documents`` always carries the document
    changes, the post-merge progress of every affected document and, for
    dropped duplicate links, the original tag id. A snapshot missing any of
    them cannot prove that undo would not overwrite newer user data, so it is
    a conflict: there is no migration and no guessed value.
    """
    snapshot = operation.undo_json
    if not isinstance(snapshot, dict) or not snapshot:
        _undo_conflict(operation, "合并快照缺失或已损坏，无法安全撤销。")
    merged_ids = _authoritative_merged_ids(operation)
    documents = snapshot.get("documents")
    if not isinstance(documents, dict) or not documents:
        _undo_conflict(operation, "合并快照缺少文献变更记录，无法安全撤销。")
    if set(documents) != set(merged_ids):
        _undo_conflict(
            operation,
            "合并快照的文献变更记录与合并操作的文献列表不一致，无法安全撤销。",
            missing=sorted(set(merged_ids) - set(documents)),
            unexpected=sorted(set(documents) - set(merged_ids)),
        )
    for document_id, before in documents.items():
        if not isinstance(before, dict):
            _undo_conflict(operation, "合并快照的文献变更记录已损坏，无法安全撤销。", document_id=document_id)
        merged_at = before.get("merged_at")
        deleted_at = before.get("deleted_at")
        merged_into = before.get("merged_into")
        if not _is_iso_datetime(merged_at):
            _undo_conflict(operation, "合并快照缺少合并时间，无法确认文献是否被后续修改。", document_id=document_id)
        if deleted_at is not None and not _is_iso_datetime(deleted_at):
            _undo_conflict(operation, "合并快照的文献删除时间已损坏，无法安全撤销。", document_id=document_id)
        if merged_into is not None and not isinstance(merged_into, str):
            _undo_conflict(operation, "合并快照的版本指向已损坏，无法安全撤销。", document_id=document_id)
    expected_progress_ids = set(merged_ids) | {operation.master_document_id}
    progress_after = snapshot.get("reading_progress_after")
    if not isinstance(progress_after, dict) or not progress_after:
        _undo_conflict(operation, "合并快照缺少阅读进度校验信息，无法确认撤销是否会覆盖新的阅读进度。")
    if set(progress_after) != expected_progress_ids:
        _undo_conflict(operation, "合并快照的阅读进度校验信息与文献变更不一致，无法安全撤销。")
    for document_id, expected in progress_after.items():
        if expected is None:
            continue
        if not isinstance(expected, dict):
            _undo_conflict(
                operation,
                "合并快照的阅读进度校验信息已损坏，无法安全撤销。",
                document_id=document_id,
            )
        reviewed_at = expected.get("last_reviewed_at")
        if reviewed_at is not None and not _is_iso_datetime(reviewed_at):
            _undo_conflict(
                operation,
                "合并快照的阅读时间格式已损坏，无法安全撤销。",
                document_id=document_id,
            )
    progress_before = snapshot.get("reading_progress")
    if not isinstance(progress_before, dict) or not progress_before:
        _undo_conflict(operation, "合并快照缺少阅读进度还原信息，无法确认撤销是否会覆盖新的阅读进度。")
    if set(progress_before) != expected_progress_ids:
        _undo_conflict(operation, "合并快照的阅读进度还原信息与文献变更不一致，无法安全撤销。")
    for document_id, before in progress_before.items():
        if before is None:
            continue
        if not isinstance(before, dict) or not {"last_page_index", "max_page_read", "status"}.issubset(before):
            _undo_conflict(
                operation,
                "合并快照的阅读进度还原信息不完整，无法安全撤销。",
                document_id=document_id,
            )
        reviewed_at = before.get("last_reviewed_at")
        if reviewed_at is not None and not _is_iso_datetime(reviewed_at):
            _undo_conflict(
                operation,
                "合并快照的阅读时间格式已损坏，无法安全撤销。",
                document_id=document_id,
            )
    for key, label in (("annotations", "批注"), ("questions", "疑问")):
        entries = snapshot.get(key, {})
        if not isinstance(entries, dict):
            _undo_conflict(operation, f"合并快照的{label}还原信息已损坏，无法安全撤销。")
        for entry_id, before in entries.items():
            document_id = before.get("document_id") if isinstance(before, dict) else None
            if not isinstance(document_id, str) or not document_id:
                _undo_conflict(
                    operation,
                    f"合并快照的{label}还原信息不完整，无法安全撤销。",
                    entry_id=entry_id,
                )
    tag_entries = snapshot.get("document_tags", {})
    if not isinstance(tag_entries, dict):
        _undo_conflict(operation, "合并快照的标签还原信息已损坏，无法安全撤销。")
    for link_id, before in tag_entries.items():
        document_id = before.get("document_id") if isinstance(before, dict) else None
        if not isinstance(document_id, str) or not document_id:
            _undo_conflict(operation, "合并快照的标签还原信息不完整，无法安全撤销。", link_id=link_id)
        if before.get("dropped"):
            tag_id = before.get("tag_id")
            if not isinstance(tag_id, str) or not tag_id.strip():
                _undo_conflict(
                    operation,
                    "合并快照缺少被删除标签关联的标签标识，无法安全恢复标签；已拒绝撤销。",
                    link_id=link_id,
                )
    matrix = snapshot.get("matrix", {})
    if not isinstance(matrix, dict):
        _undo_conflict(operation, "合并快照的矩阵还原信息已损坏，无法安全撤销。")
    for matrix_id, before in matrix.items():
        if not isinstance(before, dict) or "status" not in before or "is_current" not in before:
            _undo_conflict(operation, "合并快照的矩阵还原信息不完整，无法安全撤销。", matrix_id=matrix_id)
    return snapshot


def undo_merge(session: Session, project_id: str, operation_id: str) -> dict[str, Any]:
    operation = session.get(MergeOperation, operation_id)
    if operation is None or operation.project_id != project_id:
        raise CoScienceError("NOT_FOUND", message="合并操作不存在。", scope={"operation_id": operation_id})
    if operation.undone_at is not None:
        raise CoScienceError("CONFLICT", message="该合并已撤销，不能重复撤销。", scope={"operation_id": operation_id})
    snapshot = _validated_undo_snapshot(operation)

    # -- conflict detection BEFORE mutating anything -------------------------
    # Strict reverse order: a later merge may have folded further progress or
    # matrix state into the same documents. Undoing an older operation first
    # would roll those changes back, so it is a conflict until the later
    # operation is undone. The latest active operation remains undoable.
    later_operation: MergeOperation | None = None
    for candidate in session.execute(
        select(MergeOperation).where(
            MergeOperation.project_id == project_id,
            MergeOperation.undone_at.is_(None),
        )
    ).scalars():
        if candidate.id == operation.id:
            continue
        if _operation_order(candidate) > _operation_order(operation) and (
            later_operation is None or _operation_order(candidate) > _operation_order(later_operation)
        ):
            later_operation = candidate
    if later_operation is not None:
        raise CoScienceError(
            "CONFLICT",
            message="存在更晚的合并操作尚未撤销，请先按逆序撤销更晚的合并，避免覆盖后续的进度与矩阵状态。",
            scope={"operation_id": operation.id, "later_operation_id": later_operation.id},
        )

    for document_id, before in snapshot.get("documents", {}).items():
        document = session.get(Document, document_id)
        if document is None:
            raise CoScienceError("CONFLICT", message=f"被合并文献已不存在，无法撤销：{document_id}", scope={"document_id": document_id})
        merged_at = before.get("merged_at")
        current = document.deleted_at
        # the merge set deleted_at == merged_at; a different value means a
        # later independent change (e.g. the user deleted it again). Compare
        # timezone-normalised because SQLite returns naive datetimes.
        if merged_at and current is not None:
            current_iso = current.isoformat()
            if current.tzinfo is None:
                current_iso += "+00:00"
            if current_iso != merged_at:
                raise CoScienceError(
                    "CONFLICT",
                    message="文献在合并后被单独修改（例如再次删除），撤销会覆盖你的后续操作；请先处理该文献再撤销合并。",
                    scope={"document_id": document_id, "merge_deleted_at": merged_at, "current_deleted_at": current_iso},
                )
    for annotation_id, before in snapshot.get("annotations", {}).items():
        row = session.get(Annotation, annotation_id)
        if row is not None and row.document_id not in (before.get("document_id"), operation.master_document_id):
            raise CoScienceError("CONFLICT", message="批注在合并后被修改，无法自动撤销。", scope={"annotation_id": annotation_id})
    for question_id in snapshot.get("questions", {}):
        row = session.get(Question, question_id)
        if row is not None and row.document_id != operation.master_document_id:
            raise CoScienceError("CONFLICT", message="疑问在合并后被修改，无法自动撤销。", scope={"question_id": question_id})
    for document_id, expected in snapshot.get("reading_progress_after", {}).items():
        if not _progress_states_match(_progress_state(session.get(ReadingProgress, document_id)), expected):
            raise CoScienceError(
                "CONFLICT",
                message="阅读进度在合并后被修改，无法自动撤销并覆盖新进度。",
                scope={"document_id": document_id},
            )
    _ensure_matrix_undo_safe(session, project_id, snapshot)

    # -- revert exactly what the operation changed --------------------------
    for document_id, before in snapshot.get("documents", {}).items():
        document = session.get(Document, document_id)
        document.deleted_at = _parse_optional_datetime(before.get("deleted_at"))
        document.merged_into = before.get("merged_into")

    for document_id, before in snapshot.get("reading_progress", {}).items():
        _restore_progress_row(session, project_id, document_id, before)

    for annotation_id, before in snapshot.get("annotations", {}).items():
        row = session.get(Annotation, annotation_id)
        if row is not None:
            row.document_id = before["document_id"]

    for question_id, before in snapshot.get("questions", {}).items():
        row = session.get(Question, question_id)
        if row is not None:
            row.document_id = before["document_id"]

    for link_id, before in snapshot.get("document_tags", {}).items():
        if before.get("dropped"):
            session.add(DocumentTag(id=link_id, document_id=before["document_id"], tag_id=before["tag_id"]))
        else:
            row = session.get(DocumentTag, link_id)
            if row is not None:
                row.document_id = before["document_id"]

    for matrix_id, before in snapshot.get("matrix", {}).items():
        matrix = session.get(Matrix, matrix_id)
        if matrix is not None:
            matrix.status = before["status"]
            matrix.is_current = before["is_current"]

    operation.undone_at = dt.datetime.now(dt.UTC)
    return {"operation_id": operation.id, "restored": operation.merged_ids_json}
