"""Review-round edges: numeric magnitude termination, vector fallback stats, deleted-document candidates.

Three remaining review boundaries are pinned here:

1. A standalone m/M means million only when the token terminates at the end of
   the text, whitespace or sentence punctuation. Compound SI continuations
   (m⁻¹, m⁴, mµ, mμ, m^2, mg, min, ...) keep the plain number.
2. Every vector_rank degradation branch, including the exception fallback,
   reports embedded=0 and reused=0.
3. collect_candidates excludes soft-deleted documents when called directly
   without a document scope, instead of trusting search-layer prefiltering.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterator

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.db import ensure_fts
from app.models import Base, Block, Document, Evidence, Project
from app.services import numeric, vector_index
from app.services.retrieval_candidates import collect_candidates


@pytest.fixture()
def db() -> Iterator[Session]:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    ensure_fts(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as session:
        yield session
    engine.dispose()


def _add_document(
    session: Session,
    document_id: str,
    paper_no: str,
    quotes: list[str],
    *,
    project_id: str = "p1",
    deleted: bool = False,
) -> None:
    if session.get(Project, project_id) is None:
        session.add(Project(id=project_id, name=project_id))
        session.flush()
    session.add(
        Document(
            id=document_id,
            project_id=project_id,
            paper_no=paper_no,
            title=paper_no,
            file_sha256=f"{document_id:0<64}"[:64],
            stored_path=f"/tmp/{document_id}.pdf",
            page_count=1,
            deleted_at=dt.datetime.now(dt.UTC) if deleted else None,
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
            text=" ".join(quotes),
            section="results",
            indexed=True,
        )
    )
    fts_rows = []
    for index, quote in enumerate(quotes):
        evidence_id = f"EV-{document_id}-{index}"
        session.add(
            Evidence(
                id=evidence_id,
                project_id=project_id,
                document_id=document_id,
                block_id=block_id,
                page_id=f"page_{document_id}",
                page_index=0,
                quote_raw=quote,
                quote_norm=quote.lower(),
                quote_hash=f"hash-{document_id}-{index}",
                bbox_json=[0.0, 0.0, 1.0, 1.0],
                char_start=0,
                char_end=len(quote),
                state="active",
            )
        )
        fts_rows.append(
            {
                "evidence_id": evidence_id,
                "project_id": project_id,
                "document_id": document_id,
                "page_index": 0,
                "body": quote,
            }
        )
    session.flush()
    session.execute(
        text(
            "INSERT INTO evidence_fts(evidence_id, project_id, document_id, page_index, body) "
            "VALUES (:evidence_id, :project_id, :document_id, :page_index, :body)"
        ),
        fts_rows,
    )
    session.flush()


# ---------------------------------------------------------------------------
# 1) numeric magnitude suffix termination
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "5 m⁻¹",
        "5 m⁴",
        "5 mµ",
        "5 mμ",
        "5 m²",
        "5 m³",
        "5 mΩ",
        "5 m2",
        "5 m·s",
        "5 m/s",
        "5 m^2",
        "5 mg",
        "5 kg",
        "5 min",
    ],
)
def test_compound_m_units_are_never_read_as_millions(text: str) -> None:
    values = numeric._values(text)
    assert values == [(5.0, "")], (text, values)


@pytest.mark.parametrize(
    "text",
    [
        "5 m",
        "5M",
        "5m.",
        "5M,",
        "5 m；",
        "5 m 样本",
        "5 million",
        "5 million.",
    ],
)
def test_terminated_standalone_m_still_means_million(text: str) -> None:
    values = numeric._values(text)
    assert values and values[0] == (5_000_000.0, ""), (text, values)


def test_million_suffix_still_requires_a_word_boundary() -> None:
    assert numeric._values("5 million2") == [(5.0, "")]


@pytest.mark.parametrize("text", ["5 m⁻¹", "5 mµ", "5 mμ"])
def test_reciprocal_and_micro_units_do_not_verify_against_a_million(text: str) -> None:
    report = numeric.verify_numbers(f"样本为{text}", ["样本为5000000名"])
    assert not report.ok, (text, report.as_dict())


# ---------------------------------------------------------------------------
# 2) vector_rank degradation stats
# ---------------------------------------------------------------------------


def _vector_settings(tmp_path) -> Settings:
    return Settings(data_dir=tmp_path / "data", log_dir=tmp_path / "logs", vector_search=True)


def test_vector_rank_reports_zero_stats_when_vector_store_raises(db: Session, tmp_path, monkeypatch) -> None:
    def unavailable(*args, **kwargs):
        raise RuntimeError("vector store unavailable")

    monkeypatch.setattr(vector_index, "ensure_vectors", unavailable)
    result = vector_index.vector_rank(db, _vector_settings(tmp_path), project_id="p1", question="样本")

    assert result["ready"] is False
    assert result["ids"] == []
    assert "vector store unavailable" in result["reason"]
    assert result["embedded"] == 0
    assert result["reused"] == 0


def test_vector_rank_reports_zero_stats_when_query_embedding_raises(db: Session, tmp_path, monkeypatch) -> None:
    def unavailable(texts: list[str], settings: Settings) -> list[list[float]]:
        raise RuntimeError("embedding failed")

    monkeypatch.setattr(vector_index, "_embed", unavailable)
    result = vector_index.vector_rank(db, _vector_settings(tmp_path), project_id="p1", question="样本")

    assert result["ready"] is False
    assert result["ids"] == []
    assert "embedding failed" in result["reason"]
    assert result["embedded"] == 0
    assert result["reused"] == 0


# ---------------------------------------------------------------------------
# 3) candidate collection excludes soft-deleted documents on both routes
# ---------------------------------------------------------------------------


def test_direct_fts_candidates_exclude_deleted_documents(db: Session) -> None:
    _add_document(db, "active", "P1", ["sample active"])
    _add_document(db, "gone", "P2", ["sample deleted"], deleted=True)

    candidates = collect_candidates(db, project_id="p1", query="sample")

    assert candidates.strategy == "fts5_trigram"
    assert {evidence_id for evidence_id, _ in candidates.rows} == {"EV-active-0"}


def test_direct_like_candidates_exclude_deleted_documents(db: Session) -> None:
    _add_document(db, "active", "P1", ["样本 alpha"])
    _add_document(db, "gone", "P2", ["样本 beta"], deleted=True)

    candidates = collect_candidates(db, project_id="p1", query="样本")

    assert candidates.strategy == "like_fallback"
    assert {evidence_id for evidence_id, _ in candidates.rows} == {"EV-active-0"}


@pytest.mark.parametrize("query", ["sample", "样本"])
def test_explicit_scope_on_a_deleted_document_returns_nothing(db: Session, query: str) -> None:
    _add_document(db, "gone", "P9", [f"{query} deleted"], deleted=True)

    candidates = collect_candidates(db, project_id="p1", query=query, document_ids=["gone"])

    assert candidates.rows == ()
