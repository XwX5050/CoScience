"""Chat retrieval filtering: RRF drops cover/furniture hits before quota.

``search_rrf`` is the chat turn's retrieval entry point. Route searches are
already filtered, but the vector route enters fusion directly, so RRF must
apply the same filters before the per-document quota and record the reasons.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from app.db import ensure_fts
from app.models import Base, Block, Document, Evidence, Page, ParseRun, Project, RetrievalTrace
from app.services.retrieval import search_rrf


@pytest.fixture()
def session() -> Iterator[Session]:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    ensure_fts(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as active:
        yield active
    engine.dispose()


def _document(session: Session, document_id: str, paper_no: str) -> None:
    if session.get(Project, "p1") is None:
        session.add(Project(id="p1", name="p1"))
        session.flush()
    session.add(
        Document(
            id=document_id,
            project_id="p1",
            paper_no=paper_no,
            title=paper_no,
            file_sha256=f"{document_id:0<64}"[:64],
            stored_path=f"/tmp/{document_id}.pdf",
            page_count=1,
        )
    )
    session.add(ParseRun(id=f"pr_{document_id}", document_id=document_id, status="succeeded"))
    session.flush()


def _evidence(
    session: Session,
    document_id: str,
    ordinal: int,
    quote: str,
    *,
    page_index: int,
    page_text: str,
    block_type: str | None = None,
    section: str | None = "results",
    bbox: tuple[float, float, float, float] = (0.1, 0.2, 0.9, 0.3),
) -> Evidence:
    page_id = f"pg_{document_id}_{page_index}"
    page = session.get(Page, page_id)
    if page is None:
        page = Page(
            id=page_id,
            document_id=document_id,
            parse_run_id=f"pr_{document_id}",
            pdf_page_index=page_index,
            text=page_text,
            height=800.0,
            width=600.0,
        )
        session.add(page)
        session.flush()
    block_id = f"blk_{document_id}_{ordinal}"
    session.add(
        Block(
            id=block_id,
            document_id=document_id,
            page_id=page_id,
            page_index=page_index,
            block_no=ordinal,
            reading_order=ordinal,
            kind="text",
            block_type=block_type,
            section=section,
            indexed=True,
            text=quote,
            bbox_json=list(bbox),
        )
    )
    session.flush()
    evidence = Evidence(
        id=f"EV-{document_id}-{ordinal}",
        project_id="p1",
        document_id=document_id,
        block_id=block_id,
        page_id=page_id,
        page_index=page_index,
        quote_raw=quote,
        quote_norm=quote.lower(),
        quote_hash=f"hash-{document_id}-{ordinal}",
        bbox_json=list(bbox),
        char_start=ordinal,
        char_end=ordinal + len(quote),
        state="active",
    )
    session.add(evidence)
    session.execute(
        text(
            "INSERT INTO evidence_fts(evidence_id, project_id, document_id, page_index, body) "
            "VALUES (:evidence_id, :project_id, :document_id, :page_index, :body)"
        ),
        {
            "evidence_id": evidence.id,
            "project_id": "p1",
            "document_id": document_id,
            "page_index": page_index,
            "body": quote,
        },
    )
    session.flush()
    return evidence


def test_search_rrf_filters_cover_evidence_before_quota(session: Session) -> None:
    _document(session, "d1", "P1")
    _document(session, "d2", "P2")
    for ordinal in range(3):
        _evidence(
            session,
            "d1",
            ordinal,
            f"feedback cover {ordinal}",
            page_index=0,
            page_text="引用本文 DOI 在线阅读 您可能感兴趣的其他文章 feedback",
            section=None,
        )
    body = _evidence(
        session,
        "d2",
        0,
        "Feedback improves learning.",
        page_index=1,
        page_text="Feedback improves learning.",
        block_type="body",
        section="abstract",
    )

    payload = search_rrf(session, project_id="p1", question="feedback", keywords=[], limit=2, per_document=2)

    assert [item["evidence_id"] for item in payload["results"]] == [body.id]


def test_search_rrf_drops_filtered_vector_ids_before_quota(session: Session) -> None:
    _document(session, "d1", "P1")
    _document(session, "d2", "P2")
    cover = _evidence(
        session,
        "d1",
        0,
        "unrelated footer text",
        page_index=0,
        page_text="引用本文 DOI 在线阅读 您可能感兴趣的其他文章",
        section=None,
    )
    body = _evidence(
        session,
        "d2",
        0,
        "Feedback improves learning.",
        page_index=1,
        page_text="Feedback improves learning.",
        block_type="body",
        section="abstract",
    )

    payload = search_rrf(
        session,
        project_id="p1",
        question="feedback",
        keywords=[],
        limit=2,
        per_document=2,
        vector_ids=[cover.id],
        vector_ready=True,
    )

    assert [item["evidence_id"] for item in payload["results"]] == [body.id]
    trace = session.get(RetrievalTrace, payload["trace_id"])
    assert trace is not None
    assert trace.filters_json["filtered"].get("cover_page") == 1


def test_search_rrf_keeps_body_behind_filtered_titles(session: Session) -> None:
    _document(session, "d1", "P1")
    for ordinal in range(30):
        _evidence(
            session,
            "d1",
            ordinal,
            "feedback heading",
            page_index=1,
            page_text="feedback heading",
            block_type="heading",
            section=None,
        )
    body = _evidence(
        session,
        "d1",
        30,
        "Feedback improves learning.",
        page_index=2,
        page_text="Feedback improves learning.",
        block_type="body",
        section="abstract",
    )

    payload = search_rrf(session, project_id="p1", question="feedback", keywords=[], limit=1, per_document=1)

    assert [item["evidence_id"] for item in payload["results"]] == [body.id]


def test_search_rrf_refilters_first_batch_furniture_after_backfill(session: Session) -> None:
    _document(session, "d1", "P1")
    _evidence(
        session,
        "d1",
        0,
        "反馈页眉。",
        page_index=1,
        page_text="反馈页眉。\nBody.",
        block_type="body",
        section="abstract",
        bbox=(0.1, 0.02, 0.9, 0.04),
    )
    for ordinal in range(1, 320):
        _evidence(
            session,
            "d1",
            ordinal,
            "反馈 heading",
            page_index=1,
            page_text="反馈 heading",
            block_type="heading",
            section=None,
        )
    _evidence(
        session,
        "d1",
        320,
        "反馈页眉。",
        page_index=2,
        page_text="反馈页眉。\nBody.",
        block_type="body",
        section="abstract",
        bbox=(0.1, 0.02, 0.9, 0.04),
    )
    body = _evidence(
        session,
        "d1",
        321,
        "反馈 methods body",
        page_index=2,
        page_text="反馈 methods body",
        block_type="body",
        section="methods",
    )

    payload = search_rrf(session, project_id="p1", question="反馈", keywords=[], limit=2, per_document=2)

    assert [(item["evidence_id"], item["section"]) for item in payload["results"]] == [
        (body.id, "methods")
    ]


def test_search_rrf_backfills_after_internal_quota(session: Session) -> None:
    _document(session, "d1", "P1")
    for ordinal in range(320):
        _evidence(
            session,
            "d1",
            ordinal,
            "反馈 body",
            page_index=1,
            page_text="反馈 body",
            block_type="body",
            section="results",
        )
    for number in range(2, 13):
        document_id = f"d{number}"
        _document(session, document_id, f"P{number}")
        _evidence(
            session,
            document_id,
            0,
            "反馈 other body",
            page_index=1,
            page_text="反馈 other body",
            block_type="body",
            section="results",
        )

    payload = search_rrf(session, project_id="p1", question="反馈", keywords=[], limit=12, per_document=1)

    assert len({item["document_id"] for item in payload["results"]}) == 12
