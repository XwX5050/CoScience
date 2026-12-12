"""SCOPE02 regressions: document reference scope before the model request.

The issue-list table is resolved entirely by ``resolve_document_scope``: the
model must never receive a paper the question excluded or a whole-project
fallback when a named paper does not exist. These tests pin the four scope
constructs (exclusion, first-N, P ranges, Chinese ordinals), the P100 missing
paper case, and the prior behaviours that must not regress.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.db import Database, ensure_fts
from app.models import Base, Block, Conversation, Document, Evidence, Page, ParseRun, Project, RetrievalTrace
from app.services import chat as chat_service
from app.services.cancellation import cancellations
from app.services.chat_scope import resolve_document_scope

PROJECT = "p1"
ALL_PAPERS = ("P1", "P2", "P3", "P4", "P5")


@pytest.fixture()
def session() -> Iterator[Session]:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    ensure_fts(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as active:
        yield active
    engine.dispose()


@pytest.fixture()
def database(tmp_path) -> Iterator[Database]:
    settings = Settings(
        mode="mock",
        data_dir=tmp_path / "data",
        log_dir=tmp_path / "logs",
        vector_search=False,
    )
    db = Database(settings)
    db.migrate()
    ensure_fts(db.engine)
    yield db
    db.dispose()


def _add_document(
    active: Session,
    document_id: str,
    paper_no: str,
    *,
    project_id: str = PROJECT,
    fts: bool = False,
) -> tuple[str, str]:
    if active.get(Project, project_id) is None:
        active.add(Project(id=project_id, name=project_id))
        active.flush()
    quote = f"{paper_no} 样本结果"
    document = Document(
        id=document_id,
        project_id=project_id,
        paper_no=paper_no,
        title=paper_no,
        file_sha256=f"{document_id:0<64}"[:64],
        stored_path=f"/tmp/{document_id}.pdf",
        page_count=1,
    )
    active.add(document)
    active.flush()
    parse_run = ParseRun(id=f"pr_{document_id}", document_id=document_id, status="succeeded")
    active.add(parse_run)
    active.flush()
    page = Page(id=f"page_{document_id}", document_id=document_id, parse_run_id=parse_run.id, pdf_page_index=0)
    active.add(page)
    active.flush()
    block_id = f"block_{document_id}"
    active.add(
        Block(
            id=block_id,
            document_id=document_id,
            page_id=page.id,
            page_index=0,
            block_no=1,
            reading_order=1,
            text=quote,
            section="results",
            indexed=True,
        )
    )
    evidence = Evidence(
        id=f"EV-{document_id}",
        project_id=project_id,
        document_id=document_id,
        block_id=block_id,
        page_id=page.id,
        page_index=0,
        quote_raw=quote,
        quote_norm=quote.lower(),
        quote_hash=f"hash-{document_id}",
        bbox_json=[0.0, 0.0, 1.0, 1.0],
        char_start=0,
        char_end=len(quote),
        state="active",
    )
    active.add(evidence)
    active.flush()
    if fts:
        active.execute(
            text(
                "INSERT INTO evidence_fts(evidence_id, project_id, document_id, page_index, body) "
                "VALUES (:evidence_id, :project_id, :document_id, :page_index, :body)"
            ),
            {
                "evidence_id": evidence.id,
                "project_id": project_id,
                "document_id": document_id,
                "page_index": 0,
                "body": quote,
            },
        )
        active.flush()
    return document.id, evidence.id


def _seed_papers(
    active: Session,
    paper_nos: tuple[str, ...] = ALL_PAPERS,
    *,
    fts: bool = False,
) -> dict[str, str]:
    return {
        paper_no: _add_document(active, f"d{paper_no[1:]}", paper_no, fts=fts)[0]
        for paper_no in paper_nos
    }


def _paper_nos(documents: list[Document]) -> list[str]:
    return [document.paper_no for document in documents]


def _add_conversation(active: Session, conversation_id: str = "cnv_scope") -> None:
    active.add(
        Conversation(
            id=conversation_id,
            project_id=PROJECT,
            title="范围测试",
            scope_json={"project_id": PROJECT},
        )
    )
    active.flush()


class _StubGateway:
    """Duck-typed gateway that records the exact payload sent to the model."""

    def __init__(self, responses: dict[str, dict[str, Any]]) -> None:
        self.responses = responses
        self.calls: list[dict[str, Any]] = []

    def _canned(self, contract: Any, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        stage = contract if isinstance(contract, str) else contract.stage
        self.calls.append({"stage": stage, "payload": payload, **kwargs})
        if stage not in self.responses:
            raise AssertionError(f"unexpected model stage: {stage}")
        return {
            **self.responses[stage],
            "_meta": {"model_call_id": f"mc_{stage}", "provider_mode": "mock"},
        }

    async def complete_structured(self, contract: Any, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        return self._canned(contract, payload, **kwargs)

    async def run_agent(self, contract: Any, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        return self._canned(contract, payload, **kwargs)

    def call_for(self, stage: str) -> dict[str, Any]:
        return next(call for call in self.calls if call["stage"] == stage)


async def _execute(database: Database, gateway: Any, turn_id: str) -> dict[str, Any]:
    try:
        return await chat_service._run_turn(database, gateway, database.settings, turn_id)
    finally:
        cancellations.remove(turn_id)


# ---------------------------------------------------------------------------
# 1) The issue-list inputs resolve to the right papers before the model call
# ---------------------------------------------------------------------------


def test_exclusion_keeps_the_other_papers(session: Session) -> None:
    _seed_papers(session)

    documents = resolve_document_scope(session, PROJECT, "除了 P2，逐篇概括其余论文", None)

    assert _paper_nos(documents) == ["P1", "P3", "P4", "P5"]


def test_first_n_papers_selects_only_the_prefix(session: Session) -> None:
    _seed_papers(session)

    documents = resolve_document_scope(session, PROJECT, "只比较前两篇论文", None)

    assert _paper_nos(documents) == ["P1", "P2"]


def test_p_range_includes_the_papers_between_its_ends(session: Session) -> None:
    _seed_papers(session)

    documents = resolve_document_scope(session, PROJECT, "比较 P2 到 P4", None)

    assert _paper_nos(documents) == ["P2", "P3", "P4"]


def test_chinese_ordinal_selects_one_paper(session: Session) -> None:
    _seed_papers(session)

    documents = resolve_document_scope(session, PROJECT, "只讲第二篇", None)

    assert _paper_nos(documents) == ["P2"]


def test_missing_p100_stays_empty_instead_of_widening_to_the_project(session: Session) -> None:
    _seed_papers(session)

    assert resolve_document_scope(session, PROJECT, "只讲 P100", None) == []
    assert resolve_document_scope(session, PROJECT, "P100", None) == []


def test_mixed_valid_and_missing_labels_keep_only_the_valid_paper(session: Session) -> None:
    _seed_papers(session)

    documents = resolve_document_scope(session, PROJECT, "比较 P1 和 P100", None)

    assert _paper_nos(documents) == ["P1"]


def test_exclusion_composes_with_a_range(session: Session) -> None:
    _seed_papers(session)

    documents = resolve_document_scope(session, PROJECT, "除了 P2，比较 P1 到 P4", None)

    assert _paper_nos(documents) == ["P1", "P3", "P4"]


def test_exclusion_without_comma_resumes_inclusive_parsing_after_wai(session: Session) -> None:
    _seed_papers(session)

    pair = resolve_document_scope(session, PROJECT, "除了 P2 外比较 P1 和 P3", None)
    assert _paper_nos(pair) == ["P1", "P3"]

    ranged = resolve_document_scope(session, PROJECT, "除 P2 外比较 P1 到 P4", None)
    assert _paper_nos(ranged) == ["P1", "P3", "P4"]


@pytest.mark.parametrize("verb", ["分析", "讨论", "介绍", "列出"])
def test_exclusion_list_ends_before_an_inclusive_verb(session: Session, verb: str) -> None:
    _seed_papers(session)

    documents = resolve_document_scope(session, PROJECT, f"除了 P2 {verb} P1 和 P3", None)

    assert _paper_nos(documents) == ["P1", "P3"]


def test_exclusion_list_covers_multiple_labels_ranges_and_terminators(session: Session) -> None:
    _seed_papers(session)

    multiple = resolve_document_scope(session, PROJECT, "除了 P2 和 P3 外分析 P1", None)
    assert _paper_nos(multiple) == ["P1"]

    ranged = resolve_document_scope(session, PROJECT, "除了 P2 到 P4 分析 P5", None)
    assert _paper_nos(ranged) == ["P5"]

    zhizhi = resolve_document_scope(session, PROJECT, "除了 P2 之外分析 P1 和 P3", None)
    assert _paper_nos(zhizhi) == ["P1", "P3"]

    yiwai = resolve_document_scope(session, PROJECT, "除了 P2 以外分析 P1 和 P3", None)
    assert _paper_nos(yiwai) == ["P1", "P3"]

    listed = resolve_document_scope(session, PROJECT, "除了 P2、P3 外分析 P1 和 P4", None)
    assert _paper_nos(listed) == ["P1", "P4"]

    yiji = resolve_document_scope(session, PROJECT, "除了 P2 以及 P3 外分析 P1", None)
    assert _paper_nos(yiji) == ["P1"]

    multi_clause = resolve_document_scope(session, PROJECT, "除了 P2 外，除了 P3 分析 P1 和 P4", None)
    assert _paper_nos(multi_clause) == ["P1", "P4"]


def test_lowercase_scientific_identifiers_are_never_paper_labels(session: Session) -> None:
    _seed_papers(session)

    question = resolve_document_scope(session, PROJECT, "p53 和 p21 的表达有何差异？", None)
    assert _paper_nos(question) == list(ALL_PAPERS)

    compared = resolve_document_scope(session, PROJECT, "比较 p53 和 p21 的表达", None)
    assert _paper_nos(compared) == list(ALL_PAPERS)

    # Even an explicit selection verb does not turn a lowercase identifier into P53.
    assert _paper_nos(resolve_document_scope(session, PROJECT, "只讲 p53", None)) == list(ALL_PAPERS)


def test_paper_anchor_does_not_pull_lowercase_identifiers_into_scope(session: Session) -> None:
    papers = ("P1", "P2", "P3", "P4", "P5", "P21", "P53")
    _seed_papers(session, papers)

    # The project really contains P21/P53; a whole-sentence lowercase switch
    # would select them even though the question is about genes inside P4/P2.
    anchored = resolve_document_scope(session, PROJECT, "P4 中 p53 和 p21 的表达有何差异？", None)
    assert _paper_nos(anchored) == ["P4"]

    ordinal = resolve_document_scope(session, PROJECT, "只讲第二篇中 p53 和 p21 的表达", None)
    assert _paper_nos(ordinal) == ["P2"]

    explicit = resolve_document_scope(session, PROJECT, "只讲 P4 中 p53 和 p21 的表达", None)
    assert _paper_nos(explicit) == ["P4"]


def test_exclusion_respects_an_explicit_document_scope(session: Session) -> None:
    documents = _seed_papers(session)
    scope = {"document_ids": [documents["P1"], documents["P2"], documents["P3"]]}

    selected = resolve_document_scope(session, PROJECT, "除了 P2，逐篇概括其余论文", scope)

    assert _paper_nos(selected) == ["P1", "P3"]


def test_explicit_empty_scope_stays_empty_with_a_paper_selection(session: Session) -> None:
    _seed_papers(session)

    assert resolve_document_scope(session, PROJECT, "只讲第二篇", {"document_ids": []}) == []
    assert resolve_document_scope(session, PROJECT, "除了 P2，逐篇概括其余论文", {"document_ids": []}) == []


# ---------------------------------------------------------------------------
# 2) Constructs must not pollute one another or the long-identifier contract
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("比较第二至第四篇", ["P2", "P3", "P4"]),
        ("对照Ｐ４～Ｐ２", ["P2", "P3", "P4"]),
        ("第二篇到第四篇和第十篇", ["P2", "P3", "P4", "P10"]),
        ("只讲 p2", ["P1", "P2", "P3", "P4", "P10"]),
        ("P4和P02", ["P2", "P4"]),
        ("P4和p02", ["P4"]),
        ("第十一篇", []),
        ("概括这5篇论文，尤其是第2页", ["P1", "P2", "P3", "P4", "P10"]),
    ],
)
def test_paper_selection_constructs_do_not_pollute_each_other(
    session: Session, question: str, expected: list[str]
) -> None:
    _seed_papers(session, ("P1", "P2", "P3", "P4", "P10"))

    documents = resolve_document_scope(session, PROJECT, question, None)

    assert _paper_nos(documents) == expected


def test_existing_reference_behaviours_remain_locked(session: Session) -> None:
    documents = _seed_papers(session)

    assert _paper_nos(resolve_document_scope(session, PROJECT, "P1的参与者有多少？", None)) == ["P1"]
    assert _paper_nos(resolve_document_scope(session, PROJECT, "P01的样本量", None)) == ["P1"]
    # P123 stays a long identifier (not P1..P99), so the question searches all papers.
    assert _paper_nos(resolve_document_scope(session, PROJECT, "P123 的样本量", None)) == list(ALL_PAPERS)
    pair_scope = {"document_ids": [documents["P3"], documents["P2"]]}
    assert _paper_nos(resolve_document_scope(session, PROJECT, "P1和P3的样本量", pair_scope)) == ["P3"]


# ---------------------------------------------------------------------------
# 3) The resolved ids are what the retrieval and model actually receive
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("除了 P2，逐篇概括其余论文", ["P1", "P3", "P4", "P5"]),
        ("只比较前两篇论文", ["P1", "P2"]),
        ("比较 P2 到 P4", ["P2", "P3", "P4"]),
        ("只讲第二篇", ["P2"]),
        ("比较 P1 和 P100", ["P1"]),
        ("除了 P2 外比较 P1 和 P3", ["P1", "P3"]),
        ("除了 P2 分析 P1 和 P3", ["P1", "P3"]),
        ("比较 p53 和 p21 的表达", ["P1", "P2", "P3", "P4", "P5"]),
    ],
)
async def test_model_request_contains_only_the_resolved_papers(
    database: Database, question: str, expected: list[str]
) -> None:
    with database.session() as active:
        documents = _seed_papers(active, fts=True)
        _add_conversation(active)

    turn = chat_service.create_turn(
        database,
        conversation_id="cnv_scope",
        question=question,
        project_id=PROJECT,
    )
    gateway = _StubGateway(
        {
            "query_rewrite": {"keywords": ["样本", "sample"]},
            "chat": {"statements": []},
        }
    )
    result = await _execute(database, gateway, turn["turn_id"])

    assert result["status"] == "complete", result
    payload = gateway.call_for("chat")["payload"]
    assert sorted({item["paper_no"] for item in payload["evidence"]}) == expected

    with database.session() as active:
        traces = active.execute(
            select(RetrievalTrace).where(RetrievalTrace.run_id == turn["run_id"])
        ).scalars().all()
    assert traces
    expected_ids = {documents[paper_no] for paper_no in expected}
    assert all(set(trace.filters_json["document_ids"]) == expected_ids for trace in traces)


async def test_model_request_anchor_does_not_add_lowercase_identifiers(database: Database) -> None:
    with database.session() as active:
        documents = _seed_papers(active, ("P1", "P2", "P3", "P4", "P5", "P21", "P53"), fts=True)
        _add_conversation(active)

    turn = chat_service.create_turn(
        database,
        conversation_id="cnv_scope",
        question="P4 中 p53 和 p21 的表达有何差异？",
        project_id=PROJECT,
    )
    gateway = _StubGateway(
        {
            "query_rewrite": {"keywords": ["样本", "sample"]},
            "chat": {"statements": []},
        }
    )
    result = await _execute(database, gateway, turn["turn_id"])

    assert result["status"] == "complete", result
    payload = gateway.call_for("chat")["payload"]
    assert {item["paper_no"] for item in payload["evidence"]} == {"P4"}
    with database.session() as active:
        traces = active.execute(
            select(RetrievalTrace).where(RetrievalTrace.run_id == turn["run_id"])
        ).scalars().all()
    assert traces
    assert all(set(trace.filters_json["document_ids"]) == {documents["P4"]} for trace in traces)


async def test_missing_p100_is_reported_without_a_model_request(database: Database) -> None:
    with database.session() as active:
        _seed_papers(active, fts=True)
        _add_conversation(active)

    turn = chat_service.create_turn(
        database,
        conversation_id="cnv_scope",
        question="只讲 P100",
        project_id=PROJECT,
    )
    gateway = _StubGateway(
        {
            "query_rewrite": {"keywords": ["样本", "sample"]},
            "chat": {"statements": []},
        }
    )
    result = await _execute(database, gateway, turn["turn_id"])

    assert result["status"] == "complete", result
    assert result["content"]["answer_status"] == "out_of_scope"
    text = result["content"]["text"]
    assert "指定的文献范围为空" in text
    assert "P 编号" in text
    assert "不会回退检索整个项目" in text
    assert gateway.calls == []
    with database.session() as active:
        traces = active.execute(
            select(RetrievalTrace).where(RetrievalTrace.run_id == turn["run_id"])
        ).scalars().all()
    assert traces == []
