"""Focused regressions for the retrieval, query-text and numeric refactor.

Each behavior in this file is written RED-first against the pre-refactor
implementation. Public entry points stay importable; the new helper modules
are locked in here as well so extraction cannot silently move the API.
"""

from __future__ import annotations

import re
from collections.abc import Iterator

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session, sessionmaker

from app.db import ensure_fts
from app.models import Base, Block, Document, Evidence, NegativeCheck, Project, RetrievalTrace
from app.services import numeric, query_expansion, retrieval

# ---------------------------------------------------------------------------
# fixtures and seed helpers
# ---------------------------------------------------------------------------


@pytest.fixture()
def db() -> Iterator[Session]:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    ensure_fts(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as session:
        yield session
    engine.dispose()


def _seed(
    session: Session,
    *,
    project_id: str = "p1",
    quotes: dict[str, list[str]] | None = None,
) -> None:
    quotes = quotes or {
        "doc1": ["样本 96 名参与者", "method 方法 实验"],
        "doc2": ["另一篇样本 方法"],
    }
    session.add(Project(id=project_id, name=project_id))
    for index, (document_id, document_quotes) in enumerate(quotes.items(), start=1):
        session.add(
            Document(
                id=document_id,
                project_id=project_id,
                paper_no=f"P{index}",
                title=f"Title {index}",
                file_sha256=f"{index:064d}",
                stored_path=f"/tmp/{document_id}.pdf",
                page_count=1,
            )
        )
        block_id = f"block_{document_id}"
        session.add(
            Block(
                id=block_id,
                document_id=document_id,
                page_id=f"page_{document_id}",
                page_index=0,
                block_no=1,
                reading_order=1,
                text=" ".join(document_quotes),
                section="results",
                indexed=True,
            )
        )
        for evidence_index, quote in enumerate(document_quotes):
            session.add(
                Evidence(
                    id=f"EV-{document_id}-{evidence_index}",
                    project_id=project_id,
                    document_id=document_id,
                    block_id=block_id,
                    page_id=f"page_{document_id}",
                    page_index=0,
                    quote_raw=quote,
                    quote_norm=quote.lower(),
                    quote_hash=f"hash-{document_id}-{evidence_index}",
                    bbox_json=[0.0, 0.0, 1.0, 1.0],
                    char_start=0,
                    char_end=len(quote),
                    state="active",
                )
            )
    session.flush()


def _trace_count(session: Session) -> int:
    return int(session.execute(select(func.count()).select_from(RetrievalTrace)).scalar() or 0)


# ---------------------------------------------------------------------------
# 1) paper references next to Chinese text
# ---------------------------------------------------------------------------


def test_paper_reference_lookaround_is_ascii_safe() -> None:
    from app.services.retrieval_text import strip_paper_references

    assert "P1" not in strip_paper_references("P1的参与者有多少？")
    assert "P2" not in strip_paper_references("比较P2和P3的样本量")
    assert "P3" not in strip_paper_references("比较P2和P3的样本量")
    # Longer identifiers are not paper references and must survive untouched.
    assert "P123" in strip_paper_references("P123 的样本量")
    assert "PDF1" in strip_paper_references("PDF1 的内容")


def test_clean_question_recognizes_paper_refs_touching_chinese() -> None:
    assert "P1" not in query_expansion.clean_question("P1的参与者有多少？")
    cleaned = query_expansion.clean_question("比较P2和P3的样本量")
    assert "P2" not in cleaned and "P3" not in cleaned
    assert "P123" in query_expansion.clean_question("P123 的样本量")
    assert "PDF1" in query_expansion.clean_question("PDF1 的内容")


def test_expand_local_never_uses_paper_numbers_as_terms() -> None:
    for question in ("P1的参与者有多少？", "比较P2和P3的样本量"):
        keywords = query_expansion.expand_local(question)
        assert not any(re.fullmatch(r"P\d+", keyword) for keyword in keywords), keywords
    # P123 is not a paper reference (refs are P1..P99); the review spec keeps
    # long identifiers as retrieval terms instead of discarding them.
    assert "P123" in query_expansion.expand_local("P123 的样本量")
    assert any("participants" in keyword for keyword in query_expansion.expand_local("P1的参与者有多少？"))
    assert "样本" in query_expansion.expand_local("比较P2和P3的样本量")


def test_keywords_for_query_strips_cjk_adjacent_refs_only() -> None:
    assert "P1" not in retrieval.keywords_for_query("P1的参与者有多少？")
    keywords = retrieval.keywords_for_query("比较P2和P3的样本量")
    assert all("P2" not in keyword and "P3" not in keyword for keyword in keywords), keywords
    assert "样本量" in keywords


# ---------------------------------------------------------------------------
# 2) numeric unit boundaries
# ---------------------------------------------------------------------------


def test_mass_and_time_units_are_not_millions() -> None:
    assert numeric._values("5 mg/kg/min/m") == [(5.0, "")]
    assert numeric._values("5 mg") == [(5.0, "")]
    assert numeric._values("5 min") == [(5.0, "")]
    assert not numeric.verify_numbers("共有 5 million 名参与者", ["剂量为 5 mg/kg/min/m"]).ok


def test_standalone_million_units_keep_existing_semantics() -> None:
    assert numeric._values("5 m") == [(5_000_000.0, "")]
    assert numeric._values("5M") == [(5_000_000.0, "")]
    assert numeric._values("5 million") == [(5_000_000.0, "")]
    assert numeric.verify_numbers("样本为5 million名", ["样本为5000000名"]).ok


# ---------------------------------------------------------------------------
# 3) empty document scope must never fall back to the whole project
# ---------------------------------------------------------------------------


def test_search_empty_document_scope_returns_nothing(db: Session) -> None:
    _seed(db)
    payload = retrieval.search(db, project_id="p1", query="样本", document_ids=[])
    assert payload["results"] == []
    trace = db.get(RetrievalTrace, payload["trace_id"])
    assert trace is not None
    assert trace.filters_json["document_ids"] == []


def test_search_keeps_project_isolation_and_document_filter(db: Session) -> None:
    _seed(db)
    _seed(db, project_id="p2", quotes={"doc9": ["样本 96 名参与者"]})

    payload = retrieval.search(db, project_id="p1", query="样本", document_ids=["doc2"])
    assert {item["document_id"] for item in payload["results"]} == {"doc2"}

    project_only = retrieval.search(db, project_id="p1", query="样本")
    assert {item["document_id"] for item in project_only["results"]} <= {"doc1", "doc2"}


def test_search_rrf_empty_document_scope_returns_nothing(db: Session) -> None:
    _seed(db)
    payload = retrieval.search_rrf(
        db,
        project_id="p1",
        question="样本",
        keywords=["参与者"],
        document_ids=[],
    )
    assert payload["results"] == []
    assert payload["routes"] == []
    trace = db.get(RetrievalTrace, payload["trace_id"])
    assert trace is not None
    assert trace.filters_json["document_ids"] == []


def test_candidate_helper_respects_empty_scope(db: Session) -> None:
    from app.services.retrieval_candidates import collect_candidates

    _seed(db)
    candidates = collect_candidates(db, project_id="p1", query="样本", document_ids=[])
    assert candidates.strategy == "none"
    assert candidates.rows == ()


# ---------------------------------------------------------------------------
# 4) per-paper quota and RRF route de-duplication
# ---------------------------------------------------------------------------


def test_search_applies_per_document_quota(db: Session) -> None:
    _seed(
        db,
        quotes={
            "doc1": [f"样本 {index}" for index in range(5)],
            "doc2": [f"样本 {index}" for index in range(3)],
        },
    )
    payload = retrieval.search(db, project_id="p1", query="样本", limit=8, per_document=2)
    counts: dict[str, int] = {}
    for item in payload["results"]:
        counts[item["document_id"]] = counts.get(item["document_id"], 0) + 1
    assert counts == {"doc1": 2, "doc2": 2}


def test_search_rrf_deduplicates_identical_keyword_routes(db: Session) -> None:
    _seed(db)
    payload = retrieval.search_rrf(db, project_id="p1", question="方法", keywords=["实验", "实验"], limit=5)
    assert payload["routes"] == ["original", "kw:实验"]
    experiment_traces = db.execute(select(RetrievalTrace).where(RetrievalTrace.query == "实验")).scalars().all()
    assert len(experiment_traces) == 1


def test_rrf_helpers_are_importable_and_pure() -> None:
    from app.services.retrieval_rrf import fuse_route_ranks, route_queries

    assert route_queries("反馈", ["方法", "方法", "反馈", " method "]) == [
        ("original", "反馈"),
        ("kw:方法", "方法"),
        ("kw:method", "method"),
    ]
    fusion = fuse_route_ranks({"original": {"e1": 1, "e2": 2}, "vector": {"e2": 1}})
    assert fusion.keyword_scores["e1"] == pytest.approx(1 / 61)
    assert fusion.scores["e2"] == pytest.approx(1 / 62 + 1 / 61)
    assert fusion.vector_scores["e2"] == pytest.approx(1 / 61)


# ---------------------------------------------------------------------------
# 5) negative check: compute once, persist one final claim-linked row
# ---------------------------------------------------------------------------


def test_negative_check_reuses_result_and_links_single_row(db: Session) -> None:
    _seed(db)
    first = retrieval.negative_check(db, "p1", "doc1", ["method", "方法", "method"])
    assert first["hit_count"] == 1
    traces_after_first = _trace_count(db)
    assert traces_after_first == 2  # duplicate keyword normalised to one search

    second = retrieval.negative_check(db, "p1", "doc1", ["method", "方法", "method"], claim_id="clm-1")
    assert second["negative_check_id"] == first["negative_check_id"]
    assert second["hit_count"] == 1
    assert _trace_count(db) == traces_after_first

    rows = db.execute(select(NegativeCheck)).scalars().all()
    assert len(rows) == 1
    assert rows[0].claim_id == "clm-1"
    assert rows[0].hit_count == 1


def test_negative_check_accepts_precomputed_result_without_extra_search(db: Session) -> None:
    _seed(db)
    result = retrieval.negative_check_result(db, "p1", "doc1", ["method"])
    assert result.hit_count == 1
    traces_after_compute = _trace_count(db)

    payload = retrieval.negative_check(db, "p1", "doc1", ["method"], claim_id="clm-2", result=result)
    assert payload["hit_count"] == 1
    assert _trace_count(db) == traces_after_compute
    rows = db.execute(select(NegativeCheck)).scalars().all()
    assert len(rows) == 1
    assert rows[0].claim_id == "clm-2"


def test_negative_check_reuses_zero_hit_superset_for_slot_label(db: Session) -> None:
    _seed(db, quotes={"doc1": ["参与者 96 名，研究采用问卷调查。"]})
    wide = retrieval.negative_check(db, "p1", "doc1", ["方法", "实验", "method", "experiment"])
    assert wide["hit_count"] == 0
    traces_after_wide = _trace_count(db)

    # The slot label alone is a subset of the wide keyword set. A zero-hit
    # superset proves the subset has zero hits, so it must not search or write
    # another row just to be linked to the claim afterwards.
    narrow = retrieval.negative_check(db, "p1", "doc1", ["method"])
    assert narrow["negative_check_id"] == wide["negative_check_id"]
    assert narrow["hit_count"] == 0
    assert _trace_count(db) == traces_after_wide

    linked = retrieval.negative_check(db, "p1", "doc1", ["方法", "实验", "method", "experiment"], claim_id="clm-3")
    assert linked["negative_check_id"] == wide["negative_check_id"]
    assert _trace_count(db) == traces_after_wide
    rows = db.execute(select(NegativeCheck)).scalars().all()
    assert len(rows) == 1
    assert rows[0].claim_id == "clm-3"


# ---------------------------------------------------------------------------
# 6) vector route degrades on an empty scope instead of embedding the project
# ---------------------------------------------------------------------------


def test_vector_empty_scope_does_not_embed(db: Session, tmp_path) -> None:
    from app.config import Settings
    from app.services import vector_index

    _seed(db)
    settings = Settings(data_dir=tmp_path / "data", log_dir=tmp_path / "logs", vector_search=True)
    calls = {"count": 0}

    def embed(texts: list[str]) -> list[list[float]]:
        calls["count"] += 1
        return [[1.0, 0.0] for _ in texts]

    vector_index.set_embedder_for_tests(embed)
    try:
        result = vector_index.vector_rank(db, settings, project_id="p1", question="样本", document_ids=[])
        assert result["ready"] is False
        assert result["ids"] == []
        assert calls["count"] == 0

        stats = vector_index.ensure_vectors(db, settings, project_id="p1", document_ids=[])
        assert stats == {"embedded": 0, "reused": 0}
        assert calls["count"] == 0
    finally:
        vector_index.set_embedder_for_tests(None)
