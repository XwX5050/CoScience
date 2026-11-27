"""Scoped FTS regressions: a document scope must not silently degrade to LIKE.

The candidate SQL joins ``evidence_fts`` with ``documents`` and ``evidence``;
both joined tables expose ``document_id``, so an unqualified scope predicate is
ambiguous. That error used to be swallowed by the broad fallback handler and the
search silently reported ``like_fallback`` even though the FTS route works.
Soft-deleted documents must still never contribute candidates on either route,
and a real SQL failure must leave a sanitized log record instead of silence.
"""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from app import observability
from app.db import ensure_fts
from app.models import Base, Block, Document, Evidence, Project
from app.services import retrieval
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
    fts_rows: list[dict[str, Any]] = []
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


def _ids(candidates) -> set[str]:
    return {evidence_id for evidence_id, _ in candidates.rows}


# ---------------------------------------------------------------------------
# collect_candidates keeps the FTS route when a scope is present
# ---------------------------------------------------------------------------


def test_scoped_collect_candidates_keeps_fts_strategy(db: Session) -> None:
    _add_document(db, "doc1", "P1", ["sample active one"])
    _add_document(db, "doc2", "P2", ["sample active two"])

    candidates = collect_candidates(db, project_id="p1", query="sample", document_ids=["doc1"])

    assert candidates.strategy == "fts5_trigram"
    assert _ids(candidates) == {"EV-doc1-0"}


def test_scoped_collect_candidates_excludes_stale_document(db: Session) -> None:
    _add_document(db, "doc1", "P1", ["sample active"])
    _add_document(db, "gone", "P2", [f"sample stale {index}" for index in range(5)], deleted=True)

    candidates = collect_candidates(db, project_id="p1", query="sample", document_ids=["doc1", "gone"], limit=1)

    assert candidates.strategy == "fts5_trigram"
    assert _ids(candidates) == {"EV-doc1-0"}


# ---------------------------------------------------------------------------
# search keeps the FTS strategy and the scope
# ---------------------------------------------------------------------------


def test_scoped_search_keeps_fts_strategy_and_scope(db: Session) -> None:
    _add_document(db, "doc1", "P1", ["sample active one"])
    _add_document(db, "doc2", "P2", ["sample active two"])

    payload = retrieval.search(db, project_id="p1", query="sample", document_ids=["doc1"])

    assert payload["strategy"] == "fts5_trigram"
    assert {item["document_id"] for item in payload["results"]} == {"doc1"}


def test_scoped_search_excludes_stale_document(db: Session) -> None:
    _add_document(db, "doc1", "P1", ["sample active"])
    _add_document(db, "gone", "P2", [f"sample stale {index}" for index in range(5)], deleted=True)

    payload = retrieval.search(db, project_id="p1", query="sample", document_ids=["doc1", "gone"], limit=1)

    assert payload["strategy"] == "fts5_trigram"
    assert {item["document_id"] for item in payload["results"]} == {"doc1"}


# ---------------------------------------------------------------------------
# negative_check_result inherits the scoped route
# ---------------------------------------------------------------------------


def test_scoped_negative_check_result_uses_fts(db: Session) -> None:
    _add_document(db, "doc1", "P1", ["sample active one"])
    _add_document(db, "doc2", "P2", ["sample active two"])

    result = retrieval.negative_check_result(db, "p1", "doc1", ["sample"])

    assert result.hit_count == 1
    assert result.evidence_ids == ("EV-doc1-0",)
    assert result.strategies == ("fts5_trigram",)


def test_scoped_negative_check_result_on_stale_document_is_empty(db: Session) -> None:
    _add_document(db, "gone", "P2", ["sample stale"], deleted=True)

    result = retrieval.negative_check_result(db, "p1", "gone", ["sample"])

    assert result.hit_count == 0
    assert result.evidence_ids == ()
    assert result.strategies == ("none",)


# ---------------------------------------------------------------------------
# a real FTS SQL failure falls back, but leaves a sanitized warning
# ---------------------------------------------------------------------------


class _FailingFtsSession:
    """Delegates to the real session except for the FTS SELECT."""

    def __init__(self, session: Session) -> None:
        self._session = session
        self.fts_attempts = 0

    def execute(self, statement, params=None):  # noqa: ANN001 - mirrors Session.execute
        if "evidence_fts MATCH" in str(statement):
            self.fts_attempts += 1
            raise RuntimeError("ambiguous column name: document_id")
        if params is None:
            return self._session.execute(statement)
        return self._session.execute(statement, params)


def test_fts_sql_failure_falls_back_with_sanitized_log(db: Session, tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    _add_document(db, "doc1", "P1", ["sample active"])
    logger = observability.JsonlLogger(tmp_path / "logs")
    monkeypatch.setattr(observability, "_LOGGER", logger)
    failing = _FailingFtsSession(db)

    candidates = collect_candidates(failing, project_id="p1", query="sample", document_ids=["doc1"])

    assert failing.fts_attempts == 1
    assert candidates.strategy == "like_fallback"
    assert _ids(candidates) == {"EV-doc1-0"}

    records = [
        json.loads(line)
        for line in (tmp_path / "logs" / "sidecar.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    matching = [record for record in records if record.get("event") == "retrieval.fts_fallback"]
    assert len(matching) == 1, records
    record = matching[0]
    assert record["level"] == "warning"
    assert record["error_type"] == "RuntimeError"
    assert record["query_len"] == len("sample")
    assert record["scope_size"] == 1
    serialized = json.dumps(record, ensure_ascii=False)
    assert "sample" not in serialized
    assert "doc1" not in serialized
    assert "ambiguous column name" not in serialized
