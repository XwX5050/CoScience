"""Local retrieval: FTS5 trigram with a bounded LIKE fallback for 1-2 char queries.

Query-text recognition, candidate retrieval and RRF fusion live in small helper
modules; this file keeps the public entry points and trace/evidence assembly.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..ids import new_id
from ..models import Block, Document, Evidence, NegativeCheck, Page, RetrievalTrace
from .page_filters import PagePosition, cover_page, evidence_allowed
from .retrieval_candidates import (
    EvidenceContext,
    apply_per_document_quota,
    collect_candidates,
    empty_scope,
    fts_query,
    like_pattern,
    load_evidence_context,
)
from .retrieval_rrf import fuse_route_ranks, rank_key, route_queries
from .retrieval_text import CJK as CJK
from .retrieval_text import PAPER_REF as PAPER_REF
from .retrieval_text import STOP_PHRASES as STOP_PHRASES
from .retrieval_text import keywords_for_query as keywords_for_query

_fts_query = fts_query
_like_pattern = like_pattern

SECTION_WEIGHT = {
    "abstract": 3.0,
    "introduction": 2.0,
    "methods": 2.0,
    "results": 2.5,
    "discussion": 2.0,
    "conclusion": 2.5,
    "limitation": 2.0,
}
_NEGATIVE_CHECK_CACHE = "retrieval.negative_check"


def _write_trace(
    session: Session,
    *,
    project_id: str,
    run_id: str | None,
    query: str,
    document_ids: list[str] | None,
    candidates: list[Any],
    strategy: str,
    filtered: dict[str, int] | None = None,
    excluded_by_reason: dict[str, int] | None = None,
) -> RetrievalTrace:
    filters: dict[str, Any] = {"document_ids": document_ids or [], "filtered": filtered or {}}
    if excluded_by_reason is not None:
        filters["excluded_by_reason"] = excluded_by_reason
    trace = RetrievalTrace(
        id=new_id("rt"),
        project_id=project_id,
        run_id=run_id,
        query=query,
        filters_json=filters,
        candidates_json=candidates,
        strategy=strategy,
    )
    session.add(trace)
    return trace


def _evidence_filter_reason(
    *,
    block: Block,
    position: PagePosition | None,
    positions: list[PagePosition],
    page_index: int,
    document_id: str,
    allow_caption: bool = False,
) -> str | None:
    if position is not None and page_index == 0 and cover_page(position.page_text):
        return "cover_page"
    if not evidence_allowed(
        block_kind=block.kind,
        block_type=block.block_type,
        section=block.section,
        text=block.text or "",
        position=position,
        positions=positions,
        document_id=document_id,
        allow_caption=allow_caption,
    ):
        return "furniture_or_heading"
    return None


def _filter_reason(context: EvidenceContext, evidence: Evidence) -> str | None:
    block = context.blocks.get(evidence.block_id)
    if block is None:
        return "missing_block"
    return _evidence_filter_reason(
        block=block,
        position=context.positions.get(evidence.block_id),
        positions=list(context.positions.values()),
        page_index=evidence.page_index,
        document_id=evidence.document_id,
    )


def _active_scope_ids(session: Session, *, project_id: str, document_ids: list[str] | None) -> list[str]:
    """Document ids the candidate SQL may touch: project docs that are not deleted.

    Filtering after the candidate query is too late: a deleted document with many
    matches can fill the candidate window and hide active evidence entirely.
    """
    active = set(
        session.execute(
            select(Document.id).where(Document.project_id == project_id, Document.deleted_at.is_(None))
        ).scalars()
    )
    if document_ids is None:
        return list(active)
    return [document_id for document_id in document_ids if document_id in active]


def search(
    session: Session,
    *,
    project_id: str,
    query: str,
    document_ids: list[str] | None = None,
    limit: int = 12,
    per_document: int = 4,
    run_id: str | None = None,
) -> dict[str, Any]:
    query = (query or "").strip()
    if not query:
        return {"strategy": "none", "results": [], "trace_id": None}
    candidate_limit = min(400, max(limit * 4, 48))
    scope_ids = _active_scope_ids(session, project_id=project_id, document_ids=document_ids)
    strategy = "none"
    scored: list[tuple[float, Evidence]] = []
    filtered: dict[str, int] = {}
    seen: set[str] = set()
    merged_blocks: dict[str, Block] = {}
    merged_documents: dict[str, Document] = {}
    merged_page_texts: dict[str, str] = {}
    merged_positions: dict[str, PagePosition] = {}
    merged_sections: dict[str, str | None] = {}
    batches: list[tuple[list[tuple[str, float]], EvidenceContext]] = []
    active_document_ids: set[str] = set()
    for offset in (0, candidate_limit):
        candidates = collect_candidates(
            session,
            project_id=project_id,
            query=query,
            document_ids=scope_ids,
            limit=candidate_limit,
            offset=offset,
        )
        if strategy == "none" and candidates.strategy != "none":
            strategy = candidates.strategy
        rows = [(evidence_id, score) for evidence_id, score in candidates.rows if evidence_id not in seen]
        if not rows:
            break
        seen.update(evidence_id for evidence_id, _ in rows)
        context = load_evidence_context(
            session,
            project_id=project_id,
            evidence_ids=[evidence_id for evidence_id, _ in rows],
        )
        active_document_ids = context.active_document_ids
        merged_blocks.update(context.blocks)
        merged_documents.update(context.documents)
        merged_page_texts.update(context.page_texts)
        merged_positions.update(context.positions)
        merged_sections.update(context.sections)
        batches.append((rows, context))
        merged = EvidenceContext(
            evidence={},
            documents=merged_documents,
            sections=merged_sections,
            active_document_ids=active_document_ids,
            blocks=merged_blocks,
            page_texts=merged_page_texts,
            positions=merged_positions,
        )
        scored = []
        filtered = {}
        for batch_rows, batch_context in batches:
            for evidence_id, score in batch_rows:
                evidence = batch_context.evidence.get(evidence_id)
                if evidence is None or evidence.state != "active":
                    continue
                if document_ids and evidence.document_id not in document_ids:
                    continue
                if evidence.document_id not in active_document_ids:
                    continue
                reason = _filter_reason(merged, evidence)
                if reason is not None:
                    filtered[reason] = filtered.get(reason, 0) + 1
                    continue
                weight = SECTION_WEIGHT.get(merged.sections.get(evidence.block_id) or "", 1.0)
                # bm25 is negative-is-better; normalise into a positive rank score.
                scored.append((weight - score, evidence))
        if len(apply_per_document_quota(scored, per_document=per_document, limit=limit)) >= limit:
            break

    if not scored:
        trace = _write_trace(
            session,
            project_id=project_id,
            run_id=run_id,
            query=query,
            document_ids=document_ids,
            candidates=[],
            strategy=strategy,
            filtered=filtered,
        )
        return {"strategy": strategy, "results": [], "trace_id": trace.id}

    scored.sort(key=lambda item: item[0], reverse=True)
    selected = apply_per_document_quota(scored, per_document=per_document, limit=limit)
    results = [
        {
            "evidence_id": evidence.id,
            "document_id": evidence.document_id,
            "paper_no": merged_documents[evidence.document_id].paper_no if evidence.document_id in merged_documents else "",
            "title": merged_documents[evidence.document_id].title if evidence.document_id in merged_documents else "",
            "page_index": evidence.page_index,
            "page_number": evidence.page_index + 1,
            "bbox": evidence.bbox_json,
            "quote": evidence.quote_raw,
            "section": merged_sections.get(evidence.block_id),
            "state": evidence.state,
        }
        for evidence in selected
    ]
    trace = _write_trace(
        session,
        project_id=project_id,
        run_id=run_id,
        query=query,
        document_ids=document_ids,
        candidates=[{"evidence_id": item["evidence_id"], "document_id": item["document_id"]} for item in results],
        strategy=strategy,
        filtered=filtered,
    )
    return {"strategy": strategy, "results": results, "trace_id": trace.id}


def _document_evidence_rows(
    session: Session,
    project_id: str,
    document_id: str,
) -> tuple[list[tuple[Evidence, Block]], dict[str, PagePosition], list[PagePosition]]:
    rows = session.execute(
        select(Evidence, Block)
        .join(Block, Evidence.block_id == Block.id)
        .join(Document, Document.id == Evidence.document_id)
        .where(
            Evidence.project_id == project_id,
            Evidence.document_id == document_id,
            Evidence.state == "active",
            Block.indexed.is_(True),
            Document.project_id == project_id,
            Document.deleted_at.is_(None),
        )
        .order_by(Evidence.page_index, Evidence.char_start)
    ).all()
    if not rows:
        return [], {}, []
    pages = {
        page.id: page
        for page in session.execute(
            select(Page).where(Page.id.in_({evidence.page_id for evidence, _ in rows}))
        ).scalars().all()
    }
    positions = {}
    for evidence, block in rows:
        page = pages.get(evidence.page_id)
        positions[evidence.id] = PagePosition(
            page.pdf_page_index if page is not None else block.page_index,
            block.text or "",
            tuple(block.bbox_json) if block.bbox_json else None,
            page.height if page is not None else None,
            (page.text or "") if page is not None else "",
            evidence.document_id,
        )
    return list(rows), positions, list(positions.values())


def candidates_for_document(
    session: Session,
    project_id: str,
    document_id: str,
    limit: int = 12,
    run_id: str | None = None,
    record_trace: bool = True,
) -> list[Evidence]:
    rows, positions, all_positions = _document_evidence_rows(session, project_id, document_id)
    if not rows:
        if record_trace:
            _write_trace(
                session,
                project_id=project_id,
                run_id=run_id,
                query="",
                document_ids=[document_id],
                candidates=[],
                strategy="document_candidates",
                excluded_by_reason={},
            )
        return []
    buckets: dict[str, list[Evidence]] = {}
    excluded: dict[str, int] = {}
    for evidence, block in rows:
        reason = _evidence_filter_reason(
            block=block,
            position=positions[evidence.id],
            positions=all_positions,
            page_index=evidence.page_index,
            document_id=evidence.document_id,
        )
        if reason is not None:
            excluded[reason] = excluded.get(reason, 0) + 1
            continue
        buckets.setdefault(block.section or "body", []).append(evidence)
    priority = ["abstract", "introduction", "methods", "results", "discussion", "conclusion", "limitation", "body"]
    selected: list[Evidence] = []
    seen: set[str] = set()
    # Round-robin across sections so limitations and conclusions are not truncated.
    while len(selected) < limit:
        progressed = False
        for section in priority:
            bucket = buckets.get(section, [])
            if not bucket:
                continue
            candidate = bucket.pop(0)
            if candidate.id in seen:
                continue
            seen.add(candidate.id)
            selected.append(candidate)
            progressed = True
            if len(selected) >= limit:
                break
        if not progressed:
            break
    if record_trace:
        _write_trace(
            session,
            project_id=project_id,
            run_id=run_id,
            query="",
            document_ids=[document_id],
            candidates=[
                {"evidence_id": evidence.id, "document_id": evidence.document_id} for evidence in selected
            ],
            strategy="document_candidates",
            excluded_by_reason=excluded,
        )
    return selected


def filtered_evidence_with_kinds(
    session: Session,
    project_id: str,
    document_id: str,
    *,
    allow_caption: bool = False,
) -> list[tuple[Evidence, str]]:
    rows, positions, all_positions = _document_evidence_rows(session, project_id, document_id)
    filtered: list[tuple[Evidence, str]] = []
    for evidence, block in rows:
        reason = _evidence_filter_reason(
            block=block,
            position=positions[evidence.id],
            positions=all_positions,
            page_index=evidence.page_index,
            document_id=evidence.document_id,
            allow_caption=allow_caption,
        )
        if reason is None:
            filtered.append((evidence, block.kind or "text"))
    return filtered


@dataclass(frozen=True)
class NegativeCheckResult:
    """Reusable result of one negative-check computation."""

    keywords: tuple[str, ...]
    evidence_ids: tuple[str, ...]
    hit_count: int
    strategies: tuple[str, ...] = ()


def _normalise_keywords(keywords: list[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for keyword in keywords:
        value = (keyword or "").strip()
        if not value or value in seen:
            continue
        seen.add(value)
        result.append(value)
    return result


def negative_check_result(
    session: Session,
    project_id: str,
    document_id: str | None,
    keywords: list[str],
    limit: int = 5,
) -> NegativeCheckResult:
    """Compute the unique evidence hits once without persisting a check row."""
    normalized = _normalise_keywords(keywords)
    seen: set[str] = set()
    evidence_ids: list[str] = []
    strategies: list[str] = []
    for keyword in normalized:
        payload = search(
            session,
            project_id=project_id,
            query=keyword,
            document_ids=[document_id] if document_id else None,
            limit=limit,
        )
        strategies.append(payload["strategy"])
        for item in payload["results"]:
            if item["evidence_id"] not in seen:
                seen.add(item["evidence_id"])
                evidence_ids.append(item["evidence_id"])
    return NegativeCheckResult(
        keywords=tuple(normalized),
        evidence_ids=tuple(evidence_ids),
        hit_count=len(evidence_ids),
        strategies=tuple(strategies),
    )


def _zero_hit_superset(entry: dict[str, Any], keywords: list[str]) -> bool:
    result = entry.get("result")
    return bool(result is not None and result.hit_count == 0 and set(keywords) <= set(result.keywords))


def _cached_check_row(session: Session, row_id: str | None) -> NegativeCheck | None:
    if not row_id:
        return None
    # populate_existing bypasses the identity map: a row rolled back or removed
    # by another session must not be returned as if it still existed.
    return session.get(NegativeCheck, row_id, populate_existing=True)


def negative_check(
    session: Session,
    project_id: str,
    document_id: str | None,
    keywords: list[str],
    claim_id: str | None = None,
    *,
    result: NegativeCheckResult | None = None,
) -> dict[str, Any]:
    """Persist the final claim-linked check, reusing an earlier computation.

    Analysis can call this twice for the same claim; the session-scoped cache
    keeps the search and the NegativeCheck row single, then attaches the claim
    to that row. A zero-hit wider keyword set also proves every subset has zero
    hits, so the summary slot-label probe reuses it instead of searching again.
    Callers that already computed a result can pass it in.

    Cached rows are keyed per claim (``None`` for an unclaimed computation), so
    claim A -> B -> A never rewrites B's row, and a subset keyword alias copies
    the result map instead of sharing one entry's mutable row state.
    """
    normalized = _normalise_keywords(keywords)
    cache: dict[tuple[str, str, tuple[str, ...]], dict[str, Any]] = session.info.setdefault(_NEGATIVE_CHECK_CACHE, {})
    key = (project_id, document_id or "", tuple(normalized))
    entry = cache.get(key)
    if result is None:
        if entry is not None:
            result = entry["result"]
        else:
            for cached_key, cached_entry in cache.items():
                if cached_key[0] != key[0] or cached_key[1] != key[1]:
                    continue
                if _zero_hit_superset(cached_entry, normalized):
                    # Alias only the computation; row bookkeeping belongs to
                    # each keyword key and must never be shared.
                    entry = {"result": cached_entry["result"], "rows": dict(cached_entry.get("rows", {}))}
                    cache[key] = entry
                    result = entry["result"]
                    break
            else:
                result = negative_check_result(session, project_id, document_id, normalized)
                entry = {"result": result, "rows": {}}
                cache[key] = entry
    elif entry is None:
        entry = {"result": result, "rows": {}}
        cache[key] = entry
    else:
        entry["result"] = result
        entry.setdefault("rows", {})

    rows: dict[str | None, str] = entry["rows"]
    claim_key = claim_id or None
    row = _cached_check_row(session, rows.get(claim_key))
    if row is None and claim_key in rows:
        rows.pop(claim_key, None)
    if row is not None and claim_key is None and row.claim_id is not None:
        # Another alias bound this row to a claim after the unclaimed lookup
        # was cached. It is no longer reusable as an unclaimed result.
        row = None
        rows.pop(None, None)
    if claim_id and row is None:
        # Attach to the unclaimed row created by the earlier analysis pass.
        unclaimed_id = rows.get(None)
        unclaimed = _cached_check_row(session, unclaimed_id)
        if unclaimed is not None and unclaimed.claim_id is None:
            row = unclaimed
        if unclaimed_id:
            rows.pop(None, None)
    if row is not None and claim_id and row.claim_id not in (None, claim_id):
        # The mapped row belongs to a different claim: never relabel it.
        row = None
        rows.pop(claim_key, None)

    if row is not None:
        row.hit_count = result.hit_count
        if claim_id:
            row.claim_id = claim_id
            rows[claim_key] = row.id
    else:
        row = NegativeCheck(
            id=new_id("nc"),
            project_id=project_id,
            claim_id=claim_id,
            document_id=document_id,
            scope_json={"document_id": document_id},
            query_json={"keywords": normalized},
            hit_count=result.hit_count,
        )
        session.add(row)
        session.flush()
        rows[claim_key] = row.id
    return {"negative_check_id": row.id, "hit_count": result.hit_count}


def search_multi(
    session: Session,
    *,
    project_id: str,
    question: str,
    document_ids: list[str] | None = None,
    limit: int = 12,
    per_document: int = 3,
    run_id: str | None = None,
) -> dict[str, Any]:
    keywords = keywords_for_query(question) or [question.strip()]
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    strategy = "none"
    trace_ids: list[str] = []
    for keyword in keywords:
        payload = search(
            session,
            project_id=project_id,
            query=keyword,
            document_ids=document_ids,
            limit=limit,
            per_document=per_document,
            run_id=run_id,
        )
        if not payload["results"] and CJK.search(keyword) and len(keyword) >= 3:
            # Chinese has no spaces and FTS5 trigram needs a contiguous match.
            # Fall back to the leading bigrams so synonyms like 样本量 -> 样本 work.
            for start in range(min(3, max(1, len(keyword) - 1))):
                fallback = search(
                    session,
                    project_id=project_id,
                    query=keyword[start : start + 2],
                    document_ids=document_ids,
                    limit=limit,
                    per_document=per_document,
                    run_id=run_id,
                )
                if fallback["results"]:
                    payload = fallback
                    break
        strategy = payload["strategy"]
        if payload.get("trace_id"):
            trace_ids.append(payload["trace_id"])
        for item in payload["results"]:
            if item["evidence_id"] in seen:
                continue
            seen.add(item["evidence_id"])
            merged.append(item)
        if len(merged) >= limit:
            break
    return {"strategy": strategy, "results": merged[:limit], "keywords": keywords, "trace_ids": trace_ids}


def search_rrf(
    session: Session,
    *,
    project_id: str,
    question: str,
    keywords: list[str],
    document_ids: list[str] | None = None,
    limit: int = 12,
    per_document: int = 4,
    run_id: str | None = None,
    rewrite_source: str = "local",
    degraded_reason: str | None = None,
    vector_ids: list[str] | None = None,
    vector_ready: bool = False,
    vector_reason: str | None = None,
) -> dict[str, Any]:
    """Fuse original and expanded queries with Reciprocal Rank Fusion.

    Routes are ranked independently; RRF uses ranks only (never mixing FTS bm25
    with other scores). Project/document isolation and per-paper quota are
    applied after fusion.
    """
    question = question or ""
    routes = [] if empty_scope(document_ids) else route_queries(question, keywords)
    route_ranks: dict[str, dict[str, int]] = {}
    route_strategies: dict[str, str] = {}
    if vector_ids and not empty_scope(document_ids):
        route_ranks["vector"] = {evidence_id: rank for rank, evidence_id in enumerate(vector_ids, start=1)}
        route_strategies["vector"] = "cosine"
    for name, query in routes:
        payload = search(
            session,
            project_id=project_id,
            query=query,
            document_ids=document_ids,
            limit=80,
            per_document=60,
            run_id=run_id,
        )
        ids = [item["evidence_id"] for item in payload["results"]]
        if not ids:
            continue
        route_strategies[name] = payload["strategy"]
        route_ranks[name] = {evidence_id: rank for rank, evidence_id in enumerate(ids, start=1)}

    fusion = fuse_route_ranks(route_ranks)
    scores = fusion.scores
    if not scores:
        trace = RetrievalTrace(
            id=new_id("rt"),
            project_id=project_id,
            run_id=run_id,
            query=question,
            filters_json={
                "document_ids": document_ids or [],
                "keywords": keywords,
                "routes": list(route_ranks),
                "rewrite_source": rewrite_source,
                "degraded_reason": degraded_reason,
                "vector_ready": vector_ready,
                "vector_reason": vector_reason,
            },
            candidates_json=[],
            strategy="rrf",
        )
        session.add(trace)
        return {
            "strategy": "rrf",
            "results": [],
            "keywords": keywords,
            "original_query": question,
            "rewrite_source": rewrite_source,
            "degraded_reason": degraded_reason,
            "routes": [],
            "vector_ready": vector_ready,
            "vector_reason": vector_reason,
            "trace_id": trace.id,
        }

    context = load_evidence_context(session, project_id=project_id, evidence_ids=list(scores))
    scored: list[tuple[tuple[int, float, float], Evidence]] = []
    filtered: dict[str, int] = {}
    for evidence_id in scores:
        evidence = context.evidence.get(evidence_id)
        if evidence is None or evidence.state != "active":
            continue
        if document_ids and evidence.document_id not in document_ids:
            continue
        document = context.documents.get(evidence.document_id)
        if document is None or document.deleted_at is not None:
            continue
        reason = _filter_reason(context, evidence)
        if reason is not None:
            filtered[reason] = filtered.get(reason, 0) + 1
            continue
        section = context.sections.get(evidence.block_id)
        # Section weight is a tiny tie-breaker, not a score added to FTS.
        key = rank_key(
            evidence_id,
            keyword_scores=fusion.keyword_scores,
            vector_scores=fusion.vector_scores,
            section_weight=SECTION_WEIGHT.get(section or "", 1.0),
        )
        scored.append((key, evidence))
    scored.sort(key=lambda item: item[0], reverse=True)

    selected = apply_per_document_quota(scored, per_document=per_document, limit=limit)
    results = []
    for evidence in selected:
        document = context.documents.get(evidence.document_id)
        route_hits = {name: ranks[evidence.id] for name, ranks in route_ranks.items() if evidence.id in ranks}
        results.append(
            {
                "evidence_id": evidence.id,
                "document_id": evidence.document_id,
                "paper_no": document.paper_no if document else "",
                "title": document.title if document else "",
                "page_index": evidence.page_index,
                "page_number": evidence.page_index + 1,
                "bbox": evidence.bbox_json,
                "quote": evidence.quote_raw,
                "section": context.sections.get(evidence.block_id),
                "state": evidence.state,
                "rrf_score": round(scores[evidence.id], 6),
                "route_ranks": route_hits,
            }
        )
    trace = RetrievalTrace(
        id=new_id("rt"),
        project_id=project_id,
        run_id=run_id,
        query=question,
        filters_json={
            "document_ids": document_ids or [],
            "keywords": keywords,
            "routes": list(route_ranks),
            "route_strategies": route_strategies,
            "rewrite_source": rewrite_source,
            "degraded_reason": degraded_reason,
            "vector_ready": vector_ready,
            "vector_reason": vector_reason,
            "filtered": filtered,
        },
        candidates_json=results,
        strategy="rrf",
    )
    session.add(trace)
    return {
        "strategy": "rrf",
        "results": results,
        "keywords": keywords,
        "original_query": question,
        "rewrite_source": rewrite_source,
        "degraded_reason": degraded_reason,
        "routes": list(route_ranks),
        "vector_ready": vector_ready,
        "vector_reason": vector_reason,
        "trace_id": trace.id,
    }
