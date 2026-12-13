"""Evidence selection: cover/title/furniture filters run before LIMIT and quota.

The candidate query must see the whole document before applying its section
limit, and ``search`` must overfetch plus backfill so a run of filtered rows
cannot hide a valid body sentence. Short English body text and page-top body
sentences are never filtered by length or position alone.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session, sessionmaker

from app.db import ensure_fts
from app.models import Base, Block, Document, Evidence, Page, ParseRun, Project, RetrievalTrace
from app.services.retrieval import candidates_for_document, search

BODY_BBOX = (0.1, 0.2, 0.9, 0.3)
PAGE_TOP_BBOX = (0.1, 0.1, 0.9, 0.15)


@pytest.fixture()
def session() -> Iterator[Session]:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    ensure_fts(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as active:
        yield active
    engine.dispose()


def _document(session: Session, document_id: str = "d1", *, paper_no: str = "P1") -> None:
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
            page_count=3,
        )
    )
    session.add(ParseRun(id=f"pr_{document_id}", document_id=document_id, status="succeeded"))
    session.flush()


def _page(session: Session, document_id: str, page_index: int, page_text: str) -> Page:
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
    return page


def _evidence(
    session: Session,
    document_id: str,
    ordinal: int,
    quote: str,
    *,
    page_index: int,
    page_text: str,
    kind: str = "text",
    block_type: str | None = None,
    section: str | None = "results",
    bbox: tuple[float, float, float, float] = BODY_BBOX,
) -> Evidence:
    page = _page(session, document_id, page_index, page_text)
    block = Block(
        id=f"blk_{document_id}_{ordinal}",
        document_id=document_id,
        page_id=page.id,
        page_index=page_index,
        block_no=ordinal,
        reading_order=ordinal,
        kind=kind,
        block_type=block_type,
        section=section,
        indexed=True,
        text=quote,
        bbox_json=list(bbox),
    )
    session.add(block)
    session.flush()
    evidence = Evidence(
        id=f"EV-{document_id}-{ordinal}",
        project_id="p1",
        document_id=document_id,
        block_id=block.id,
        page_id=page.id,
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


def test_candidates_skip_cover_titles_and_legacy_captions(session: Session) -> None:
    _document(session)
    _evidence(
        session,
        "d1",
        0,
        "引用本文 DOI 在线阅读 您可能感兴趣的其他文章 反馈",
        page_index=0,
        page_text="引用本文 DOI 在线阅读 您可能感兴趣的其他文章 反馈",
        section=None,
    )
    _evidence(session, "d1", 1, "Discussion", page_index=1, page_text="Discussion", block_type="heading", section=None)
    _evidence(
        session,
        "d1",
        2,
        "Table 1. 结果",
        page_index=1,
        page_text="Table 1. 结果",
        kind="table",
        block_type="table_caption",
        section=None,
    )
    _evidence(
        session,
        "d1",
        3,
        "Figure 1. 图",
        page_index=1,
        page_text="Figure 1. 图",
        kind="figure_caption",
        section=None,
    )
    _evidence(
        session,
        "d1",
        4,
        "Feedback improves learning.",
        page_index=2,
        page_text="Feedback improves learning.",
        block_type="body",
        section="body",
    )
    _evidence(
        session,
        "d1",
        5,
        "摘要：反馈 improves learning. 本研究共有 96 名儿童参与。",
        page_index=2,
        page_text="摘要：反馈 improves learning. 本研究共有 96 名儿童参与。",
        block_type="body",
        section="body",
    )

    selected = candidates_for_document(session, "p1", "d1", limit=12)

    assert {item.quote_raw for item in selected} == {
        "Feedback improves learning.",
        "摘要：反馈 improves learning. 本研究共有 96 名儿童参与。",
    }


def test_candidates_keep_body_behind_thirty_filtered_titles(session: Session) -> None:
    _document(session)
    for ordinal in range(30):
        _evidence(
            session,
            "d1",
            ordinal,
            "Discussion",
            page_index=1,
            page_text="Discussion",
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
        section="body",
    )

    selected = candidates_for_document(session, "p1", "d1", limit=1)

    assert [item.id for item in selected] == [body.id]


def test_candidates_keep_page_top_body_sentence(session: Session) -> None:
    _document(session)
    first_page = _evidence(
        session,
        "d1",
        0,
        "Feedback improves learning.",
        page_index=1,
        page_text="Feedback improves learning.\nMore body.",
        bbox=PAGE_TOP_BBOX,
        section="body",
    )
    second_page = _evidence(
        session,
        "d1",
        1,
        "Feedback improves learning.",
        page_index=2,
        page_text="Feedback improves learning.\nOther body.",
        bbox=PAGE_TOP_BBOX,
        section="body",
    )

    selected = candidates_for_document(session, "p1", "d1", limit=12)

    assert {item.id for item in selected} == {first_page.id, second_page.id}


def test_candidates_skip_reference_section(session: Session) -> None:
    _document(session)
    _evidence(
        session,
        "d1",
        0,
        "Smith J. 2020. Feedback and learning.",
        page_index=1,
        page_text="Smith J. 2020. Feedback and learning.",
        section="references",
    )
    body = _evidence(
        session,
        "d1",
        1,
        "Feedback improves learning.",
        page_index=1,
        page_text="Feedback improves learning.",
        block_type="body",
        section="body",
    )

    assert [item.id for item in candidates_for_document(session, "p1", "d1", limit=12)] == [body.id]


def test_search_overfetches_past_thirty_filtered_titles(session: Session) -> None:
    _document(session)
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

    payload = search(session, project_id="p1", query="feedback", limit=1, per_document=1)

    assert [item["evidence_id"] for item in payload["results"]] == [body.id]


def test_search_backfills_a_second_page_of_filtered_titles(session: Session) -> None:
    _document(session)
    for ordinal in range(60):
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
        60,
        "Feedback improves learning.",
        page_index=2,
        page_text="Feedback improves learning.",
        block_type="body",
        section="abstract",
    )

    payload = search(session, project_id="p1", query="feedback", limit=1, per_document=1)

    assert [item["evidence_id"] for item in payload["results"]] == [body.id]


def test_search_keeps_a_short_english_body_sentence(session: Session) -> None:
    _document(session)
    body = _evidence(
        session,
        "d1",
        0,
        "Feedback improves learning.",
        page_index=1,
        page_text="Feedback improves learning.",
        block_type="body",
        section="abstract",
    )

    payload = search(session, project_id="p1", query="feedback", limit=5, per_document=5)

    assert [item["evidence_id"] for item in payload["results"]] == [body.id]


def test_search_trace_records_filter_reasons(session: Session) -> None:
    _document(session, "d1", paper_no="P1")
    _document(session, "d2", paper_no="P2")
    _evidence(
        session,
        "d1",
        0,
        "feedback cover page",
        page_index=0,
        page_text="引用本文 DOI 在线阅读 您可能感兴趣的其他文章 feedback",
        section=None,
    )
    _evidence(
        session,
        "d2",
        0,
        "feedback heading",
        page_index=1,
        page_text="feedback heading",
        block_type="heading",
        section=None,
    )
    body = _evidence(
        session,
        "d2",
        1,
        "Feedback improves learning.",
        page_index=1,
        page_text="Feedback improves learning.",
        block_type="body",
        section="abstract",
    )

    payload = search(session, project_id="p1", query="feedback", limit=10, per_document=10)

    assert [item["evidence_id"] for item in payload["results"]] == [body.id]
    trace = session.get(RetrievalTrace, payload["trace_id"])
    assert trace is not None
    filtered: dict[str, int] = trace.filters_json["filtered"]
    assert filtered.get("cover_page") == 1
    assert filtered.get("furniture_or_heading") == 1


def test_candidates_trace_records_exclusion_reasons(session: Session) -> None:
    _document(session)
    _evidence(
        session,
        "d1",
        0,
        "feedback cover page",
        page_index=0,
        page_text="引用本文 DOI 在线阅读 您可能感兴趣的其他文章 feedback",
        section=None,
    )
    _evidence(
        session,
        "d1",
        1,
        "feedback heading",
        page_index=1,
        page_text="feedback heading",
        block_type="heading",
        section=None,
    )
    body = _evidence(
        session,
        "d1",
        2,
        "Feedback improves learning.",
        page_index=2,
        page_text="Feedback improves learning.",
        block_type="body",
        section="abstract",
    )

    selected = candidates_for_document(session, "p1", "d1", limit=12, run_id="run_candidates")

    assert [item.id for item in selected] == [body.id]
    trace = session.execute(select(RetrievalTrace)).scalars().one()
    assert trace.run_id == "run_candidates"
    assert trace.query == ""
    assert trace.strategy == "document_candidates"
    assert trace.filters_json["document_ids"] == ["d1"]
    assert trace.filters_json["excluded_by_reason"] == {
        "cover_page": 1,
        "furniture_or_heading": 1,
    }
    assert trace.candidates_json == [{"evidence_id": body.id, "document_id": "d1"}]
    assert body.quote_raw not in str(trace.filters_json)
    assert body.quote_raw not in str(trace.candidates_json)


def test_candidates_without_run_id_record_an_unassociated_trace(session: Session) -> None:
    _document(session)
    _evidence(
        session,
        "d1",
        0,
        "Feedback improves learning.",
        page_index=1,
        page_text="Feedback improves learning.",
        block_type="body",
        section="abstract",
    )

    selected = candidates_for_document(session, "p1", "d1", limit=12)

    assert len(selected) == 1
    trace = session.execute(select(RetrievalTrace)).scalars().one()
    assert trace.run_id is None
    assert trace.strategy == "document_candidates"


def test_search_keeps_cross_document_top_body_sentence(session: Session) -> None:
    _document(session, "d1", paper_no="P1")
    _document(session, "d2", paper_no="P2")
    first = _evidence(
        session,
        "d1",
        0,
        "Feedback improves learning.",
        page_index=0,
        page_text="Feedback improves learning.\nBody.",
        bbox=(0.1, 0.02, 0.9, 0.04),
        block_type="body",
        section="abstract",
    )
    second = _evidence(
        session,
        "d2",
        0,
        "Feedback improves learning.",
        page_index=1,
        page_text="Feedback improves learning.\nBody.",
        bbox=(0.1, 0.02, 0.9, 0.04),
        block_type="body",
        section="abstract",
    )

    payload = search(session, project_id="p1", query="feedback", limit=10, per_document=10)

    assert {item["evidence_id"] for item in payload["results"]} == {first.id, second.id}


def test_search_backfill_preserves_sections_and_document_metadata(session: Session) -> None:
    _document(session)
    abstract = _evidence(
        session,
        "d1",
        0,
        "样本 abstract body",
        page_index=1,
        page_text="样本 abstract body",
        block_type="body",
        section="abstract",
    )
    for ordinal in range(1, 48):
        _evidence(
            session,
            "d1",
            ordinal,
            "样本 heading",
            page_index=1,
            page_text="样本 heading",
            block_type="heading",
            section=None,
        )
    methods = _evidence(
        session,
        "d1",
        48,
        "样本 methods body",
        page_index=2,
        page_text="样本 methods body",
        block_type="body",
        section="methods",
    )

    payload = search(session, project_id="p1", query="样本", limit=2, per_document=2)

    assert [
        (item["evidence_id"], item["section"], item["paper_no"], item["title"])
        for item in payload["results"]
    ] == [
        (abstract.id, "abstract", "P1", "P1"),
        (methods.id, "methods", "P1", "P1"),
    ]


def test_card_payload_records_candidate_exclusions_with_real_run_id(session: Session) -> None:
    from app.services.evidence import AliasMap
    from app.services.paper_cards import _card_payload

    _document(session)
    _evidence(
        session,
        "d1",
        0,
        "feedback cover page",
        page_index=0,
        page_text="引用本文 DOI 在线阅读 您可能感兴趣的其他文章 feedback",
        section=None,
    )
    body = _evidence(
        session,
        "d1",
        1,
        "Feedback improves learning.",
        page_index=1,
        page_text="Feedback improves learning.",
        block_type="body",
        section="abstract",
    )
    project = session.get(Project, "p1")
    document = session.get(Document, "d1")

    payload = _card_payload(session, project, document, AliasMap(), run_id="run_card")

    assert [item["text"] for item in payload["evidence"]] == [body.quote_raw]
    trace = session.execute(select(RetrievalTrace)).scalars().one()
    assert trace.run_id == "run_card"
    assert trace.strategy == "document_candidates"
    assert trace.filters_json["excluded_by_reason"] == {"cover_page": 1}
    assert trace.candidates_json == [{"evidence_id": body.id, "document_id": "d1"}]
    assert body.quote_raw not in str(trace.filters_json)


def test_matrix_payload_records_candidate_exclusions_with_real_run_id(session: Session) -> None:
    from app.services.evidence import AliasMap
    from app.services.matrices import _matrix_payload

    _document(session)
    _evidence(
        session,
        "d1",
        0,
        "feedback cover page",
        page_index=0,
        page_text="引用本文 DOI 在线阅读 您可能感兴趣的其他文章 feedback",
        section=None,
    )
    body = _evidence(
        session,
        "d1",
        1,
        "Feedback improves learning.",
        page_index=1,
        page_text="Feedback improves learning.",
        block_type="body",
        section="abstract",
    )
    project = session.get(Project, "p1")
    document = session.get(Document, "d1")

    payload = _matrix_payload(session, project, [document], {}, AliasMap(), [], run_id="run_matrix")

    assert body.quote_raw in [item["text"] for item in payload["documents"][0]["evidence"]]
    trace = session.execute(select(RetrievalTrace)).scalars().one()
    assert trace.run_id == "run_matrix"
    assert trace.filters_json["excluded_by_reason"] == {"cover_page": 1}


def test_card_payload_without_run_id_records_a_null_run_trace(session: Session) -> None:
    from app.services.evidence import AliasMap
    from app.services.paper_cards import _card_payload

    _document(session)
    _evidence(
        session,
        "d1",
        0,
        "Feedback improves learning.",
        page_index=1,
        page_text="Feedback improves learning.",
        block_type="body",
        section="abstract",
    )
    project = session.get(Project, "p1")
    document = session.get(Document, "d1")

    _card_payload(session, project, document, AliasMap())

    trace = session.execute(select(RetrievalTrace)).scalars().one()
    assert trace.run_id is None
    assert trace.strategy == "document_candidates"


def test_search_refilters_first_batch_after_cross_batch_furniture(session: Session) -> None:
    _document(session)
    _evidence(
        session,
        "d1",
        0,
        "反馈页眉。",
        page_index=1,
        page_text="反馈页眉。\nBody.",
        bbox=(0.1, 0.02, 0.9, 0.04),
        block_type="body",
        section="abstract",
    )
    for ordinal in range(1, 48):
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
        48,
        "反馈页眉。",
        page_index=2,
        page_text="反馈页眉。\nBody.",
        bbox=(0.1, 0.02, 0.9, 0.04),
        block_type="body",
        section="abstract",
    )
    body = _evidence(
        session,
        "d1",
        49,
        "反馈 methods body",
        page_index=2,
        page_text="反馈 methods body",
        block_type="body",
        section="methods",
    )

    payload = search(session, project_id="p1", query="反馈", limit=2, per_document=2)

    assert [(item["evidence_id"], item["section"]) for item in payload["results"]] == [
        (body.id, "methods")
    ]


def test_matrix_payload_without_run_id_records_a_null_run_trace(session: Session) -> None:
    from app.services.evidence import AliasMap
    from app.services.matrices import _matrix_payload

    _document(session)
    _evidence(
        session,
        "d1",
        0,
        "Feedback improves learning.",
        page_index=1,
        page_text="Feedback improves learning.",
        block_type="body",
        section="abstract",
    )
    project = session.get(Project, "p1")
    document = session.get(Document, "d1")

    _matrix_payload(session, project, [document], {}, AliasMap(), [])

    trace = session.execute(select(RetrievalTrace)).scalars().one()
    assert trace.run_id is None
    assert trace.strategy == "document_candidates"


def test_search_backfills_until_post_quota_limit(session: Session) -> None:
    _document(session, "d1", paper_no="P1")
    for ordinal in range(48):
        _evidence(
            session,
            "d1",
            ordinal,
            "样本 body",
            page_index=1,
            page_text="样本 body",
            block_type="body",
            section="results",
        )
    for number in range(2, 13):
        document_id = f"d{number}"
        _document(session, document_id, paper_no=f"P{number}")
        _evidence(
            session,
            document_id,
            0,
            "样本 other body",
            page_index=1,
            page_text="样本 other body",
            block_type="body",
            section="results",
        )

    payload = search(session, project_id="p1", query="样本", limit=12, per_document=1)

    assert len({item["document_id"] for item in payload["results"]}) == 12


def test_matrix_payload_and_stored_citations_exclude_cover_sources(session: Session) -> None:
    from app.services.evidence import AliasMap
    from app.services.matrices import _matrix_payload

    _document(session)
    cover = _evidence(
        session,
        "d1",
        0,
        "引用本文 封面表格 在线阅读 您可能感兴趣",
        page_index=0,
        page_text="引用本文 封面表格 在线阅读 您可能感兴趣",
        kind="table",
        block_type="table",
        section=None,
    )
    body = _evidence(
        session,
        "d1",
        1,
        "Table body 96 cells",
        page_index=1,
        page_text="Table body 96 cells",
        kind="table",
        block_type="table",
        section="results",
    )
    project = session.get(Project, "p1")
    document = session.get(Document, "d1")
    cards = {
        "d1": {
            "template_fields": {
                "table_dim": [
                    {
                        "text": "表格数据",
                        "evidence_ids": [cover.id, body.id],
                        "statement_type": "direct",
                    }
                ]
            }
        }
    }
    alias_map = AliasMap()

    payload = _matrix_payload(
        session,
        project,
        [document],
        cards,
        alias_map,
        [{"key": "table_dim", "label": "表格", "source": "table"}],
    )

    document_payload = payload["documents"][0]
    evidence_texts = [item["text"] for item in document_payload["evidence"]]
    assert cover.quote_raw not in evidence_texts
    assert body.quote_raw in evidence_texts
    text_by_alias = {item["alias"]: item["text"] for item in document_payload["evidence"]}
    cited_texts = [
        text_by_alias[alias]
        for alias in document_payload["template_fields"]["table_dim"][0]["evidence_ids"]
        if alias in text_by_alias
    ]
    assert cover.quote_raw not in cited_texts
    assert body.quote_raw in cited_texts
    assert cover.id not in alias_map.mapping.values()
