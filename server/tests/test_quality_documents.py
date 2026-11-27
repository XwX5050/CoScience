"""Red-first correctness coverage for document persistence, state and facade.

Each test below failed before its fix for the reason named in the docstring:
deleted/merged documents could still be parsed, the production ``persist_parse``
had no process lock of its own (the task runner calls it directly), concurrent
imports could hand out the same ``paper_no``, restoring a merged source silently
resurrected it, ``include_deleted`` hid the merge target, the facade re-implemented
progress and merge preview instead of delegating, and the generic document query
was forced through the title-only filter.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import pathlib
import threading
from typing import Any

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import Database
from app.errors import CoScienceError
from app.ids import new_id
from app.models import Document, Evidence, Page, ParseRun, ReadingProgress
from app.parsing.pdf import PARSER_VERSION
from app.services import documents as documents_service
from app.services import documents_persist, documents_query
from app.services import merge as merge_service
from app.services import projects as projects_service
from tests.conftest import import_corpus


@pytest.fixture()
def runtime(tmp_path: pathlib.Path):
    settings = Settings(mode="mock", data_dir=tmp_path / "data", log_dir=tmp_path / "logs")
    db = Database(settings)
    db.migrate()
    yield db, settings
    db.dispose()


def _project(db: Database, name: str = "文档正确性") -> str:
    with db.session() as session:
        return projects_service.create_project(session, name=name).id


def _document(
    db: Database,
    project_id: str,
    *,
    paper_no: str = "P1",
    title: str = "Document",
    authors: list[str] | None = None,
    doi: str | None = None,
    file_sha256: str | None = None,
    status: str = "imported",
    quality: str = "unknown",
    deleted_at: dt.datetime | None = None,
    merged_into: str | None = None,
) -> str:
    document_id = new_id("doc")
    with db.session() as session:
        session.add(
            Document(
                id=document_id,
                project_id=project_id,
                paper_no=paper_no,
                title=title,
                authors_json=authors or [],
                doi=doi,
                file_sha256=file_sha256 or hashlib.sha256(document_id.encode()).hexdigest(),
                file_size=1,
                stored_path=f"/tmp/{document_id}.pdf",
                page_count=1,
                status=status,
                quality=quality,
                deleted_at=deleted_at,
                merged_into=merged_into,
            )
        )
        session.add(
            ReadingProgress(document_id=document_id, project_id=project_id, last_page_index=0, max_page_read=0, status="unread")
        )
    return document_id


def _parsed(*, pages: int = 1, blocks_per_page: int = 1) -> dict[str, Any]:
    page_rows = []
    for page_index in range(pages):
        blocks = [
            {
                "block_no": block_no,
                "reading_order": block_no,
                "text": f"Parse persistence sentence {page_index}-{block_no}.",
                "bbox": [0.1, 0.1, 0.9, 0.2],
                "indexed": True,
            }
            for block_no in range(blocks_per_page)
        ]
        page_rows.append(
            {
                "page_index": page_index,
                "width": 612.0,
                "height": 792.0,
                "rotation": 0,
                "text": " ".join(block["text"] for block in blocks),
                "blocks": blocks,
            }
        )
    return {
        "parser_version": PARSER_VERSION,
        "quality": "good",
        "text_layer_ratio": 1.0,
        "pages": page_rows,
    }


class _MutatingPages(list):
    """Insert a concurrent document mutation just after persist_parse starts.

    The first iteration happens after the initial state check and before any
    page/evidence write, which is exactly the delete-after-enqueue window the
    task runner creates.
    """

    def __init__(self, pages: list[dict[str, Any]], mutate: Any) -> None:
        super().__init__(pages)
        self._mutate = mutate
        self._mutated = False

    def __iter__(self):
        if not self._mutated:
            self._mutated = True
            self._mutate()
        return super().__iter__()


@pytest.mark.parametrize("state", ["deleted", "merged"])
def test_persist_parse_rejects_deleted_or_merged_document_at_start(runtime, state: str) -> None:
    """A document archived or merged before persistence must never receive a parse."""
    db, settings = runtime
    project_id = _project(db)
    master_id = _document(db, project_id, paper_no="P2", title="Master")
    document_id = _document(db, project_id, paper_no="P1")
    with db.session() as session:
        document = session.get(Document, document_id)
        assert document is not None
        if state == "deleted":
            document.deleted_at = dt.datetime.now(dt.UTC)
            document.status = "deleted"
        else:
            document.deleted_at = dt.datetime.now(dt.UTC)
            document.status = "deleted"
            document.merged_into = master_id

    with pytest.raises(CoScienceError) as caught:
        with db.session() as session:
            documents_service.persist_parse(session, settings, document_id, _parsed())
    assert caught.value.code == "CONFLICT"
    assert "删除" in caught.value.message or "合并" in caught.value.message

    with db.session() as session:
        assert session.execute(select(func.count()).select_from(ParseRun)).scalar_one() == 0
        assert session.execute(select(func.count()).select_from(Page)).scalar_one() == 0
        stored = session.get(Document, document_id)
        assert stored is not None
        assert stored.status == "deleted"


@pytest.mark.parametrize("state", ["deleted", "merged"])
def test_persist_parse_rechecks_state_immediately_before_write(runtime, state: str) -> None:
    """Deletion between the start check and the write must abort before rows are added."""
    db, settings = runtime
    project_id = _project(db)
    master_id = _document(db, project_id, paper_no="P2", title="Master")
    document_id = _document(db, project_id, paper_no="P1")

    def mutate() -> None:
        with db.session() as session:
            document = session.get(Document, document_id)
            assert document is not None
            document.deleted_at = dt.datetime.now(dt.UTC)
            document.status = "deleted"
            if state == "merged":
                document.merged_into = master_id

    parsed = _parsed()
    parsed["pages"] = _MutatingPages(parsed["pages"], mutate)

    with pytest.raises(CoScienceError) as caught:
        with db.session() as session:
            documents_service.persist_parse(session, settings, document_id, parsed)
    assert caught.value.code == "CONFLICT"

    with db.session() as session:
        stored = session.get(Document, document_id)
        assert stored is not None
        assert stored.deleted_at is not None
        assert stored.status == "deleted"
        assert session.execute(select(func.count()).select_from(ParseRun)).scalar_one() == 0
        assert session.execute(select(func.count()).select_from(Page)).scalar_one() == 0


class _RendezvousPages(list):
    """Release two writers only after both read the existing evidence set."""

    def __init__(self, pages: list[dict[str, Any]], barrier: threading.Barrier) -> None:
        super().__init__(pages)
        self._barrier = barrier

    def __iter__(self):
        try:
            self._barrier.wait(timeout=1.0)
        except threading.BrokenBarrierError:
            pass
        return super().__iter__()


def test_persist_parse_serializes_concurrent_writes_for_the_same_document(runtime) -> None:
    """Two sessions persisting the same parse must not race on the evidence PK or FTS."""
    db, settings = runtime
    project_id = _project(db)
    document_id = _document(db, project_id)
    barrier = threading.Barrier(2)
    parsed = _parsed(blocks_per_page=6)
    parsed["pages"] = _RendezvousPages(parsed["pages"], barrier)
    errors: list[BaseException] = []

    def worker(label: str) -> None:
        try:
            with db.session() as session:
                documents_service.persist_parse(session, settings, document_id, parsed, run_id=label)
        except BaseException as exc:  # noqa: BLE001 - surfaced in the assertion
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(f"run-{index}",)) for index in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not any(thread.is_alive() for thread in threads), "persist_parse deadlocked"
    assert not errors, errors

    with db.session() as session:
        assert session.execute(select(func.count()).select_from(ParseRun)).scalar_one() == 2
        assert session.execute(select(func.count()).select_from(Evidence)).scalar_one() == 6
        fts_rows = session.execute(text("SELECT COUNT(*) FROM evidence_fts WHERE document_id = :doc"), {"doc": document_id}).scalar_one()
        assert fts_rows == 6


def test_persist_parse_is_protected_by_a_process_rlock(runtime, monkeypatch: pytest.MonkeyPatch) -> None:
    """The task runner calls persist_parse directly, so the lock must live there."""
    db, settings = runtime
    project_id = _project(db)
    document_id = _document(db, project_id)
    inner = documents_persist._PERSIST_LOCK
    assert isinstance(inner, type(threading.RLock())), "the production lock must be reentrant"

    entered = threading.Event()
    release = threading.Event()

    class RecordingLock:
        def acquire(self) -> bool:
            inner.acquire()
            entered.set()
            release.wait(timeout=5)
            return True

        def release(self) -> None:
            inner.release()

    monkeypatch.setattr(documents_persist, "_PERSIST_LOCK", RecordingLock())
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            with db.session() as session:
                documents_service.persist_parse(session, settings, document_id, _parsed())
        except BaseException as exc:  # noqa: BLE001 - surfaced in the assertion
            errors.append(exc)

    thread = threading.Thread(target=worker)
    thread.start()
    assert entered.wait(timeout=5), "persist_parse did not take the process lock"
    release.set()
    thread.join(timeout=30)
    assert not thread.is_alive()
    assert not errors, errors


def test_closing_a_session_without_commit_releases_the_parse_lock(runtime) -> None:
    """A leaked process lock would block every later parse in the sidecar."""
    db, settings = runtime
    project_id = _project(db)
    document_id = _document(db, project_id)
    abandoned = Session(db.engine)
    documents_service.persist_parse(abandoned, settings, document_id, _parsed())
    abandoned.close()

    finished = threading.Event()
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            with db.session() as session:
                documents_service.persist_parse(session, settings, document_id, _parsed(blocks_per_page=2))
        except BaseException as exc:  # noqa: BLE001 - surfaced in the assertion
            errors.append(exc)
        finally:
            finished.set()

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    assert finished.wait(timeout=5), "the parse lock leaked after a session close"
    thread.join(timeout=5)
    assert not errors, errors


def _tiny_pdf(tmp_path: pathlib.Path, index: int) -> bytes:
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas

    target = tmp_path / f"concurrent_{index}.pdf"
    pdf = canvas.Canvas(str(target), pagesize=A4, invariant=1, pageCompression=1)
    pdf.setTitle(f"Concurrent import {index}")
    pdf.drawString(60, 700, f"Concurrent import body {index}")
    pdf.showPage()
    pdf.save()
    return target.read_bytes()


def test_import_paper_no_allocation_is_thread_safe(runtime, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Concurrent imports must receive distinct sequential paper numbers.

    The caller commits after ``import_bytes`` returns, so a lock around the max
    query alone would still let two sessions read the same committed maximum.
    """
    db, settings = runtime
    project_id = _project(db)
    payloads = [_tiny_pdf(tmp_path, index) for index in range(6)]
    barrier = threading.Barrier(len(payloads))
    original = documents_service._quick_metadata

    def rendezvous(path: pathlib.Path) -> dict[str, Any]:
        metadata = original(path)
        barrier.wait(timeout=5)
        return metadata

    monkeypatch.setattr(documents_service, "_quick_metadata", rendezvous)
    results: list[dict[str, Any]] = []
    errors: list[BaseException] = []

    def worker(index: int) -> None:
        try:
            with db.session() as session:
                results.append(
                    documents_service.import_bytes(session, settings, project_id, f"concurrent_{index}.pdf", payloads[index])
                )
        except BaseException as exc:  # noqa: BLE001 - surfaced in the assertion
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(len(payloads))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not any(thread.is_alive() for thread in threads), "import deadlocked"
    assert not errors, errors
    paper_nos = sorted((item["paper_no"] for item in results), key=lambda value: int(value[1:]))
    assert paper_nos == [f"P{index}" for index in range(1, len(payloads) + 1)]
    with db.session() as session:
        stored = session.execute(
            select(Document.paper_no).where(Document.project_id == project_id)
        ).scalars().all()
    assert sorted(stored, key=lambda value: int(value[1:])) == paper_nos


def test_paper_no_listing_sorts_numerically(runtime) -> None:
    """P10 must sort after P9, not between P1 and P2."""
    db, _settings = runtime
    project_id = _project(db)
    order = [4, 12, 1, 10, 2, 11, 3, 9, 5, 8, 6, 7]
    for index in order:
        _document(db, project_id, paper_no=f"P{index}", title=f"Paper {index}")

    with db.session() as session:
        listed = documents_service.list_documents(session, project_id)
        filtered = documents_service.list_documents_filtered(session, project_id)
    expected = [f"P{index}" for index in range(1, 13)]
    assert [item["paper_no"] for item in listed] == expected
    assert [item["paper_no"] for item in filtered] == expected


def test_include_deleted_listing_exposes_merged_into(runtime) -> None:
    """An archived listing must tell the caller which version absorbed the document."""
    db, _settings = runtime
    project_id = _project(db)
    master_id = _document(db, project_id, paper_no="P1", title="Master")
    source_id = _document(
        db,
        project_id,
        paper_no="P2",
        title="Source",
        status="deleted",
        deleted_at=dt.datetime.now(dt.UTC),
        merged_into=master_id,
    )

    with db.session() as session:
        archived = documents_service.list_documents(session, project_id, include_deleted=True)
        active = documents_service.list_documents(session, project_id)
    rows = {item["id"]: item for item in archived}
    assert rows[source_id]["merged_into"] == master_id
    assert rows[source_id]["deleted"] is True
    assert rows[master_id]["merged_into"] is None
    assert [item["id"] for item in active] == [master_id]


def test_restoring_a_merged_source_conflicts_with_undo_guidance(runtime) -> None:
    """Restore must not resurrect a merged source; undo is the only safe path."""
    db, _settings = runtime
    project_id = _project(db)
    master_id = _document(db, project_id, paper_no="P1", title="Master")
    source_id = _document(
        db,
        project_id,
        paper_no="P2",
        title="Source",
        status="deleted",
        deleted_at=dt.datetime.now(dt.UTC),
        merged_into=master_id,
    )

    with pytest.raises(CoScienceError) as caught:
        with db.session() as session:
            documents_service.soft_delete(session, source_id, False)
    assert caught.value.code == "CONFLICT"
    assert "撤销合并" in caught.value.message

    with db.session() as session:
        stored = session.get(Document, source_id)
        assert stored is not None
        assert stored.deleted_at is not None
        assert stored.merged_into == master_id


def test_merge_preview_delegates_to_the_authoritative_merge_service(runtime) -> None:
    """The facade preview must be the merge.py preview, with DOI/SHA-256 reasons."""
    db, _settings = runtime
    project_id = _project(db)
    _document(db, project_id, paper_no="P1", title="Version A", doi="10.9999/shared", file_sha256="a" * 64)
    _document(db, project_id, paper_no="P2", title="Version B", doi="10.9999/shared", file_sha256="b" * 64)
    _document(db, project_id, paper_no="P3", title="Copy A", file_sha256="c" * 64)
    _document(db, project_id, paper_no="P4", title="Copy B", file_sha256="c" * 64)

    with db.session() as session:
        delegated = documents_query.merge_preview(session, project_id)
        authoritative = merge_service.merge_preview(session, project_id)
    assert delegated == authoritative
    assert {group["key"].split(":", 1)[0] for group in delegated} == {"doi", "sha256"}
    assert all(group["basis"] in {"doi", "file_sha256"} for group in delegated)
    assert any("SHA-256" in group["reason"] for group in delegated)
    assert documents_query.merge_preview is not None
    assert documents_service.merge_preview is documents_query.merge_preview


def test_progress_has_a_single_implementation(runtime) -> None:
    """The facade must re-export the query implementation, not shadow it."""
    assert documents_service.get_progress is documents_query.get_progress
    assert documents_service.put_progress is documents_query.put_progress


def test_generic_query_matches_author_and_doi_in_the_service(runtime) -> None:
    """The generic query is broader than the title filter."""
    db, _settings = runtime
    project_id = _project(db)
    hopper_id = _document(
        db,
        project_id,
        paper_no="P1",
        title="Unrelated heading",
        authors=["Grace Hopper"],
        doi="10.5555/quantum-widget",
    )
    turing_id = _document(
        db,
        project_id,
        paper_no="P2",
        title="Logic and computability",
        authors=["Alan Turing"],
        doi="10.9999/decision-problem",
    )

    with db.session() as session:
        by_author = documents_service.list_documents_filtered(session, project_id, query="hopper")
        by_doi = documents_service.list_documents_filtered(session, project_id, query="10.9999")
        title_only = documents_service.list_documents_filtered(session, project_id, title="hopper")
    assert [item["id"] for item in by_author] == [hopper_id]
    assert [item["id"] for item in by_doi] == [turing_id]
    assert title_only == []


def test_documents_endpoint_generic_query_searches_author_and_doi(client, live_server, corpus) -> None:
    """The API must pass ``query`` to the generic filter, keeping ``title`` literal."""
    project = client.post("/api/v1/projects", json={"name": "通用搜索"}).json()
    document_id = import_corpus(client, project["id"], corpus[:1])["files"][0]["document_id"]
    with live_server["app"].state.db.session() as session:
        document = session.get(Document, document_id)
        assert document is not None
        document.title = "A heading without the searchable metadata"
        document.authors_json = ["Grace Hopper"]
        document.doi = "10.5555/quantum-widget"

    by_author = client.get(f"/api/v1/projects/{project['id']}/documents", params={"query": "hopper"})
    assert by_author.status_code == 200, by_author.text
    assert [item["id"] for item in by_author.json()["items"]] == [document_id]

    by_doi = client.get(f"/api/v1/projects/{project['id']}/documents", params={"query": "10.5555/quantum"})
    assert by_doi.status_code == 200, by_doi.text
    assert [item["id"] for item in by_doi.json()["items"]] == [document_id]

    title_only = client.get(f"/api/v1/projects/{project['id']}/documents", params={"title": "hopper"})
    assert title_only.status_code == 200, title_only.text
    assert title_only.json()["items"] == []


@pytest.mark.parametrize(
    ("code", "quality"),
    [("PDF_CORRUPTED", "corrupted"), ("PDF_ENCRYPTED", "encrypted")],
)
def test_mark_parse_failed_records_status_and_quality(runtime, code: str, quality: str) -> None:
    """The shared failure marker owns Document.status/quality for PDF errors."""
    db, _settings = runtime
    project_id = _project(db)
    document_id = _document(db, project_id, status="parsed", quality="good")

    with db.session() as session:
        changed = documents_service.mark_parse_failed(session, document_id, code)
    assert changed is True
    with db.session() as session:
        stored = session.get(Document, document_id)
        assert stored is not None
        assert stored.status == "failed"
        assert stored.quality == quality


def test_mark_parse_failed_does_not_resurrect_an_archived_document(runtime) -> None:
    """A failed parse finishing after archival must leave the deleted state alone."""
    db, _settings = runtime
    project_id = _project(db)
    document_id = _document(
        db,
        project_id,
        status="deleted",
        deleted_at=dt.datetime.now(dt.UTC),
    )

    with db.session() as session:
        changed = documents_service.mark_parse_failed(session, document_id, "PDF_CORRUPTED")
    assert changed is False
    with db.session() as session:
        stored = session.get(Document, document_id)
        assert stored is not None
        assert stored.status == "deleted"
        assert stored.deleted_at is not None
        assert stored.quality == "unknown"


def test_parse_document_records_pdf_failures_through_the_shared_marker(
    runtime, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The synchronous parse path writes the same status/quality as the task path."""
    db, settings = runtime
    project_id = _project(db)
    document_id = _document(db, project_id, status="imported")
    stored = settings.projects_dir / project_id / "files" / "paper.pdf"
    stored.parent.mkdir(parents=True, exist_ok=True)
    stored.write_bytes(b"%PDF-1.4\n")
    with db.session() as session:
        document = session.get(Document, document_id)
        assert document is not None
        document.stored_path = str(stored)

    monkeypatch.setattr(documents_persist, "parse_sync", lambda path: (_ for _ in ()).throw(PermissionError("locked")))
    with db.session() as session:
        with pytest.raises(CoScienceError) as caught:
            documents_service.parse_document(session, settings, document_id)
        assert caught.value.code == "PDF_ENCRYPTED"
        session.commit()
    with db.session() as session:
        document = session.get(Document, document_id)
        assert document is not None
        assert document.status == "failed"
        assert document.quality == "encrypted"

    monkeypatch.setattr(documents_persist, "parse_sync", lambda path: (_ for _ in ()).throw(ValueError("broken")))
    with db.session() as session:
        with pytest.raises(CoScienceError) as caught:
            documents_service.parse_document(session, settings, document_id)
        assert caught.value.code == "PDF_CORRUPTED"
        session.commit()
    with db.session() as session:
        document = session.get(Document, document_id)
        assert document is not None
        assert document.status == "failed"
        assert document.quality == "corrupted"
