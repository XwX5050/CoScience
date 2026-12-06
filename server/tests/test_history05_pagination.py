"""HISTORY05: a 202-message conversation must be reachable page by page.

The user-visible defect was recorded before the fix:

* ``GET /conversations/{id}/messages?limit=200`` returned seq 3..202 for a
  202-message conversation, and
* neither the route nor the service exposed an older-than cursor, while the
  frontend hard-coded ``limit=200``.

These tests keep that reproduction: the latest window is still allowed (old
callers keep working) but it now carries ``has_more``/``next_before_seq``, and
following the cursor must reassemble seq 1..202 exactly once, in ascending
order, with explicit boundaries.
"""

from __future__ import annotations

import pathlib
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from app.config import Settings
from app.db import Database
from app.main import create_app
from app.models import Conversation, Message
from app.services import chat as chat_service

CONVERSATION_ID = "cnv_history05"


@pytest.fixture()
def db(tmp_path: pathlib.Path) -> Database:
    settings = Settings(mode="mock", data_dir=tmp_path, log_dir=tmp_path / "logs", vector_search=False)
    database = Database(settings)
    database.migrate()
    yield database
    database.dispose()


def _add_conversation(session: Any, conversation_id: str = CONVERSATION_ID, project_id: str | None = None) -> None:
    session.add(
        Conversation(
            id=conversation_id,
            project_id=project_id,
            title="202 条消息的会话",
            scope_json={"project_id": project_id},
        )
    )
    session.flush()


def _add_messages(session: Any, conversation_id: str = CONVERSATION_ID, count: int = 202) -> None:
    for seq in range(1, count + 1):
        session.add(
            Message(
                id=f"msg_{seq:03d}",
                conversation_id=conversation_id,
                seq=seq,
                role="user" if seq % 2 else "assistant",
                status="complete",
                content_json={"text": f"消息 {seq}"},
            )
        )
    session.flush()


def _pages(db: Database, limit: int = 50, conversation_id: str = CONVERSATION_ID) -> list[dict[str, Any]]:
    pages: list[dict[str, Any]] = []
    before_seq: int | None = None
    with db.session() as session:
        while True:
            page = chat_service.list_message_page(
                session, conversation_id, limit=limit, before_seq=before_seq
            )
            pages.append(page)
            if not page["has_more"]:
                break
            before_seq = page["next_before_seq"]
    return pages


def test_latest_legacy_window_still_returns_seq_3_to_202(db: Database) -> None:
    """The pre-fix reproduction: old ``limit`` calls keep the latest window."""
    with db.session() as session:
        _add_conversation(session)
        _add_messages(session)

    with db.session() as session:
        items = chat_service.list_messages(session, CONVERSATION_ID, limit=200)

    assert [item["seq"] for item in items] == list(range(3, 203))


def test_pages_reassemble_202_messages_in_ascending_order_without_duplicates(db: Database) -> None:
    with db.session() as session:
        _add_conversation(session)
        _add_messages(session)

    pages = _pages(db, limit=50)
    collected: list[dict[str, Any]] = []
    for page in pages:
        assert [item["seq"] for item in page["items"]] == sorted(item["seq"] for item in page["items"])
        collected = [*page["items"], *collected]

    assert [item["seq"] for item in collected] == list(range(1, 203))
    assert len({item["id"] for item in collected}) == 202
    assert len({item["seq"] for item in collected}) == 202
    assert pages[-1]["has_more"] is False
    assert pages[-1]["next_before_seq"] is None


def test_each_page_cursor_is_the_exclusive_oldest_boundary(db: Database) -> None:
    with db.session() as session:
        _add_conversation(session)
        _add_messages(session)

    pages = _pages(db, limit=50)
    for page in pages[:-1]:
        assert page["has_more"] is True
        assert page["next_before_seq"] == page["items"][0]["seq"]
        assert len(page["items"]) == 50


def test_before_seq_is_exclusive_and_stops_at_the_first_message(db: Database) -> None:
    with db.session() as session:
        _add_conversation(session)
        _add_messages(session, count=5)

    with db.session() as session:
        page = chat_service.list_message_page(session, CONVERSATION_ID, limit=10, before_seq=3)
        empty = chat_service.list_message_page(session, CONVERSATION_ID, limit=10, before_seq=1)

    assert [item["seq"] for item in page["items"]] == [1, 2]
    assert page["has_more"] is False
    assert page["next_before_seq"] is None
    assert empty == {"items": [], "has_more": False, "next_before_seq": None}


def test_empty_conversation_has_no_page(db: Database) -> None:
    with db.session() as session:
        _add_conversation(session, "cnv_empty")
        empty = chat_service.list_message_page(session, "cnv_empty", limit=10)

    assert empty == {"items": [], "has_more": False, "next_before_seq": None}


def test_branch_copies_only_the_fork_window_and_paginates_it(db: Database) -> None:
    with db.session() as session:
        _add_conversation(session)
        _add_messages(session, count=12)

    with db.session() as session:
        branch = chat_service.create_branch(session, parent_id=CONVERSATION_ID, message_id="msg_006")

    with db.session() as session:
        copied = list(
            session.execute(
                select(Message).where(Message.conversation_id == branch.id).order_by(Message.seq)
            ).scalars()
        )
        page = chat_service.list_message_page(session, branch.id, limit=4)

    assert [message.seq for message in copied] == list(range(1, 7))
    assert [item["seq"] for item in page["items"]] == [3, 4, 5, 6]
    assert page["has_more"] is True
    assert page["next_before_seq"] == 3


def test_http_messages_exposes_cursor_and_validates_bounds(tmp_path: pathlib.Path) -> None:
    settings = Settings(
        mode="mock",
        data_dir=tmp_path / "data",
        log_dir=tmp_path / "logs",
        vector_search=False,
    )
    app = create_app(settings, token="history05-token")
    with app.state.db.session() as session:
        _add_conversation(session)
        _add_messages(session)

    async def exercise() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            headers={"X-CoScience-Token": "history05-token"},
        ) as client:
            first = await client.get(f"/api/v1/conversations/{CONVERSATION_ID}/messages", params={"limit": 50})
            assert first.status_code == 200, first.text
            body = first.json()
            assert [item["seq"] for item in body["items"]] == list(range(153, 203))
            assert body["has_more"] is True
            assert body["next_before_seq"] == 153

            second = await client.get(
                f"/api/v1/conversations/{CONVERSATION_ID}/messages",
                params={"limit": 50, "before_seq": body["next_before_seq"]},
            )
            assert second.status_code == 200, second.text
            assert [item["seq"] for item in second.json()["items"]] == list(range(103, 153))

            rejected_zero = await client.get(
                f"/api/v1/conversations/{CONVERSATION_ID}/messages", params={"before_seq": 0}
            )
            rejected_limit = await client.get(
                f"/api/v1/conversations/{CONVERSATION_ID}/messages", params={"limit": 301}
            )
            assert rejected_zero.status_code == 422, rejected_zero.text
            assert rejected_limit.status_code == 422, rejected_limit.text

    import asyncio

    asyncio.run(exercise())
    app.state.db.dispose()
