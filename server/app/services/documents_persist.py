"""Versioned parse persistence and controlled file access."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import pathlib
import re
import threading
from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy import event, select, text
from sqlalchemy import insert as sa_insert
from sqlalchemy.orm import Session

from ..config import Settings
from ..errors import CoScienceError
from ..ids import new_id
from ..models import Artifact, Block, Document, Evidence, Page, PaperCard, ParseRun, Revision
from ..parsing.block_semantics import BLOCK_TYPES
from ..parsing.pdf import PARSER_MAJOR, PARSER_NAME, PARSER_VERSION, normalize_quote, quote_hash
from ..parsing.pdf_router import DOCUMENT_ROUTE_VALUES, REASON_CODES, ROUTE_VALUES
from ..parsing.pool import parse_sync
from .evidence import build_evidence_id


def _assert_inside(path: pathlib.Path, root: pathlib.Path) -> None:
    resolved = path.resolve()
    root_resolved = root.resolve()
    if not resolved.is_relative_to(root_resolved) or resolved.is_symlink():
        raise CoScienceError("VALIDATION_FAILED", message="文件路径越界，已拒绝。")


def document_path(session: Session, settings: Settings, document_id: str) -> pathlib.Path:
    document = session.get(Document, document_id)
    if document is None or (document.deleted_at is not None and document.merged_into is None):
        raise CoScienceError("NOT_FOUND", message="文献不存在。", scope={"document_id": document_id})
    project_root = settings.projects_dir / document.project_id
    path = pathlib.Path(document.stored_path)
    _assert_inside(path, project_root)
    if not path.exists():
        raise CoScienceError("PDF_CORRUPTED", message="托管副本丢失，请重新导入。")
    return path


_PERSIST_LOCK = threading.RLock()
_PARSE_LOCK_DEPTH_KEY = "documents_persist.parse_lock_depth"

_MANUAL_STATES = {"invalid", "superseded"}
_FAILED_QUALITY_BY_CODE = {"PDF_CORRUPTED": "corrupted", "PDF_ENCRYPTED": "encrypted"}

# Routing diagnostics are audit metadata, never page content. The adapter
# already emits only route/reason values, but persistence re-applies the
# whitelist so a malformed or future payload cannot smuggle text, bbox,
# titles, authors, paths or secrets into ``Artifact.metadata_json``.
_ROUTING_MAX_PAGES = 200
_ROUTING_MAX_CHUNKS = 32
_ROUTING_MAX_REASONS = 8
_ROUTING_MAX_BYTES = 64 * 1024
_ROUTING_MAX_CHUNK_PAGES = 10_000
_ROUTING_TIERS = frozenset({"flash", "basic", "standard", "ocr"})
_ROUTING_PARSE_MODES = frozenset({"txt", "auto", "ocr"})
_ROUTING_ARBITRATIONS = frozenset({"kept_higher", "kept_lower", "escalation_failed"})
_ROUTING_CHUNK_ID = re.compile(r"c\d{1,6}")
_ROUTING_DOCUMENT_WARNINGS = frozenset({"probe_failed", "visual_unverified"})
_ROUTING_WARNING_CODES = frozenset(REASON_CODES) | _ROUTING_DOCUMENT_WARNINGS


def _routing_int(value: Any, *, maximum: int = 10_000_000) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value < 0 or value > maximum:
        return None
    return value


def _routing_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or number < 0.0 or number > 1.0:
        return None
    return round(number, 4)


def _routing_token(value: Any, limit: int) -> str | None:
    """A short identifier/version string, or None when it is not one.

    Restricting the alphabet is what keeps free-form text (and therefore PII)
    out of the diagnostic blob even when the routing mapping is untrusted.
    """
    if not isinstance(value, str):
        return None
    token = value.strip()
    if not token or len(token) > limit:
        return None
    if not all(ch.isalnum() or ch in "._-" for ch in token):
        return None
    return token


def _routing_version(value: Any) -> str | None:
    """A version token always contains a digit and stays lowercase.

    ``tiered-1``, ``probe-1``, ``4.2.3`` and ``4.2.3-adapter-4`` qualify;
    free-form names and mixed-case text do not.
    """
    token = _routing_token(value, 40)
    if token is None or token != token.lower() or not any(ch.isdigit() for ch in token):
        return None
    return token


def _routing_chunk_id(value: Any) -> str | None:
    token = _routing_token(value, 24)
    if token is None or _ROUTING_CHUNK_ID.fullmatch(token) is None:
        return None
    return token


def _routing_page_entries(raw: Any) -> tuple[list[dict[str, Any]], bool]:
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return [], False
    entries: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        page_index = _routing_int(item.get("page_index"))
        route = item.get("route")
        if page_index is None or not isinstance(route, str) or route not in ROUTE_VALUES:
            continue
        reasons: list[str] = []
        raw_reasons = item.get("reasons")
        if isinstance(raw_reasons, Sequence) and not isinstance(raw_reasons, (str, bytes)):
            for reason in raw_reasons:
                if isinstance(reason, str) and reason in REASON_CODES and reason not in reasons:
                    reasons.append(reason)
        entry: dict[str, Any] = {
            "page_index": page_index,
            "route": route,
            "reasons": reasons[:_ROUTING_MAX_REASONS],
        }
        chunk_id = _routing_chunk_id(item.get("chunk_id"))
        if chunk_id is not None:
            entry["chunk_id"] = chunk_id
        recall = _routing_float(item.get("recall"))
        if recall is not None:
            entry["recall"] = recall
        for key in ("tables", "equations"):
            number = _routing_int(item.get(key))
            if number is not None:
                entry[key] = number
        escalated_to = item.get("escalated_to")
        if isinstance(escalated_to, str) and escalated_to in ROUTE_VALUES:
            entry["escalated_to"] = escalated_to
        arbitration = item.get("arbitration")
        if isinstance(arbitration, str) and arbitration in _ROUTING_ARBITRATIONS:
            entry["arbitration"] = arbitration
        entries.append(entry)
    truncated = len(entries) > _ROUTING_MAX_PAGES
    return entries[:_ROUTING_MAX_PAGES], truncated


def _routing_chunks(raw: Any) -> tuple[list[dict[str, Any]], bool]:
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return [], False
    chunks: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        entry: dict[str, Any] = {}
        chunk_id = _routing_chunk_id(item.get("id"))
        if chunk_id is not None:
            entry["id"] = chunk_id
        pages = item.get("pages")
        if isinstance(pages, Sequence) and not isinstance(pages, (str, bytes)):
            clean_pages = sorted(
                {
                    page_index
                    for page_index in (_routing_int(page) for page in pages)
                    if page_index is not None
                }
            )[:_ROUTING_MAX_CHUNK_PAGES]
            if clean_pages:
                entry["pages"] = clean_pages
        tier = item.get("tier")
        if isinstance(tier, str) and tier in _ROUTING_TIERS:
            entry["tier"] = tier
        parse_mode = item.get("parse_mode")
        if isinstance(parse_mode, str) and parse_mode in _ROUTING_PARSE_MODES:
            entry["parse_mode"] = parse_mode
        duration_ms = _routing_int(item.get("duration_ms"))
        if duration_ms is not None:
            entry["duration_ms"] = duration_ms
        if entry.get("id") is not None:
            chunks.append(entry)
    truncated = len(chunks) > _ROUTING_MAX_CHUNKS
    return chunks[:_ROUTING_MAX_CHUNKS], truncated


def _routing_fidelity_metrics(raw: Any) -> list[dict[str, Any]]:
    """Numeric per-page fidelity metrics only; never source or body text."""
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return []
    metrics: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        page_index = _routing_int(item.get("page_index"))
        if page_index is None:
            continue
        entry: dict[str, Any] = {"page_index": page_index}
        for key in ("word_boundary", "text_recall", "table_recall"):
            value = item.get(key)
            if value is None:
                entry[key] = None
                continue
            number = _routing_float(value)
            if number is not None:
                entry[key] = number
        for key in ("table_rows", "table_columns"):
            pair = item.get(key)
            if isinstance(pair, Sequence) and not isinstance(pair, (str, bytes)) and len(pair) == 2:
                numbers = [_routing_int(value) for value in pair]
                if all(number is not None for number in numbers):
                    entry[key] = numbers
        reasons: list[str] = []
        raw_reasons = item.get("reasons")
        if isinstance(raw_reasons, Sequence) and not isinstance(raw_reasons, (str, bytes)):
            for reason in raw_reasons:
                if isinstance(reason, str) and reason in REASON_CODES and reason not in reasons:
                    reasons.append(reason)
        entry["reasons"] = reasons
        metrics.append(entry)
    return metrics[:200]


def _sanitize_routing(routing: Any, page_count: int) -> dict[str, Any] | None:
    """Whitelist and bound the routing diagnostic stored on the parse artifact."""
    if not isinstance(routing, Mapping):
        return None
    clean: dict[str, Any] = {}
    for key in ("version", "probe_version", "mineru_version", "adapter_version"):
        token = _routing_version(routing.get(key))
        if token is not None:
            clean[key] = token
    document_route = routing.get("document_route")
    if isinstance(document_route, str) and document_route in DOCUMENT_ROUTE_VALUES:
        clean["document_route"] = document_route

    raw_counts = routing.get("counts")
    if isinstance(raw_counts, Mapping):
        counts = {
            route: number
            for route in ROUTE_VALUES
            if (number := _routing_int(raw_counts.get(route))) is not None
        }
        if counts:
            clean["counts"] = counts

    raw_routes = routing.get("page_routes")
    if isinstance(raw_routes, Sequence) and not isinstance(raw_routes, (str, bytes)):
        routes = [
            route if isinstance(route, str) and route in ROUTE_VALUES else "unavailable"
            for route in raw_routes
        ]
        if page_count > 0:
            routes = routes[:page_count]
        if routes:
            clean["page_routes"] = routes

    chunks, chunks_truncated = _routing_chunks(routing.get("chunks"))
    if chunks:
        clean["chunks"] = chunks
    pages, pages_truncated = _routing_page_entries(routing.get("pages"))
    if pages:
        clean["pages"] = pages

    raw_fidelity = routing.get("fidelity")
    if isinstance(raw_fidelity, Mapping) and raw_fidelity.get("status") in {"passed", "failed", "unverified", "not_applicable"}:
        metrics = _routing_fidelity_metrics(raw_fidelity.get("metrics"))
        clean["fidelity"] = {
            "status": raw_fidelity["status"],
            "score": _routing_float(raw_fidelity.get("score")) or 0.0,
            "source_pages": _routing_int(raw_fidelity.get("source_pages")) or 0,
            "failed_pages": [
                page_index
                for value in (raw_fidelity.get("failed_pages") or [])
                if (page_index := _routing_int(value)) is not None
            ][:50],
            "reason_counts": {
                str(key): number
                for key, value in (raw_fidelity.get("reason_counts") or {}).items()
                if isinstance(key, str) and key in REASON_CODES and (number := _routing_int(value)) is not None
            },
            "truncated": bool(raw_fidelity.get("truncated")),
        }
        if metrics:
            clean["fidelity"]["metrics"] = metrics
        if bool(raw_fidelity.get("metrics_truncated")):
            clean["fidelity"]["metrics_truncated"] = True
        if raw_fidelity.get("fallback") == "standard":
            clean["fidelity"]["fallback"] = "standard"

    raw_warnings = routing.get("warnings")
    if isinstance(raw_warnings, Mapping):
        warnings = {
            str(key): number
            for key, value in raw_warnings.items()
            if isinstance(key, str) and key in _ROUTING_WARNING_CODES and (number := _routing_int(value)) is not None
        }
        if warnings:
            clean["warnings"] = warnings
    if not clean:
        return None
    clean["truncated"] = bool(routing.get("truncated")) or chunks_truncated or pages_truncated
    return clean


def _routing_size(routing: Mapping[str, Any]) -> int:
    return len(json.dumps(routing, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _bounded_routing(routing: Mapping[str, Any]) -> dict[str, Any]:
    """Keep the diagnostic under 64 KiB, dropping detail before identity.

    Counts and warnings survive; per-page entries, chunks and (only in the
    pathological case) the per-page route array are dropped and ``truncated``
    records that the diagnostic is incomplete.
    """
    bounded = dict(routing)
    if _routing_size(bounded) <= _ROUTING_MAX_BYTES:
        return bounded
    bounded["truncated"] = True
    for key in ("pages", "chunks", "page_routes"):
        bounded.pop(key, None)
        if _routing_size(bounded) <= _ROUTING_MAX_BYTES:
            return bounded
    return bounded


def _parse_artifact_metadata(
    parsed: Mapping[str, Any],
    *,
    page_count: int,
    block_count: int,
    evidence_count: int,
    new_evidence_count: int,
    superseded_count: int,
    run_id: str | None,
    parse_run_id: str,
) -> dict[str, Any]:
    metadata: dict[str, Any] = {
        "pages": page_count,
        "blocks": block_count,
        "evidence": evidence_count,
        "new_evidence": new_evidence_count,
        "superseded": superseded_count,
        "run_id": run_id,
        "parse_run_id": parse_run_id,
    }
    declared_pages = _routing_int(parsed.get("page_count"))
    routing = _sanitize_routing(parsed.get("routing"), declared_pages or page_count)
    if routing is not None:
        metadata["routing"] = _bounded_routing(routing)
    return metadata


def _release_parse_lock(session: Session) -> None:
    """Release every acquisition a session made when its transaction ends."""
    depth = session.info.pop(_PARSE_LOCK_DEPTH_KEY, 0)
    for _ in range(depth):
        _PERSIST_LOCK.release()


@event.listens_for(Session, "after_transaction_end")
def _release_parse_lock_at_transaction_end(session: Session, transaction: Any) -> None:
    # The outermost transaction ends on commit, rollback or a session close,
    # so a caller that abandons the session cannot leak the process lock.
    if transaction.parent is None:
        _release_parse_lock(session)


def _require_parse_target(session: Session, document_id: str) -> Document:
    """Reject a document that is missing, archived or merged before persistence."""
    document = session.get(Document, document_id)
    if document is None:
        raise CoScienceError("NOT_FOUND", scope={"document_id": document_id})
    if document.deleted_at is not None or document.status == "deleted" or document.merged_into is not None:
        raise CoScienceError(
            "CONFLICT",
            message="文献已删除或已合并，不能写入解析结果；误删请先恢复，合并来源请撤销合并。",
            scope={"document_id": document_id, "merged_into": document.merged_into},
        )
    return document


def _assert_parse_target_open_fresh(session: Session, document_id: str) -> None:
    """Re-check the committed document state just before the first write.

    The task runner can archive a document while parsing is still running; the
    session's identity map and read snapshot would otherwise keep reporting the
    pre-archive state and let pages/evidence be written to a hidden document.
    A separate connection reads the latest committed row.
    """
    bind = session.get_bind()
    with bind.connect() as connection:
        row = connection.execute(
            text("SELECT deleted_at, merged_into, status FROM documents WHERE id = :document_id"),
            {"document_id": document_id},
        ).first()
    if row is None:
        # A document created in this very (uncommitted) transaction is not
        # visible to the fresh connection; the start check already proved it
        # exists. Soft deletes and merges always leave the row behind.
        return
    deleted_at, merged_into, status = row
    if deleted_at is not None or merged_into is not None or status == "deleted":
        raise CoScienceError(
            "CONFLICT",
            message="文献已删除或已合并，不能写入解析结果；误删请先恢复，合并来源请撤销合并。",
            scope={"document_id": document_id, "merged_into": merged_into},
        )


def mark_parse_failed(
    session: Session,
    document_id: str,
    code: str | None = None,
    *,
    error_code: str | None = None,
) -> bool:
    """Record a failed parse on the document row for both parse entry points.

    ``error_code`` is accepted for the task runner's keyword call; both entry
    points resolve to the same status/quality mapping. Archived/merged
    documents are left untouched so a failure that lands after the user
    archived the paper cannot resurrect its visible status. Returns whether the
    document was updated.
    """
    failure_code = code or error_code
    with _PERSIST_LOCK:
        document = session.get(Document, document_id)
        if document is None:
            raise CoScienceError("NOT_FOUND", scope={"document_id": document_id})
        if document.deleted_at is not None or document.status == "deleted" or document.merged_into is not None:
            return False
        document.status = "failed"
        quality = _FAILED_QUALITY_BY_CODE.get(failure_code or "")
        if quality is not None:
            document.quality = quality
        return True


def _manual_adjudications(session: Session, evidence_ids: set[str]) -> dict[str, str]:
    """Latest human state decision per Evidence row.

    Only an explicit human ``invalid``/``superseded`` decision freezes a
    quote. A ``low_confidence`` correction keeps its confidence field but never
    protects the state, so the same quote still revives after an automatic
    supersede. Rows written before per-state audit existed have no human
    revision and are treated as auto-superseded.
    """
    if not evidence_ids:
        return {}
    revisions = session.execute(
        select(Revision)
        .where(
            Revision.entity_type == "evidence",
            Revision.entity_id.in_(list(evidence_ids)),
            Revision.actor != "system",
        )
        .order_by(Revision.created_at, Revision.id)
    ).scalars().all()
    manual: dict[str, str] = {}
    for revision in revisions:
        next_values = revision.next_json or {}
        previous_values = revision.previous_json or {}
        previous_state = previous_values.get("state")
        state = next_values.get("state")
        if state in _MANUAL_STATES:
            # A confidence-only correction inherits the current state, so a
            # state that did not move *and* whose confidence did move is not a
            # human freeze. Same-state re-affirmations (no field moved) are.
            state_changed = state != previous_state
            confidence_changed = next_values.get("confidence") != previous_values.get("confidence")
            if state_changed or not confidence_changed or manual.get(revision.entity_id) == state:
                manual[revision.entity_id] = state
        elif state is not None and state != previous_state:
            # A later human ``active`` decision clears the earlier freeze.
            manual.pop(revision.entity_id, None)
    return manual


def persist_parse(session: Session, settings: Settings, document_id: str, parsed: dict[str, Any], run_id: str | None = None) -> dict[str, Any]:
    """Write a *versioned* parse result.

    Historical parse runs, pages, blocks and evidence are never deleted:
    messages, annotations, notes and revisions reference them. Evidence with the
    same deterministic ID is reused; evidence that disappeared from the new parse
    is marked ``superseded`` so retrieval only sees current rows. When the same
    quote reappears, an automatic supersede is reverted; only manual
    invalid/superseded decisions freeze the row, while a manual low_confidence
    decision keeps its confidence without blocking revival. A reparse that
    invalidates no active evidence and keeps the parser version leaves the
    current card and its claims/links untouched; a disappeared quote or a
    parser version change demotes the card, and no reparse ever revives it.
    User data is untouched.

    The process RLock serialises every writer for this database, including the
    task runner's direct calls, so two parses of the same document cannot race
    on the evidence primary key or the FTS delete/insert. The lock stays held
    through the caller's commit (released by the session commit/rollback
    events): the next writer must not read the evidence table before the first
    transaction is visible.
    """
    _PERSIST_LOCK.acquire()
    depth = session.info.get(_PARSE_LOCK_DEPTH_KEY, 0)
    session.info[_PARSE_LOCK_DEPTH_KEY] = depth + 1
    try:
        return _persist_parse_locked(session, settings, document_id, parsed, run_id=run_id)
    except BaseException:
        if depth:
            session.info[_PARSE_LOCK_DEPTH_KEY] = depth
        else:
            session.info.pop(_PARSE_LOCK_DEPTH_KEY, None)
        _PERSIST_LOCK.release()
        raise


def _fidelity_failure(parsed: Mapping[str, Any], document_id: str) -> CoScienceError | None:
    """A failed or unverifiable original-fidelity gate must not be persisted."""
    routing = parsed.get("routing")
    fidelity = routing.get("fidelity") if isinstance(routing, Mapping) else None
    if not isinstance(fidelity, Mapping) or fidelity.get("status") not in {"failed", "unverified"}:
        return None
    status = str(fidelity.get("status"))
    return CoScienceError(
        "PARSE_FIDELITY_FAILED",
        message="新解析未通过或无法验证原文保真门禁；已保留旧解析，原 PDF 仍可阅读。",
        scope={"document_id": document_id},
        detail={
            "status": status,
            "failed_pages": list(fidelity.get("failed_pages") or [])[:10],
            "reason_counts": dict(fidelity.get("reason_counts") or {}),
        },
    )


def _persist_parse_locked(
    session: Session, settings: Settings, document_id: str, parsed: dict[str, Any], run_id: str | None = None
) -> dict[str, Any]:
    document = _require_parse_target(session, document_id)
    fidelity_failure = _fidelity_failure(parsed, document_id)
    if fidelity_failure is not None:
        raise fidelity_failure

    now = dt.datetime.now(dt.UTC)
    parser_version = parsed.get("parser_version", PARSER_VERSION)
    # The previous successful run records the version that produced the active
    # evidence. ULID ordering is creation order; no clock comparison is used.
    previous_parser_version = session.execute(
        select(ParseRun.parser_version)
        .where(ParseRun.document_id == document_id, ParseRun.status == "succeeded")
        .order_by(ParseRun.id.desc())
        .limit(1)
    ).scalar()
    parse_run_id = new_id("pr")

    existing_evidence = {
        row.id: row
        for row in session.execute(select(Evidence).where(Evidence.document_id == document_id)).scalars().all()
    }
    previously_active = {evidence_id for evidence_id, row in existing_evidence.items() if row.state == "active"}
    # The previous successful run is the parser-version provenance of the
    # current evidence. Without that record the installed parser is the only
    # known baseline. No clock comparison is involved.
    baseline_parser_version = previous_parser_version or PARSER_VERSION
    parser_version_changed = baseline_parser_version != parser_version
    manual_adjudications = _manual_adjudications(
        session,
        {evidence_id for evidence_id, row in existing_evidence.items() if row.state != "active"},
    )

    page_rows: list[dict[str, Any]] = []
    block_rows: list[dict[str, Any]] = []
    evidence_rows: list[dict[str, Any]] = []
    fts_rows: list[dict[str, Any]] = []
    active_ids: set[str] = set()
    reuse_actions: list[dict[str, Any]] = []
    for page_data in parsed.get("pages", []):
        page_id = new_id("pg")
        page_rows.append(
            {
                "id": page_id,
                "document_id": document_id,
                "parse_run_id": parse_run_id,
                "pdf_page_index": page_data["page_index"],
                "width": page_data.get("width", 0.0),
                "height": page_data.get("height", 0.0),
                "rotation": page_data.get("rotation", 0),
                "text": page_data.get("text", ""),
                "text_source": page_data.get("text_source", "text_layer"),
            }
        )
        for block_data in page_data.get("blocks", []):
            block_text = block_data.get("text", "")
            block_char_start = int(block_data.get("char_start", 0))
            block_char_end = int(block_data.get("char_end", len(block_text)))
            block_type = block_data.get("block_type")
            if not isinstance(block_type, str) or block_type not in BLOCK_TYPES:
                # Legacy and restore payloads carry no structural type; the
                # nullable column keeps them on the old reader path.
                block_type = None
            block_id = new_id("blk")
            block_rows.append(
                {
                    "id": block_id,
                    "document_id": document_id,
                    "page_id": page_id,
                    "page_index": page_data["page_index"],
                    "block_no": block_data["block_no"],
                    "reading_order": block_data["reading_order"],
                    "kind": block_data.get("kind", "text"),
                    "block_type": block_type,
                    "bbox_json": block_data.get("bbox", []),
                    "char_start": block_char_start,
                    "char_end": block_char_end,
                    "text": block_text,
                    "section": block_data.get("section"),
                    "indexed": bool(block_data.get("indexed", True)),
                }
            )
            if not block_data.get("indexed", True) or not block_text.strip():
                continue
            evidence_id = build_evidence_id(
                document.project_id,
                document_id,
                page_data["page_index"],
                block_data["block_no"],
                block_text,
                parser_major=PARSER_MAJOR,
            )
            active_ids.add(evidence_id)
            fts_rows.append(
                {
                    "evidence_id": evidence_id,
                    "project_id": document.project_id,
                    "document_id": document_id,
                    "page_index": page_data["page_index"],
                    "body": block_text,
                }
            )
            if evidence_id in existing_evidence:
                existing = existing_evidence[evidence_id]
                if existing.quote_hash != quote_hash(block_text) or normalize_quote(existing.quote_raw) != normalize_quote(block_text):
                    raise CoScienceError(
                        "EVIDENCE_ID_COLLISION",
                        message="解析结果与旧证据 ID 冲突，已拒绝覆盖旧证据。",
                        scope={"document_id": document_id, "evidence_id": evidence_id},
                    )
                reuse_actions.append(
                    {
                        "evidence_id": evidence_id,
                        "block_id": block_id,
                        "page_id": page_id,
                        "bbox": block_data.get("bbox", []),
                        "quote_raw": block_text,
                        "quote_norm": normalize_quote(block_text),
                        "quote_hash": quote_hash(block_text),
                        "char_start": block_char_start,
                        "char_end": block_char_end,
                        "parser_version": parser_version,
                    }
                )
                continue
            evidence_rows.append(
                {
                    "id": evidence_id,
                    "project_id": document.project_id,
                    "document_id": document_id,
                    "block_id": block_id,
                    "page_id": page_id,
                    "page_index": page_data["page_index"],
                    "quote_raw": block_text,
                    "quote_norm": normalize_quote(block_text),
                    "quote_hash": quote_hash(block_text),
                    "bbox_json": block_data.get("bbox", []),
                    "char_start": block_char_start,
                    "char_end": block_char_end,
                    "parser_version": parser_version,
                    "state": "active",
                    "confidence": "high",
                    "created_at": now,
                }
            )

    # The parse work above may outlive an archive/merge request. Re-read the
    # committed document row before the first write so a hidden document never
    # receives runs, pages or evidence.
    _assert_parse_target_open_fresh(session, document_id)
    session.execute(
        sa_insert(ParseRun.__table__).values(
            id=parse_run_id,
            document_id=document_id,
            parser_name=parsed.get("parser_name", PARSER_NAME),
            parser_version=parser_version,
            quality=parsed.get("quality", "unknown"),
            text_layer_ratio=float(parsed.get("text_layer_ratio", 0.0)),
            status="succeeded",
            started_at=now,
            finished_at=now,
        )
    )
    if page_rows:
        session.execute(sa_insert(Page.__table__), page_rows)
    if block_rows:
        session.execute(sa_insert(Block.__table__), block_rows)
    if evidence_rows:
        session.execute(sa_insert(Evidence.__table__), evidence_rows)

    # Apply current-location and source-data refreshes only after new blocks/pages
    # exist, otherwise the FK to blocks would fire during autoflush.
    for action in reuse_actions:
        row = existing_evidence[action["evidence_id"]]
        previous = {
            "block_id": row.block_id,
            "page_id": row.page_id,
            "bbox": list(row.bbox_json or []),
            "quote_raw": row.quote_raw,
            "quote_norm": row.quote_norm,
            "quote_hash": row.quote_hash,
            "char_start": row.char_start,
            "char_end": row.char_end,
            "parser_version": row.parser_version,
            "state": row.state,
            "confidence": row.confidence,
        }
        # Human state adjudication wins: a manual invalid/superseded decision is
        # never silently revived by a re-parse. An automatic supersede, however,
        # is reverted when the same quote reappears; a manual low_confidence
        # decision only keeps the confidence and does not freeze the state.
        next_state = row.state
        if next_state not in ("invalid", "superseded", "active"):
            next_state = "active"
        manual = manual_adjudications.get(action["evidence_id"])
        if next_state == "superseded" and manual not in _MANUAL_STATES:
            next_state = "active"
        next_confidence = "low_confidence" if row.confidence == "low_confidence" else "high"
        next_values = {
            "block_id": action["block_id"],
            "page_id": action["page_id"],
            "bbox": action["bbox"],
            "quote_raw": action["quote_raw"],
            "quote_norm": action["quote_norm"],
            "quote_hash": action["quote_hash"],
            "char_start": action["char_start"],
            "char_end": action["char_end"],
            "parser_version": action["parser_version"],
            "state": next_state,
            "confidence": next_confidence,
        }
        if previous != next_values:
            relocated = (
                previous["block_id"] != next_values["block_id"]
                or previous["page_id"] != next_values["page_id"]
                or previous["bbox"] != next_values["bbox"]
            )
            if previous["state"] != next_values["state"]:
                reason = "重解析恢复证据状态"
            elif relocated:
                reason = "重解析更新证据定位"
            else:
                reason = "重解析刷新证据原文与版本"
            session.add(
                Revision(
                    id=new_id("rev"),
                    project_id=document.project_id,
                    entity_type="evidence",
                    entity_id=action["evidence_id"],
                    actor="system",
                    previous_json=previous,
                    next_json=next_values,
                    reason=reason,
                )
            )
        row.block_id = action["block_id"]
        row.page_id = action["page_id"]
        row.bbox_json = action["bbox"]
        row.quote_raw = action["quote_raw"]
        row.quote_norm = action["quote_norm"]
        row.quote_hash = action["quote_hash"]
        row.char_start = action["char_start"]
        row.char_end = action["char_end"]
        row.parser_version = action["parser_version"]
        row.state = next_state
        row.confidence = next_confidence

    # Old evidence is retained for history but excluded from retrieval. The
    # transition is audited as a system revision so a later re-parse can tell
    # automatic supersedes from permanent human adjudications.
    stale_ids = previously_active - active_ids
    for evidence_id in stale_ids:
        row = existing_evidence[evidence_id]
        session.add(
            Revision(
                id=new_id("rev"),
                project_id=document.project_id,
                entity_type="evidence",
                entity_id=evidence_id,
                actor="system",
                previous_json={"state": row.state, "confidence": row.confidence},
                next_json={"state": "superseded", "confidence": row.confidence},
                reason="重解析后证据不再出现",
            )
        )
        row.state = "superseded"
    # The FTS index only contains the current parse's active text.
    session.execute(text("DELETE FROM evidence_fts WHERE document_id = :doc"), {"doc": document_id})
    if fts_rows:
        session.execute(
            text(
                "INSERT INTO evidence_fts(evidence_id, project_id, document_id, page_index, body) "
                "VALUES (:evidence_id, :project_id, :document_id, :page_index, :body)"
            ),
            fts_rows,
        )

    # A reparse with no invalidation event keeps the current card: every
    # evidence row it cites was refreshed in place under the same deterministic
    # ID. Only a quote that disappeared from this parse or a parser version
    # change makes the card's provenance stale. A demoted card is never revived
    # here; that requires an explicit card regeneration.
    current_card_exists = (
        session.execute(
            select(PaperCard.id).where(PaperCard.document_id == document_id, PaperCard.is_current.is_(True)).limit(1)
        ).first()
        is not None
    )
    keep_current_cards = current_card_exists and not stale_ids and not parser_version_changed
    if not keep_current_cards:
        # Old cards remain readable by version; only the current flag changes.
        session.execute(
            PaperCard.__table__.update().where(PaperCard.document_id == document_id).values(is_current=False)
        )

    document.title = parsed.get("title") or document.title
    document.authors_json = parsed.get("authors") or document.authors_json
    document.year = parsed.get("year") or document.year
    document.doi = parsed.get("doi") or document.doi
    document.page_count = parsed.get("page_count", document.page_count)
    document.quality = parsed.get("quality", "unknown")
    parse_status = "parsed" if parsed.get("quality") in ("good", "partial") else "parsed_degraded"
    document.status = "analyzed" if keep_current_cards else parse_status

    artifact_id = new_id("art")
    # The previous parse artifacts stay readable for history; only the current
    # pointer moves so "current parse" queries stay deterministic.
    session.execute(
        Artifact.__table__.update()
        .where(Artifact.kind == "parse", Artifact.key == document_id, Artifact.is_current.is_(True))
        .values(is_current=False)
    )
    session.execute(
        sa_insert(Artifact.__table__).values(
            id=artifact_id,
            project_id=document.project_id,
            kind="parse",
            key=document_id,
            content_hash=hashlib.sha256(f"{document.file_sha256}:{parser_version}".encode()).hexdigest(),
            validity_key=hashlib.sha256(f"{document.file_sha256}:{parser_version}".encode()).hexdigest(),
            validated_at=now,
            is_current=True,
            metadata_json=_parse_artifact_metadata(
                parsed,
                page_count=len(page_rows),
                block_count=len(block_rows),
                evidence_count=len(fts_rows),
                new_evidence_count=len(evidence_rows),
                superseded_count=len(stale_ids),
                run_id=run_id,
                parse_run_id=parse_run_id,
            ),
            created_at=now,
        )
    )
    return {
        "parse_run_id": parse_run_id,
        "artifact_id": artifact_id,
        "pages": len(page_rows),
        "blocks": len(block_rows),
        "evidence": len(fts_rows),
        "new_evidence": len(evidence_rows),
        "superseded": len(stale_ids),
        "quality": document.quality,
        "text_layer_ratio": float(parsed.get("text_layer_ratio", 0.0)),
    }


def parse_document(session: Session, settings: Settings, document_id: str, run_id: str | None = None) -> dict[str, Any]:
    path = document_path(session, settings, document_id)
    try:
        parsed = parse_sync(path)
    except PermissionError as exc:
        mark_parse_failed(session, document_id, "PDF_ENCRYPTED")
        raise CoScienceError("PDF_ENCRYPTED", scope={"document_id": document_id}) from exc
    except ValueError as exc:
        mark_parse_failed(session, document_id, "PDF_CORRUPTED")
        raise CoScienceError("PDF_CORRUPTED", detail={"reason": str(exc)[:120]}, scope={"document_id": document_id}) from exc

    fidelity_failure = _fidelity_failure(parsed, document_id)
    if fidelity_failure is not None:
        raise fidelity_failure
    result = persist_parse(session, settings, document_id, parsed, run_id=run_id)
    if parsed.get("quality") == "no_text_layer":
        result["warning"] = {"code": "PDF_NO_TEXT_LAYER", "message": "该 PDF 无文本层，已降级为仅可人工翻阅。"}
    return result
