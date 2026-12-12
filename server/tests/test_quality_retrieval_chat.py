"""Final correctness regressions for retrieval, numeric, vector and chat scope.

Each test pins a defect proved by the independent quality review:

1. The FTS candidate window must filter ``Evidence.state == "active"`` before
   its LIMIT, so stale rows cannot crowd out the only active hit.
2. ``verify_numbers`` must ignore identifier/Figure/page/DOI metadata on the
   evidence side while keeping a real ``96 participants`` measurement.
3. Vector work must own a short-lived session in the worker thread, must only
   query the missing ``quote_hash`` values, and must roll back a write
   conflict so keyword retrieval still works afterwards.
4. A question naming an unknown paper (``P9``) or an explicit scope that does
   not intersect the paper references must stay empty, never widen to the
   whole project; its message differs from a project that has no documents.
5. Scope document/evidence ids must be string arrays, otherwise HTTP 422.
6. A cancelled turn is not overwritten by ``_fail_turn``.
7. A negative-check row already bound to a claim is not returned as unclaimed.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.api.v1 import evidence as evidence_api
from app.config import Settings
from app.db import Database, ensure_fts
from app.errors import CoScienceError
from app.models import (
    Base,
    Block,
    Conversation,
    Document,
    Evidence,
    EvidenceVector,
    Message,
    NegativeCheck,
    Page,
    ParseRun,
    Project,
    Turn,
)
from app.services import chat as chat_service
from app.services import numeric, retrieval, vector_index
from app.services.cancellation import cancellations
from app.services.chat_scope import resolve_document_scope
from app.services.retrieval_candidates import collect_candidates

# ---------------------------------------------------------------------------
# fixtures and seed helpers
# ---------------------------------------------------------------------------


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
    settings = Settings(mode="mock", data_dir=tmp_path / "data", log_dir=tmp_path / "logs", vector_search=False)
    db = Database(settings)
    db.migrate()
    ensure_fts(db.engine)
    yield db
    db.dispose()


def _add_project(active: Session, project_id: str) -> None:
    if active.get(Project, project_id) is None:
        active.add(Project(id=project_id, name=project_id))
        active.flush()


def _add_document(
    active: Session,
    document_id: str,
    paper_no: str,
    quotes: list[str],
    *,
    project_id: str = "p1",
    states: list[str] | None = None,
    deleted: bool = False,
    fts: bool = False,
) -> tuple[Document, list[Evidence]]:
    _add_project(active, project_id)
    document = Document(
        id=document_id,
        project_id=project_id,
        paper_no=paper_no,
        title=paper_no,
        file_sha256=f"{document_id:0<64}"[:64],
        stored_path=f"/tmp/{document_id}.pdf",
        page_count=1,
        deleted_at=None,
    )
    active.add(document)
    active.flush()
    parse_run = ParseRun(id=f"pr_{document_id}", document_id=document_id, status="succeeded")
    active.add(parse_run)
    active.flush()
    page = Page(id=f"pg_{document_id}", document_id=document_id, parse_run_id=parse_run.id, pdf_page_index=0)
    active.add(page)
    active.flush()
    active.add(
        Block(
            id=f"b_{document_id}",
            document_id=document_id,
            page_id=page.id,
            page_index=0,
            block_no=1,
            reading_order=1,
            text=" ".join(quotes),
            section="results",
            indexed=True,
        )
    )
    active.flush()
    evidence_rows: list[Evidence] = []
    for index, quote in enumerate(quotes):
        evidence = Evidence(
            id=f"EV-{document_id}-{index}",
            project_id=project_id,
            document_id=document_id,
            block_id=f"b_{document_id}",
            page_id=page.id,
            page_index=0,
            quote_raw=quote,
            quote_norm=quote.lower(),
            quote_hash=f"hash-{document_id}-{index}",
            bbox_json=[0.0, 0.0, 1.0, 1.0],
            char_start=0,
            char_end=len(quote),
            state=(states[index] if states else "active"),
        )
        active.add(evidence)
        evidence_rows.append(evidence)
    active.flush()
    if deleted:
        document.deleted_at = document.created_at
        active.flush()
    if fts:
        active.execute(
            text(
                "INSERT INTO evidence_fts(evidence_id, project_id, document_id, page_index, body) "
                "VALUES (:evidence_id, :project_id, :document_id, :page_index, :body)"
            ),
            [
                {
                    "evidence_id": evidence.id,
                    "project_id": project_id,
                    "document_id": document_id,
                    "page_index": 0,
                    "body": evidence.quote_raw,
                }
                for evidence in evidence_rows
            ],
        )
        active.flush()
    return document, evidence_rows


def _seed_database(
    database: Database,
    document_id: str = "d1",
    paper_no: str = "P1",
    quotes: tuple[str, ...] = ("sample quote",),
    *,
    project_id: str = "p1",
    states: list[str] | None = None,
    deleted: bool = False,
    fts: bool = False,
) -> tuple[str, list[str]]:
    with database.session() as active:
        document, evidence_rows = _add_document(
            active,
            document_id,
            paper_no,
            list(quotes),
            project_id=project_id,
            states=states,
            deleted=deleted,
            fts=fts,
        )
        return document.id, [evidence.id for evidence in evidence_rows]


def _add_conversation(active: Session, conversation_id: str, project_id: str | None) -> None:
    active.add(
        Conversation(
            id=conversation_id,
            project_id=project_id,
            title="测试会话",
            scope_json={"project_id": project_id},
        )
    )
    active.flush()


def _vector_settings(tmp_path) -> Settings:
    return Settings(data_dir=tmp_path / "data", log_dir=tmp_path / "logs", vector_search=True)


class _StubGateway:
    """Duck-typed gateway with canned stage payloads and call capture."""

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
# 1) FTS candidate window: state filter before LIMIT
# ---------------------------------------------------------------------------


def test_fts_candidate_window_excludes_stale_evidence_before_its_limit(session: Session) -> None:
    stale_quotes = ["sample" for _ in range(30)]
    # The active row is longer, so its bm25 score is worse than every stale row.
    active_quote = (
        "sample active with a substantially longer context so its bm25 rank is "
        "worse than the short stale rows"
    )
    _add_document(
        session,
        "d1",
        "P1",
        [*stale_quotes, active_quote],
        states=["superseded" for _ in range(30)] + ["active"],
        fts=True,
    )

    candidates = collect_candidates(session, project_id="p1", query="sample", limit=1)
    assert [evidence_id for evidence_id, _ in candidates.rows] == ["EV-d1-30"]

    payload = retrieval.search(session, project_id="p1", query="sample", limit=1, per_document=1)
    assert [item["evidence_id"] for item in payload["results"]] == ["EV-d1-30"]


# ---------------------------------------------------------------------------
# 2) numeric support: evidence-side metadata is not a measurement
# ---------------------------------------------------------------------------


def test_evidence_side_metadata_is_not_a_numeric_support_source() -> None:
    evidence = (
        "See Figure 3 and page 42; identifier 8e02236d-053f-4302-9c4a-33cbcd4f6f1a. "
        "The study enrolled 96 participants in 2020."
    )
    # The real measurement stays verifiable, and a nearby look-alike does not.
    assert numeric.verify_numbers("The study had 96 participants.", [evidence]).ok
    assert not numeric.verify_numbers("The study had 97 participants.", [evidence]).ok
    # Page/Figure/UUID digits must not support factual claims either.
    assert not numeric.verify_numbers("The study had 42 participants.", [evidence]).ok
    assert not numeric.verify_numbers("The study had 3 participants.", [evidence]).ok
    assert not numeric.verify_numbers("The study had 8 participants.", [evidence]).ok

    doi_evidence = "doi:10.1371/journal.pone.0088989 enrolled 96 participants"
    assert not numeric.verify_numbers("The study had 1371 participants.", [doi_evidence]).ok

    year_evidence = "The study was published in 2019年 with 96 participants"
    assert not numeric.verify_numbers("The study had 2019 participants.", [year_evidence]).ok


# ---------------------------------------------------------------------------
# 3) vector work owns its session and only queries missing quote hashes
# ---------------------------------------------------------------------------


def test_ensure_vectors_queries_only_missing_quote_hashes(session: Session, tmp_path) -> None:
    _, evidence_rows = _add_document(session, "d1", "P1", ["first sample", "second sample"])
    session.add(
        EvidenceVector(
            evidence_id=evidence_rows[0].id,
            quote_hash=evidence_rows[0].quote_hash,
            model=vector_index.MODEL_VERSION,
            dim=2,
            vector_json=[1.0, 0.0],
        )
    )
    session.flush()

    statements: list[str] = []
    engine = session.get_bind()

    def record(conn, cursor, statement, parameters, context, executemany):  # type: ignore[no-untyped-def]
        if "FROM EVIDENCE_VECTORS" in statement.upper():
            statements.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    vector_index.set_embedder_for_tests(lambda texts: [[0.0, 1.0] for _ in texts])
    try:
        stats = vector_index.ensure_vectors(session, _vector_settings(tmp_path), project_id="p1")
    finally:
        vector_index.set_embedder_for_tests(None)
        event.remove(engine, "before_cursor_execute", record)

    assert stats == {"embedded": 1, "reused": 1}, stats
    assert any("QUOTE_HASH IN" in statement.upper() for statement in statements), statements
    for statement in statements:
        upper = statement.upper()
        assert (
            "EVIDENCE_ID IN" in upper or "QUOTE_HASH IN" in upper or "EVIDENCE_ID =" in upper
        ), statement


def test_vector_rank_accepts_a_database_and_commits_the_worker_session(database: Database, tmp_path) -> None:
    _, evidence_ids = _seed_database(database, "d1", "P1", ("sample quote",))
    vector_index.set_embedder_for_tests(lambda texts: [[1.0, 0.0] for _ in texts])
    try:
        result = vector_index.vector_rank(
            database,
            _vector_settings(tmp_path),
            project_id="p1",
            question="sample",
        )
    finally:
        vector_index.set_embedder_for_tests(None)

    assert result["ready"] is True, result
    assert result["ids"] == evidence_ids, result
    with database.session() as active:
        stored = list(active.execute(select(EvidenceVector)).scalars())
    assert [row.evidence_id for row in stored] == evidence_ids


def test_vector_write_conflict_rolls_back_and_keyword_search_still_works(database: Database, tmp_path) -> None:
    _seed_database(database, "d1", "P1", ("sample quote",))

    def conflict(conn, cursor, statement, parameters, context, executemany):  # type: ignore[no-untyped-def]
        if statement.lstrip().upper().startswith("INSERT INTO EVIDENCE_VECTORS"):
            raise IntegrityError(
                "INSERT INTO evidence_vectors",
                parameters,
                Exception("UNIQUE constraint failed: evidence_vectors.evidence_id"),
            )

    event.listen(database.engine, "before_cursor_execute", conflict)
    vector_index.set_embedder_for_tests(lambda texts: [[1.0, 0.0] for _ in texts])
    try:
        with database.session() as active:
            result = vector_index.vector_rank(
                active,
                _vector_settings(tmp_path),
                project_id="p1",
                question="sample",
            )
            assert result["ready"] is False, result
            payload = retrieval.search(active, project_id="p1", query="sample")
            assert [item["evidence_id"] for item in payload["results"]] == ["EV-d1-0"]
            assert active.execute(select(EvidenceVector)).scalars().all() == []
    finally:
        vector_index.set_embedder_for_tests(None)
        event.remove(database.engine, "before_cursor_execute", conflict)


async def test_chat_vector_worker_does_not_share_the_turn_session(database: Database, monkeypatch) -> None:
    _seed_database(database, "d1", "P1", ("sample quote",))
    with database.session() as active:
        _add_conversation(active, "cnv_vector", "p1")
    turn = chat_service.create_turn(
        database,
        conversation_id="cnv_vector",
        question="sample",
        project_id="p1",
        scope={},
    )

    captured: dict[str, Any] = {}

    def fake_vector(source, settings, **kwargs):  # type: ignore[no-untyped-def]
        captured["source"] = source
        captured["thread"] = threading.current_thread()
        return {"ready": False, "reason": "test", "ids": [], "embedded": 0, "reused": 0}

    monkeypatch.setattr(chat_service, "vector_rank", fake_vector)
    gateway = _StubGateway({"query_rewrite": {"keywords": []}, "chat": {"statements": []}})
    result = await _execute(database, gateway, turn["turn_id"])

    assert result["status"] == "complete", result
    assert captured["source"] is database
    assert not isinstance(captured["source"], Session)
    assert captured["thread"] is not threading.main_thread()


async def test_evidence_route_vector_worker_does_not_share_the_request_session(
    database: Database, monkeypatch
) -> None:
    _seed_database(database, "d1", "P1", ("sample quote",))
    captured: dict[str, Any] = {}

    def fake_vector(source, settings, **kwargs):  # type: ignore[no-untyped-def]
        captured["source"] = source
        return {"ready": False, "reason": "test", "ids": [], "embedded": 0, "reused": 0}

    monkeypatch.setattr(evidence_api, "vector_rank", fake_vector)
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(db=database, settings=database.settings))
    )
    payload = await evidence_api.list_evidence(
        request,
        project_id="p1",
        query="sample",
        document_id=None,
        limit=5,
    )

    assert captured["source"] is database
    assert not isinstance(captured["source"], Session)
    assert [item["evidence_id"] for item in payload["results"]] == ["EV-d1-0"]


# ---------------------------------------------------------------------------
# 4) scope: unknown P refs and empty intersections never widen
# ---------------------------------------------------------------------------


def test_scope_ids_and_paper_refs_with_empty_intersection_stay_empty(session: Session) -> None:
    _add_document(session, "d1", "P1", ["样本一"])
    _add_document(session, "d2", "P2", ["样本二"])

    assert resolve_document_scope(session, "p1", "P9 的样本量", None) == []
    assert resolve_document_scope(session, "p1", "比较P1和P9", {"document_ids": ["d2"]}) == []


async def test_empty_scope_message_differs_from_a_project_without_documents(database: Database) -> None:
    _seed_database(database, "d1", "P1", ("样本 96 名",))
    with database.session() as active:
        _add_project(active, "p2")
        _add_conversation(active, "cnv_empty_scope", "p1")
        _add_conversation(active, "cnv_no_docs", "p2")

    empty_turn = chat_service.create_turn(
        database,
        conversation_id="cnv_empty_scope",
        question="P9 的样本量是多少？",
        project_id="p1",
    )
    empty_gateway = _StubGateway({"query_rewrite": {"keywords": []}, "chat": {"statements": []}})
    empty_result = await _execute(database, empty_gateway, empty_turn["turn_id"])

    assert empty_result["status"] == "complete", empty_result
    assert empty_result["content"]["answer_status"] == "out_of_scope"
    assert "指定的文献范围为空" in empty_result["content"]["text"]
    assert empty_gateway.calls == []

    no_docs_turn = chat_service.create_turn(
        database,
        conversation_id="cnv_no_docs",
        question="样本量是多少？",
        project_id="p2",
    )
    no_docs_gateway = _StubGateway({"query_rewrite": {"keywords": []}, "chat": {"statements": []}})
    no_docs_result = await _execute(database, no_docs_gateway, no_docs_turn["turn_id"])

    assert no_docs_result["status"] == "complete", no_docs_result
    assert "当前还没有可检索的文献" in no_docs_result["content"]["text"]
    assert no_docs_gateway.calls == []


@pytest.mark.parametrize(
    "scope",
    [
        {"document_ids": "d1"},
        {"document_ids": ["d1", 2]},
        {"evidence_ids": "EV-d1-0"},
        {"evidence_ids": [None]},
    ],
)
def test_create_turn_rejects_non_string_scope_ids_with_422(database: Database, scope: dict[str, Any]) -> None:
    _seed_database(database, "d1", "P1", ("sample quote",))
    with database.session() as active:
        _add_conversation(active, "cnv_scope_types", "p1")

    with pytest.raises(CoScienceError) as caught:
        chat_service.create_turn(
            database,
            conversation_id="cnv_scope_types",
            question="sample",
            project_id="p1",
            scope=scope,
        )

    assert caught.value.code == "VALIDATION_FAILED"
    assert caught.value.http_status == 422


def test_turn_scope_id_types_return_422_over_http(client) -> None:
    project = client.post("/api/v1/projects", json={"name": "scope 类型边界"}).json()
    conversation = client.post("/api/v1/conversations", json={"project_id": project["id"]}).json()
    for scope in (
        {"document_ids": "d1"},
        {"document_ids": [1]},
        {"evidence_ids": "EV-1"},
        {"evidence_ids": [None]},
    ):
        response = client.post(
            f"/api/v1/conversations/{conversation['id']}/turns",
            json={"question": "样本量是多少？", "scope": scope},
        )
        assert response.status_code == 422, (scope, response.text)
        assert response.json()["code"] == "VALIDATION_FAILED", response.text


# ---------------------------------------------------------------------------
# 5) cancellation and negative-check cache state
# ---------------------------------------------------------------------------


class _CancelThenFailGateway:
    def __init__(self, database: Database, turn_id: str) -> None:
        self.database = database
        self.turn_id = turn_id
        self.stages: list[str] = []

    async def complete_structured(self, contract: Any, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        self.stages.append(str(contract))
        return {"keywords": [], "_meta": {"model_call_id": "mc_rewrite", "provider_mode": "mock"}}

    async def run_agent(self, contract: Any, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        self.stages.append(str(contract))
        chat_service.cancel_turn(self.database, self.turn_id)
        raise CoScienceError("MODEL_TIMEOUT")


async def test_cancelled_turn_is_not_overwritten_by_fail_turn(database: Database) -> None:
    _seed_database(database, "d1", "P1", ("sample quote",))
    with database.session() as active:
        _add_conversation(active, "cnv_cancel", "p1")
    turn = chat_service.create_turn(
        database,
        conversation_id="cnv_cancel",
        question="sample",
        project_id="p1",
        scope={},
    )

    gateway = _CancelThenFailGateway(database, turn["turn_id"])
    result = await _execute(database, gateway, turn["turn_id"])

    assert result["status"] == "cancelled", result
    with database.session() as active:
        turn_row = active.get(Turn, turn["turn_id"])
        assistant = active.execute(
            select(Message).where(
                Message.conversation_id == "cnv_cancel",
                Message.run_id == turn["run_id"],
                Message.role == "assistant",
            )
        ).scalars().one()
    assert turn_row is not None and turn_row.status == "cancelled", turn_row.status if turn_row else None
    assert assistant.status == "cancelled", assistant.status


def test_bound_negative_check_is_never_returned_as_unclaimed(session: Session) -> None:
    _add_document(session, "doc1", "P1", ["参与者 96 名，研究采用问卷调查。"])
    wide = ["方法", "实验", "method", "experiment"]

    first = retrieval.negative_check(session, "p1", "doc1", wide)
    narrow = retrieval.negative_check(session, "p1", "doc1", ["method"])
    claimed = retrieval.negative_check(session, "p1", "doc1", ["method"], claim_id="clm-A")
    again = retrieval.negative_check(session, "p1", "doc1", wide)

    assert narrow["negative_check_id"] == first["negative_check_id"]
    assert claimed["negative_check_id"] == first["negative_check_id"]
    assert again["negative_check_id"] != claimed["negative_check_id"]
    rows = list(session.execute(select(NegativeCheck)).scalars())
    assert {row.claim_id for row in rows} == {None, "clm-A"}, [(row.id, row.claim_id) for row in rows]
    bound = next(row for row in rows if row.claim_id == "clm-A")
    assert bound.id == claimed["negative_check_id"]
    unclaimed = next(row for row in rows if row.claim_id is None)
    assert unclaimed.id == again["negative_check_id"]
