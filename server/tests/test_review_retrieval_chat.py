"""Review-round regressions for retrieval/session composition defects.

Each test pins one behaviour that the combined retrieval/chat pipeline must
guarantee: CJK-adjacent paper references, explicit empty scopes, long
identifiers as search terms, compound SI units, negative-check cache isolation,
vector scope/deletion handling, understanding citation de-duplication and
selected evidence revalidated after an await.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterator
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, select, update
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.db import ensure_fts
from app.models import Base, Block, Document, Evidence, NegativeCheck, Project
from app.services import numeric, query_expansion, retrieval, vector_index
from app.services.chat import _build_understanding_content
from app.services.chat_scope import merge_evidence_results, resolve_document_scope
from app.services.retrieval_text import PAPER_REF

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


@pytest.fixture()
def file_db(tmp_path) -> Iterator[sessionmaker]:
    engine = create_engine(f"sqlite:///{tmp_path / 'review.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    ensure_fts(engine)
    yield sessionmaker(bind=engine, expire_on_commit=False)
    engine.dispose()


def _ensure_project(session: Session, project_id: str = "p1") -> None:
    if session.get(Project, project_id) is None:
        session.add(Project(id=project_id, name=project_id))
        session.flush()


def _add_document(
    session: Session,
    document_id: str,
    paper_no: str,
    quotes: list[str],
    *,
    project_id: str = "p1",
    deleted: bool = False,
) -> tuple[Document, list[Evidence]]:
    _ensure_project(session, project_id)
    document = Document(
        id=document_id,
        project_id=project_id,
        paper_no=paper_no,
        title=paper_no,
        file_sha256=f"{document_id:0<64}"[:64],
        stored_path=f"/tmp/{document_id}.pdf",
        page_count=1,
        deleted_at=dt.datetime.now(dt.UTC) if deleted else None,
    )
    session.add(document)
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
    evidence_rows: list[Evidence] = []
    for index, quote in enumerate(quotes):
        evidence = Evidence(
            id=f"EV-{document_id}-{index}",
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
        session.add(evidence)
        evidence_rows.append(evidence)
    session.flush()
    return document, evidence_rows


# ---------------------------------------------------------------------------
# 1) chat scope: CJK-adjacent paper refs and explicit empty document scope
# ---------------------------------------------------------------------------


def test_paper_refs_touching_chinese_narrow_the_document_scope(db: Session) -> None:
    _add_document(db, "d1", "P1", ["样本一"])
    _add_document(db, "d2", "P2", ["样本二"])
    _add_document(db, "d3", "P3", ["样本三"])

    single = resolve_document_scope(db, "p1", "P1的参与者有多少？", None)
    assert [document.paper_no for document in single] == ["P1"]

    pair = resolve_document_scope(db, "p1", "比较P1和P3的样本量", None)
    assert [document.paper_no for document in pair] == ["P1", "P3"]

    long_identifier = resolve_document_scope(db, "p1", "P123 的样本量", None)
    assert [document.paper_no for document in long_identifier] == ["P1", "P2", "P3"]

    padded = resolve_document_scope(db, "p1", "P01的样本量", None)
    assert [document.paper_no for document in padded] == ["P1"]


def test_scope_ids_and_paper_refs_intersect(db: Session) -> None:
    _add_document(db, "d1", "P1", ["样本一"])
    _add_document(db, "d2", "P2", ["样本二"])
    _add_document(db, "d3", "P3", ["样本三"])

    documents = resolve_document_scope(db, "p1", "P1和P3的样本量", {"document_ids": ["d3", "d2"]})
    assert [document.paper_no for document in documents] == ["P3"]


def test_explicit_empty_document_scope_never_falls_back_to_project(db: Session) -> None:
    _add_document(db, "d1", "P1", ["样本一"])
    _add_document(db, "d2", "P2", ["样本二"])

    assert resolve_document_scope(db, "p1", "P1的样本量", {"document_ids": []}) == []
    assert resolve_document_scope(db, "p1", "比较P1和P2", {"document_ids": []}) == []
    assert resolve_document_scope(db, "p1", "样本量", {"document_ids": []}) == []


# ---------------------------------------------------------------------------
# 2) local expansion keeps long identifier-like terms
# ---------------------------------------------------------------------------


def test_expand_local_keeps_long_identifiers_but_strips_paper_refs() -> None:
    keywords = query_expansion.expand_local("P123 的样本量")
    assert "P123" in keywords, keywords
    assert "样本量" in keywords, keywords

    for question in ("P1的参与者有多少？", "比较P1和P3的样本量"):
        keywords = query_expansion.expand_local(question)
        assert not any(PAPER_REF.fullmatch(keyword) for keyword in keywords), keywords

    assert "participants" in query_expansion.expand_local("P1的参与者有多少？")


# ---------------------------------------------------------------------------
# 3) numeric magnitude suffix boundaries
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("text", ["5 m²", "5 m³", "5 mΩ", "5 m2", "5 m·s", "5 m/s", "5M2"])
def test_compound_units_are_not_read_as_millions(text: str) -> None:
    assert numeric._values(text) == [(5.0, "")], (text, numeric._values(text))


def test_standalone_millions_keep_their_meaning() -> None:
    assert numeric._values("5 m") == [(5_000_000.0, "")]
    assert numeric._values("5M") == [(5_000_000.0, "")]
    assert numeric._values("5 million") == [(5_000_000.0, "")]
    assert numeric.verify_numbers("样本为5 million名", ["样本为5000000名"]).ok


def test_compound_unit_does_not_invent_a_missing_million_quantity() -> None:
    report = numeric.verify_numbers("共有 5 m2 个样本", ["样本 5 名"])
    assert report.ok, report.as_dict()


# ---------------------------------------------------------------------------
# 4) negative-check cache: claim isolation, shared entries, stale rows
# ---------------------------------------------------------------------------


def test_negative_check_reuses_each_claim_row_across_aba(db: Session) -> None:
    _add_document(db, "doc1", "P1", ["参与者 96 名，研究采用问卷调查。"])
    first_a = retrieval.negative_check(db, "p1", "doc1", ["method"], claim_id="clm-A")
    claim_b = retrieval.negative_check(db, "p1", "doc1", ["method"], claim_id="clm-B")
    second_a = retrieval.negative_check(db, "p1", "doc1", ["method"], claim_id="clm-A")

    assert first_a["negative_check_id"] == second_a["negative_check_id"]
    assert claim_b["negative_check_id"] != first_a["negative_check_id"]
    rows = list(db.execute(select(NegativeCheck)).scalars())
    assert len(rows) == 2, [(row.id, row.claim_id) for row in rows]
    assert {row.claim_id for row in rows} == {"clm-A", "clm-B"}


def test_zero_hit_superset_alias_does_not_pollute_the_shared_entry(db: Session) -> None:
    _add_document(db, "doc1", "P1", ["参与者 96 名，研究采用问卷调查。"])
    wide = ["方法", "实验", "method", "experiment"]
    retrieval.negative_check(db, "p1", "doc1", wide)

    narrow = retrieval.negative_check(db, "p1", "doc1", ["method"], claim_id="clm-narrow")
    wide_linked = retrieval.negative_check(db, "p1", "doc1", wide, claim_id="clm-wide")
    narrow_again = retrieval.negative_check(db, "p1", "doc1", ["method"], claim_id="clm-narrow")

    assert wide_linked["negative_check_id"] != narrow["negative_check_id"]
    assert narrow_again["negative_check_id"] == narrow["negative_check_id"]
    rows = list(db.execute(select(NegativeCheck)).scalars())
    assert len(rows) == 2, [(row.id, row.claim_id) for row in rows]
    assert {row.claim_id for row in rows} == {"clm-narrow", "clm-wide"}


def test_negative_check_discards_a_row_rolled_back_in_the_same_session(db: Session) -> None:
    _add_document(db, "doc1", "P1", ["参与者 96 名，研究采用问卷调查。"])
    first = retrieval.negative_check(db, "p1", "doc1", ["method"], claim_id="clm-rollback")
    db.rollback()

    second = retrieval.negative_check(db, "p1", "doc1", ["method"], claim_id="clm-rollback")
    assert second["negative_check_id"] != first["negative_check_id"]
    rows = list(db.execute(select(NegativeCheck)).scalars())
    assert [row.id for row in rows] == [second["negative_check_id"]]
    assert rows[0].claim_id == "clm-rollback"


def test_negative_check_never_reuses_a_row_deleted_by_another_session(file_db) -> None:
    with file_db() as session:
        _add_document(session, "doc1", "P1", ["参与者 96 名，研究采用问卷调查。"])
        session.commit()
        first = retrieval.negative_check(session, "p1", "doc1", ["method"], claim_id="clm-stale")
        session.commit()
        # Keep a strong reference: without populate_existing the session would
        # hand back this identity-map copy even after the row is gone.
        held = session.get(NegativeCheck, first["negative_check_id"])
        assert held is not None

        with file_db() as other:
            row = other.get(NegativeCheck, first["negative_check_id"])
            assert row is not None
            other.delete(row)
            other.commit()

        second = retrieval.negative_check(session, "p1", "doc1", ["method"], claim_id="clm-stale")
        assert second["negative_check_id"] != first["negative_check_id"]
        assert (
            session.execute(
                select(NegativeCheck.id).where(NegativeCheck.id == second["negative_check_id"])
            ).scalar()
            == second["negative_check_id"]
        )


# ---------------------------------------------------------------------------
# 5) vector route: empty-scope stats and deleted documents
# ---------------------------------------------------------------------------


def test_vector_empty_scope_reports_zero_embedding_stats(db: Session, tmp_path) -> None:
    _add_document(db, "d1", "P1", ["样本 96 名参与者"])
    settings = Settings(data_dir=tmp_path / "data", log_dir=tmp_path / "logs", vector_search=True)
    result = vector_index.vector_rank(db, settings, project_id="p1", question="样本", document_ids=[])
    assert result["ready"] is False
    assert result["ids"] == []
    assert result.get("embedded") == 0, result
    assert result.get("reused") == 0, result

    disabled = Settings(data_dir=tmp_path / "data", log_dir=tmp_path / "logs", vector_search=False)
    unavailable = vector_index.vector_rank(
        db, disabled, project_id="p1", question="样本", document_ids=[]
    )
    assert unavailable.get("embedded") == 0, unavailable
    assert unavailable.get("reused") == 0, unavailable


def test_vector_route_excludes_soft_deleted_documents(db: Session, tmp_path) -> None:
    _add_document(db, "active", "P1", ["alpha sample"])
    _add_document(db, "gone", "P2", ["beta sample"], deleted=True)
    settings = Settings(data_dir=tmp_path / "data", log_dir=tmp_path / "logs", vector_search=True)
    vector_index.set_embedder_for_tests(lambda texts: [[1.0, 0.0] for _ in texts])
    try:
        stats = vector_index.ensure_vectors(db, settings, project_id="p1")
        assert stats == {"embedded": 1, "reused": 0}, stats

        result = vector_index.vector_rank(db, settings, project_id="p1", question="sample")
        assert result["ids"] == ["EV-active-0"], result

        explicit = vector_index.vector_rank(
            db, settings, project_id="p1", question="sample", document_ids=["gone"]
        )
        assert explicit["ids"] == []
    finally:
        vector_index.set_embedder_for_tests(None)


def test_search_candidates_do_not_let_deleted_documents_crowd_out_active_ones(db: Session) -> None:
    _add_document(db, "gone", "P9", [f"sample deleted {index}" for index in range(20)], deleted=True)
    _add_document(db, "active", "P1", ["sample active"])

    payload = retrieval.search(db, project_id="p1", query="sample", limit=2, per_document=2)
    assert [item["evidence_id"] for item in payload["results"]] == ["EV-active-0"]


# ---------------------------------------------------------------------------
# 6) understanding: de-duplicate citations inside one omission/strength
# ---------------------------------------------------------------------------


def test_understanding_deduplicates_ids_inside_each_omission_and_strength() -> None:
    evidence_rows = {
        "EV-1": SimpleNamespace(id="EV-1", document_id="doc1"),
        "EV-2": SimpleNamespace(id="EV-2", document_id="doc1"),
    }
    cleaned = {
        "omissions": [{"text": "遗漏", "evidence_ids": ["EV-1", "EV-1", "EV-2", "EV-1"]}],
        "strengths": [{"text": "正确", "evidence_ids": ["EV-2", "EV-2"]}],
        "misconceptions": [],
        "follow_up": [],
    }
    report = SimpleNamespace(violations=[])

    content = _build_understanding_content(cleaned, evidence_rows, {"doc1": "P1"}, report)

    assert content["omissions"][0]["evidence_ids"] == ["EV-1", "EV-2"]
    for block in content["blocks"]:
        evidence_ids = block.get("evidence_ids") or []
        assert len(evidence_ids) == len(set(evidence_ids)), block
    assert content["cited_evidence_ids"] == ["EV-2", "EV-1"]


# ---------------------------------------------------------------------------
# 7) selected evidence is revalidated against Document after the awaits
# ---------------------------------------------------------------------------


def test_selected_evidence_is_joined_to_document_and_drops_deleted_after_await(db: Session) -> None:
    _add_document(db, "active", "P1", ["active quote"])
    _add_document(db, "doomed", "P2", ["doomed quote"])
    documents = resolve_document_scope(db, "p1", "问题", None)
    doomed = next(document for document in documents if document.paper_no == "P2")

    db.execute(
        update(Document).where(Document.id == doomed.id).values(deleted_at=dt.datetime.now(dt.UTC)),
        execution_options={"synchronize_session": False},
    )
    assert doomed.deleted_at is None  # snapshot resolved before the await

    merged = merge_evidence_results(
        db,
        project_id="p1",
        documents=documents,
        selected_ids=["EV-doomed-0", "EV-active-0"],
        retrieved=[],
    )
    assert [item["evidence_id"] for item in merged] == ["EV-active-0"]
