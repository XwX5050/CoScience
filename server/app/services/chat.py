"""Global conversation, turns, retrieval-grounded answers and understanding diagnosis."""

from __future__ import annotations

import asyncio
import datetime as dt
import re
import time
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..config import Settings
from ..db import Database
from ..errors import CoScienceError
from ..ids import new_id
from ..llm.gateway import ModelGateway
from ..llm.smalltalk import is_smalltalk_question
from ..models import (
    Conversation,
    Document,
    Evidence,
    Message,
    MessageEvidenceLink,
    Project,
    Turn,
)
from ..observability import log
from .cancellation import cancellations
from .chat_scope import MAX_EVIDENCE_PER_TURN, merge_evidence_results
from .chat_scope import resolve_document_scope as _resolve_document_scope
from .datetimes import isoformat_utc
from .events import emit
from .evidence import AliasMap, citation_direction_warning, clean_and_validate
from .numeric import rationale, verify_numbers
from .query_rewrite import rewrite_question
from .retrieval import search_rrf
from .streaming_text import StatementTextStream
from .vector_index import vector_rank


def get_or_create_conversation(session: Session, project_id: str | None, title: str = "新任务") -> Conversation:
    """Return the conversation for *this project* without rebinding history.

    A global conversation must never be silently moved to another project: doing
    so leaks scope and makes previous answers look like they belong elsewhere.
    Side-chat conversations (``document_id IS NOT NULL``) are isolated from the
    main conversation list and lookup.
    """
    stmt = (
        select(Conversation)
        .where(Conversation.document_id.is_(None))
        .order_by(Conversation.updated_at.desc())
        .limit(1)
    )
    if project_id is None:
        stmt = stmt.where(Conversation.project_id.is_(None))
    else:
        stmt = stmt.where(Conversation.project_id == project_id)
    conversation = session.execute(stmt).scalars().first()
    if conversation is None:
        conversation = Conversation(id=new_id("cnv"), project_id=project_id, title=title, scope_json={"project_id": project_id})
        session.add(conversation)
        session.flush()
    return conversation


def get_or_create_side_conversation(session: Session, document_id: str) -> tuple[Conversation, bool]:
    """Resolve or create the single persistent reader side-chat for a document."""
    document = session.get(Document, document_id)
    if document is None or document.deleted_at is not None or document.status == "deleted":
        raise CoScienceError("NOT_FOUND", message="文献不存在或已删除。", scope={"document_id": document_id})
    existing = session.execute(
        select(Conversation).where(Conversation.document_id == document_id)
    ).scalars().first()
    if existing is not None:
        return existing, False

    label = (document.paper_no or "").strip() or (document.title or "").strip()[:30] or document.id
    conversation = Conversation(
        id=new_id("cnv"),
        project_id=document.project_id,
        document_id=document.id,
        title=f"侧聊 · {label}",
        scope_json={"project_id": document.project_id, "kind": "reader_side_chat"},
    )
    try:
        with session.begin_nested():
            session.add(conversation)
            session.flush()
        return conversation, True
    except IntegrityError:
        existing = session.execute(
            select(Conversation).where(Conversation.document_id == document_id)
        ).scalars().first()
        if existing is not None:
            return existing, False
        raise


def create_branch(session: Session, parent_id: str, message_id: str | None, title: str = "分支会话") -> Conversation:
    """Fork a conversation up to a message, inheriting project and scope.

    Messages get new IDs; the project's documents/evidence are shared, never
    copied. A message from another conversation is rejected. Side-chat
    conversations are document-unique and cannot be branched.
    """
    parent = session.get(Conversation, parent_id)
    if parent is None:
        raise CoScienceError("NOT_FOUND", message="父会话不存在。", scope={"conversation_id": parent_id})
    if parent.document_id is not None:
        raise CoScienceError(
            "CONFLICT",
            message="侧聊会话不支持分支。",
            scope={"conversation_id": parent_id},
        )
    fork_point = None
    if message_id:
        fork_point = session.get(Message, message_id)
        if fork_point is None or fork_point.conversation_id != parent_id:
            raise CoScienceError(
                "NOT_FOUND",
                message="分支点消息不属于该会话。",
                scope={"conversation_id": parent_id, "message_id": message_id},
            )

    branch = Conversation(
        id=new_id("cnv"),
        project_id=parent.project_id,
        parent_id=parent.id,
        fork_from_message_id=fork_point.id if fork_point else None,
        title=title,
        scope_json=dict(parent.scope_json or {}),
    )
    session.add(branch)
    session.flush()

    stmt = select(Message).where(Message.conversation_id == parent.id).order_by(Message.seq)
    if fork_point is not None:
        stmt = stmt.where(Message.seq <= fork_point.seq)
    for original in session.execute(stmt).scalars().all():
        cloned = Message(
            id=new_id("msg"),
            conversation_id=branch.id,
            project_id=original.project_id,
            seq=original.seq,
            role=original.role,
            status="complete" if original.status == "streaming" else original.status,
            content_json=dict(original.content_json or {}),
            used_document_ids_json=list(original.used_document_ids_json or []),
            run_id=None,
            created_at=original.created_at,
        )
        session.add(cloned)
        session.flush()
        for link in session.execute(
            select(MessageEvidenceLink).where(MessageEvidenceLink.message_id == original.id)
        ).scalars().all():
            session.add(
                MessageEvidenceLink(
                    id=new_id("mel"),
                    message_id=cloned.id,
                    evidence_id=link.evidence_id,
                    support_level=link.support_level,
                    citation_state=link.citation_state,
                )
            )
    return branch


def next_seq(session: Session, conversation_id: str) -> int:
    current = session.execute(
        select(func.max(Message.seq)).where(Message.conversation_id == conversation_id)
    ).scalar() or 0
    return current + 1


# Conversation context is bounded three ways: per message, per whole summary and
# by the number of recent complete turns.  The first user message is kept
# separately because it often defines a term the rest of the conversation
# relies on, and it would otherwise fall outside any recent window.
HISTORY_FIRST_USER_MAX_CHARS = 1200
HISTORY_MESSAGE_MAX_CHARS = 1000
HISTORY_TOTAL_MAX_CHARS = 8000
HISTORY_RECENT_TURNS = 12
HISTORY_SCAN_MESSAGES = 80

# The HTTP route also caps `limit`; keep the service bounded when called
# directly so no caller can turn a page request into "return everything".
MESSAGE_PAGE_MAX_LIMIT = 300

# Provisional answer updates are snapshots, not append-only tokens: each event
# replaces the previous text, so an SSE replay or a refresh cannot duplicate
# characters.  They are coalesced by both time and size, and the total number
# of durable event rows per turn is bounded.
STREAM_DELTA_MIN_INTERVAL = 0.12
STREAM_DELTA_MIN_CHARS = 24
STREAM_DELTA_MAX_EVENTS = 240
STREAM_DELTA_MAX_CHARS = 32_000


def _serialize_message(message: Message) -> dict[str, Any]:
    return {
        "id": message.id,
        "seq": message.seq,
        "role": message.role,
        "status": message.status,
        "content": message.content_json,
        "used_document_ids": message.used_document_ids_json,
        "run_id": message.run_id,
        "created_at": isoformat_utc(message.created_at),
    }


def _message_window(
    session: Session, conversation_id: str, limit: int, before_seq: int | None = None
) -> list[Message]:
    if limit <= 0:
        return []
    limit = min(limit, MESSAGE_PAGE_MAX_LIMIT)
    stmt = select(Message).where(Message.conversation_id == conversation_id)
    if before_seq is not None:
        stmt = stmt.where(Message.seq < before_seq)
    rows = list(session.execute(stmt.order_by(Message.seq.desc()).limit(limit)).scalars().all())
    rows.reverse()
    return rows


def list_messages(
    session: Session, conversation_id: str, limit: int = 100, before_seq: int | None = None
) -> list[dict[str, Any]]:
    """Return one ascending window of messages, newest first by default.

    ``before_seq`` (exclusive) pages backwards without changing the legacy
    ``list_messages(limit=...)`` contract.  Callers that need to know whether
    older rows exist use :func:`list_message_page`.
    """
    return [_serialize_message(message) for message in _message_window(session, conversation_id, limit, before_seq)]


def list_message_page(
    session: Session,
    conversation_id: str,
    limit: int = 100,
    before_seq: int | None = None,
) -> dict[str, Any]:
    """Return a bounded page plus an explicit older-messages cursor.

    Each page stays ascending.  ``before_seq`` is exclusive, so consecutive
    pages never overlap; ``has_more``/``next_before_seq`` are the only way to
    learn whether seq 1 is reachable.  There is no "return everything" mode.
    """
    if limit <= 0:
        return {"items": [], "has_more": False, "next_before_seq": None}
    rows = _message_window(session, conversation_id, limit, before_seq)
    if not rows:
        return {"items": [], "has_more": False, "next_before_seq": None}
    oldest_seq = rows[0].seq
    has_more = (
        session.execute(
            select(Message.id)
            .where(Message.conversation_id == conversation_id, Message.seq < oldest_seq)
            .limit(1)
        ).first()
        is not None
    )
    return {
        "items": [_serialize_message(message) for message in rows],
        "has_more": has_more,
        "next_before_seq": oldest_seq if has_more else None,
    }


def _history_text(message: Message) -> str:
    content = message.content_json
    if not isinstance(content, dict):
        content = {}
    text = content.get("text")
    if not isinstance(text, str) or not text.strip():
        text = "\n".join(
            str(block.get("text", ""))
            for block in content.get("blocks") or []
            if isinstance(block, dict) and block.get("type") == "text" and block.get("text")
        )
    return str(text or "").strip()


def _clip_history_text(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return f"{text[:limit].rstrip()}…"


def _complete_turns(messages: list[Message]) -> list[tuple[Message, Message]]:
    """Pair a user message with a finished assistant reply.

    A streaming, failed or cancelled placeholder is not a turn: gluing it into
    the context would teach the model an unfinished exchange that never
    happened.
    """
    turns: list[tuple[Message, Message]] = []
    pending_user: Message | None = None
    for message in messages:
        if message.role == "user":
            pending_user = message
            continue
        if message.role != "assistant":
            continue
        if pending_user is not None and message.status == "complete":
            turns.append((pending_user, message))
        pending_user = None
    return turns


def build_conversation_context(
    session: Session,
    conversation_id: str,
    *,
    current_message_id: str | None = None,
    current_run_id: str | None = None,
) -> str:
    """Build a bounded context: first user convention + recent complete turns.

    The current turn is excluded by cutting at the running assistant message's
    seq, so neither the just-typed question nor the streaming placeholder is
    allowed to crowd out older history.  No model-generated rolling summary is
    used; the first convention (and its complete answer when available) has a
    reserved budget, then recent complete turns fill what remains.  The oldest
    convention is always kept and never duplicated.
    """
    current = session.get(Message, current_message_id) if current_message_id else None
    if current is None and current_run_id:
        current = session.execute(
            select(Message).where(
                Message.conversation_id == conversation_id,
                Message.run_id == current_run_id,
                Message.role == "assistant",
            )
        ).scalars().first()
    cutoff = current.seq if current is not None else None
    if current is not None and current.role == "assistant":
        # The just-typed user message immediately precedes its placeholder and
        # belongs to the current turn, not to history.
        current_user = session.execute(
            select(Message)
            .where(
                Message.conversation_id == conversation_id,
                Message.role == "user",
                Message.seq < current.seq,
            )
            .order_by(Message.seq.desc())
            .limit(1)
        ).scalars().first()
        if current_user is not None:
            cutoff = current_user.seq

    recent_stmt = select(Message).where(Message.conversation_id == conversation_id)
    first_stmt = select(Message).where(Message.conversation_id == conversation_id, Message.role == "user")
    if cutoff is not None:
        recent_stmt = recent_stmt.where(Message.seq < cutoff)
        first_stmt = first_stmt.where(Message.seq < cutoff)
    recent = list(
        session.execute(
            recent_stmt.order_by(Message.seq.desc()).limit(HISTORY_SCAN_MESSAGES)
        ).scalars().all()
    )
    recent.reverse()
    first_user = session.execute(first_stmt.order_by(Message.seq.asc()).limit(1)).scalars().first()

    recent_turns = _complete_turns(recent)[-HISTORY_RECENT_TURNS:]
    first_turn_assistant = None
    if first_user is not None:
        first_turn_assistant = next(
            (assistant for user, assistant in recent_turns if user.id == first_user.id),
            None,
        )

    first_block = ""
    skip_first_turn = False
    if first_user is not None:
        first_text = _clip_history_text(_history_text(first_user), HISTORY_FIRST_USER_MAX_CHARS)
        if first_text:
            first_lines = ["首轮约定（最早的用户消息）：", f"用户：{first_text}"]
            if first_turn_assistant is not None:
                # The first turn is inside the candidate window: carry its
                # answer here and exclude the turn from the recent fill below,
                # so the user convention occupies a reserved budget and is
                # never duplicated.
                skip_first_turn = True
                assistant_text = _clip_history_text(
                    _history_text(first_turn_assistant), HISTORY_MESSAGE_MAX_CHARS
                )
                if assistant_text:
                    first_lines.append(f"助手：{assistant_text}")
            first_block = "\n".join(first_lines)

    remaining = HISTORY_TOTAL_MAX_CHARS - len(first_block)
    if first_block:
        remaining -= 2  # section separator
    recent_header = "最近完整轮次：\n"
    remaining -= len(recent_header)
    recent_blocks: list[str] = []
    for user, assistant in reversed(recent_turns):
        if skip_first_turn and first_user is not None and user.id == first_user.id:
            continue
        user_text = _clip_history_text(_history_text(user), HISTORY_MESSAGE_MAX_CHARS)
        assistant_text = _clip_history_text(_history_text(assistant), HISTORY_MESSAGE_MAX_CHARS)
        if not user_text or not assistant_text:
            continue
        block = f"用户：{user_text}\n助手：{assistant_text}"
        cost = len(block) + (2 if recent_blocks else 0)
        if cost > remaining:
            break
        recent_blocks.append(block)
        remaining -= cost

    if not first_block and not recent_blocks:
        return ""
    parts: list[str] = []
    if first_block:
        parts.append(first_block)
    if recent_blocks:
        parts.append(recent_header + "\n\n".join(reversed(recent_blocks)))
    summary = "\n\n".join(parts)
    return summary[:HISTORY_TOTAL_MAX_CHARS]


def _validate_scope_ids(scope: dict[str, Any]) -> None:
    """Scope ids cross the HTTP boundary as JSON string arrays.

    A string or an array containing numbers would silently turn into character
    ids or invalid lookups in the retrieval layer, so reject it as 422 here.
    """
    for field in ("document_ids", "evidence_ids"):
        value = scope.get(field)
        if value is None:
            continue
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise CoScienceError("VALIDATION_FAILED", message=f"scope.{field} 必须是字符串数组。")


def create_turn(
    db: Database,
    *,
    conversation_id: str,
    question: str,
    kind: str = "question",
    project_id: str | None = None,
    scope: dict[str, Any] | None = None,
    question_id: str | None = None,
) -> dict[str, Any]:
    if not isinstance(question, str):
        raise CoScienceError("VALIDATION_FAILED", message="问题必须是字符串。")
    if scope is not None and not isinstance(scope, dict):
        raise CoScienceError("VALIDATION_FAILED", message="scope 必须是对象。")
    if scope is not None:
        _validate_scope_ids(scope)
    question = question.strip()
    if not question:
        raise CoScienceError("VALIDATION_FAILED", message="问题不能为空。")
    with db.session() as session:
        conversation = session.get(Conversation, conversation_id)
        if conversation is None:
            raise CoScienceError("NOT_FOUND", message="会话不存在。", scope={"conversation_id": conversation_id})
        if conversation.project_id and project_id and project_id != conversation.project_id:
            raise CoScienceError(
                "CONFLICT",
                message="该会话属于其他文献项目，请新建会话后再提问。",
                scope={"conversation_id": conversation_id, "conversation_project_id": conversation.project_id},
            )
        project = project_id or conversation.project_id
        if project and session.get(Project, project) is None:
            raise CoScienceError("NOT_FOUND", message="项目不存在。", scope={"project_id": project})
        linked_question_id = None
        if question_id:
            from .userdata import get_question, link_question_target

            linked_question = get_question(session, question_id)
            if linked_question.project_id != (project or conversation.project_id):
                raise CoScienceError(
                    "VALIDATION_FAILED",
                    message="疑问不属于当前项目，无法关联该会话。",
                    scope={"question_id": question_id, "project_id": project},
                )
            linked_question_id = linked_question.id
            link_question_target(session, linked_question_id, "conversation", conversation_id)

        seq = next_seq(session, conversation_id)
        conversational = kind == "question" and is_smalltalk_question(question, scope)
        user_message = Message(
            id=new_id("msg"),
            conversation_id=conversation_id,
            project_id=project,
            seq=seq,
            role="user",
            status="complete",
            content_json={"blocks": [{"type": "text", "text": question}], "text": question},
        )
        session.add(user_message)

        assistant = Message(
            id=new_id("msg"),
            conversation_id=conversation_id,
            project_id=project,
            seq=seq + 1,
            role="assistant",
            status="streaming",
            content_json={
                "blocks": [
                    {
                        "type": "run_status",
                        "state": "running",
                        "label": "正在生成回答" if conversational else "正在检索本地证据",
                    }
                ],
                "text": "",
                "provisional": True,
                "stream_revision": 0,
                "citation_state": "unverified",
            },
        )
        session.add(assistant)

        run_id = new_id("run")
        turn = Turn(
            id=new_id("trn"),
            conversation_id=conversation_id,
            project_id=project,
            run_id=run_id,
            kind=kind,
            router=(
                "conversational"
                if conversational
                else "retrieve_answer_validate" if kind == "question" else "understanding_diagnosis"
            ),
            status="running",
            input_json={"question": question, "scope": scope or {}, "question_id": linked_question_id},
        )
        session.add(turn)
        assistant.run_id = run_id
        conversation.title = conversation.title if conversation.title and conversation.title != "新任务" else question[:40]
        conversation.updated_at = dt.datetime.now(dt.UTC)
        cancellations.create(turn.id)
        session.flush()
        emit(session, project, "turn.started", {"turn_id": turn.id, "message_id": assistant.id, "run_id": run_id})
        return {
            "turn_id": turn.id,
            "run_id": run_id,
            "message_id": assistant.id,
            "user_message_id": user_message.id,
            "conversation_id": conversation_id,
            "project_id": project,
        }


class _ProvisionalAnswer:
    """Persist and broadcast the answer text that has already been generated.

    The model's structured payload is never shown: research stages feed raw JSON
    fragments through :class:`StatementTextStream`, which forwards only the
    human-readable ``statements[].text`` values.  Each ``message.delta`` payload
    carries the full accumulated snapshot (not one token), so a replayed or
    out-of-order event is idempotent on the client.
    """

    def __init__(
        self,
        db: Database,
        *,
        turn_id: str,
        message_id: str,
        project_id: str | None,
        conversation_id: str,
        seq: int,
        run_id: str,
        cancel_event: asyncio.Event,
        json_mode: bool,
        label: str,
    ) -> None:
        self.db = db
        self.turn_id = turn_id
        self.message_id = message_id
        self.project_id = project_id
        self.conversation_id = conversation_id
        self.seq = seq
        self.run_id = run_id
        self.cancel_event = cancel_event
        self.label = label
        self.text = ""
        self.revision = 0
        self._last_emitted_at = 0.0
        self._last_emitted_len = 0
        self._last_emitted_text = ""
        self._emitted_events = 0
        self._reset_pending = False
        self._closed = False
        self._extractor = StatementTextStream(self._append) if json_mode else None

    def feed(self, fragment: str) -> bool:
        """Accept one raw provider fragment and report visible answer text.

        The return value is authoritative for the gateway's retry guard:
        whitespace-only text (and, for research, JSON syntax with no extracted
        statement text) must not count as an answer the user has seen.
        """
        if self._closed or self.cancel_event.is_set():
            return self.has_visible_text
        if fragment:
            if self._extractor is not None:
                self._extractor.feed(fragment)
            else:
                self._append(fragment)
        return self.has_visible_text

    @property
    def has_visible_text(self) -> bool:
        return bool(self.text.strip())

    def reset(self) -> None:
        """Clear provisional text before a retry or a JSON repair."""
        if self._closed or self.cancel_event.is_set():
            return
        persisted = self._emitted_events > 0
        self.text = ""
        self._last_emitted_len = 0
        self._last_emitted_text = ""
        if self._extractor is not None:
            self._extractor.reset()
        self._reset_pending = False
        if persisted:
            if self._emitted_events < STREAM_DELTA_MAX_EVENTS - 1:
                # There is room for both this clear snapshot and the reserved
                # post-reset answer snapshot. Keep the last slot free so the
                # retried answer can replace the blank text on screen.
                self._persist()
            # When the normal budget is already exhausted, merge the reset
            # with the next visible answer snapshot instead of writing event
            # 241: the next snapshot replaces the whitespace atomically.
            self._reset_pending = True
        # Show the first fragment of the repaired/retried answer immediately
        # instead of waiting for a coalescing window that belonged to old text.
        self._last_emitted_at = 0.0

    def close(self) -> None:
        self._closed = True

    def _append(self, fragment: str) -> None:
        if self._closed or self.cancel_event.is_set() or not fragment:
            return
        self.text += fragment
        self._maybe_emit()

    def _maybe_emit(self) -> None:
        if self._closed or self.cancel_event.is_set():
            return
        if not self.text or self.text == self._last_emitted_text:
            return
        if self._reset_pending and not self.has_visible_text:
            # The reserved reset slot must be spent on real answer text, not on
            # more blank fragments from the retried attempt.
            return
        budget = STREAM_DELTA_MAX_EVENTS if self._reset_pending else STREAM_DELTA_MAX_EVENTS - 1
        if self._emitted_events >= budget:
            return
        if len(self.text) > STREAM_DELTA_MAX_CHARS:
            # A supplier that streams an enormous answer must not turn every
            # snapshot into an unbounded event row; the completion still has
            # the full bounded model output.
            return
        now = time.monotonic()
        grew = len(self.text) - self._last_emitted_len
        if grew < STREAM_DELTA_MIN_CHARS and now - self._last_emitted_at < STREAM_DELTA_MIN_INTERVAL:
            return
        if self._persist(now=now) and self._reset_pending:
            self._reset_pending = False

    def _persist(self, *, now: float | None = None) -> bool:
        now = now if now is not None else time.monotonic()
        if self._emitted_events >= STREAM_DELTA_MAX_EVENTS:
            # A hard guard shared by every persistence entry point (normal
            # coalescing, reset and future callers): one turn never writes more
            # than the configured number of durable delta rows.
            return False
        with self.db.session() as session:
            turn = session.get(Turn, self.turn_id)
            if turn is None or turn.status != "running":
                return False
            assistant = session.get(Message, self.message_id)
            if assistant is None or assistant.status != "streaming":
                return False
            self.revision += 1
            content = dict(assistant.content_json or {})
            blocks: list[dict[str, Any]] = []
            if self.text:
                blocks.append({"type": "text", "text": self.text})
            blocks.append({"type": "run_status", "state": "running", "label": self.label})
            content.update(
                {
                    "kind": "answer",
                    "text": self.text,
                    "blocks": blocks,
                    "answer_status": "streaming",
                    "provisional": True,
                    "stream_revision": self.revision,
                    "stream_label": self.label,
                    "citation_state": "unverified",
                    "cited_evidence_ids": [],
                    "unverified_evidence_ids": [],
                    "used_document_ids": [],
                }
            )
            assistant.content_json = content
            emit(
                session,
                self.project_id,
                "message.delta",
                {
                    "message_id": self.message_id,
                    "conversation_id": self.conversation_id,
                    "seq": self.seq,
                    "run_id": self.run_id,
                    "text": self.text,
                    "stream_revision": self.revision,
                    "stream_label": self.label,
                    "provisional": True,
                },
            )
        self._last_emitted_at = now
        self._last_emitted_len = len(self.text)
        self._last_emitted_text = self.text
        self._emitted_events += 1
        return True


async def _run_turn(db: Database, gateway: ModelGateway, settings: Settings, turn_id: str) -> dict[str, Any]:
    with db.session() as session:
        turn = session.get(Turn, turn_id)
        if turn is None:
            raise CoScienceError("NOT_FOUND", scope={"turn_id": turn_id})
        question = turn.input_json.get("question", "")
        project_id = turn.project_id
        conversation_id = turn.conversation_id
        kind = turn.kind
        scope = turn.input_json.get("scope") or {}
        cancel_event = cancellations.get(turn_id) or cancellations.create(turn_id)
        documents = _resolve_document_scope(session, project_id, question, scope)
        project_has_documents = bool(
            project_id
            and session.execute(
                select(Document.id)
                .where(Document.project_id == project_id, Document.deleted_at.is_(None))
                .limit(1)
            ).first()
        )
        research_direction = ""
        if project_id:
            project_row = session.get(Project, project_id)
            research_direction = project_row.research_direction if project_row else ""
        document_meta = [{"paper_no": d.paper_no, "title": d.title} for d in documents]
        document_ids = [d.id for d in documents]
        paper_map = {d.id: d.paper_no for d in documents}
        assistant = session.execute(
            select(Message).where(Message.conversation_id == conversation_id, Message.run_id == turn.run_id, Message.role == "assistant")
        ).scalars().first()
        if assistant is None:
            raise CoScienceError("NOT_FOUND", message="消息不存在。")
        assistant_id = assistant.id
        assistant_seq = assistant.seq
        history_context = build_conversation_context(
            session, conversation_id, current_message_id=assistant_id
        )

    fault = (scope or {}).get("fault")
    if kind == "question" and is_smalltalk_question(question, scope):
        return await _run_smalltalk_turn(
            db,
            gateway,
            turn_id=turn_id,
            assistant_id=assistant_id,
            project_id=project_id,
            conversation_id=conversation_id,
            seq=assistant_seq,
            run_id=turn.run_id,
            question=question,
            history_context=history_context,
            project_has_documents=project_has_documents,
            research_direction=research_direction,
            fault=fault,
            cancel_event=cancel_event,
        )

    retrieval_query = (scope or {}).get("query") or question
    retrieved = {"results": [], "strategy": "none"}
    rewrite_info = {"keywords": [], "source": "none", "degraded_reason": None}
    if project_id and documents and not cancel_event.is_set():
        try:
            rewrite = await rewrite_question(
                gateway,
                question=retrieval_query,
                project_id=project_id,
                research_direction=research_direction,
                documents=document_meta,
                history=history_context,
                run_id=turn.run_id,
                cancel_event=cancel_event,
            )
        except CoScienceError as exc:
            if exc.code == "CANCELLED":
                return _cancelled_result(db, turn_id, assistant_id, project_id)
            raise
        rewrite_info = {
            "keywords": rewrite.keywords,
            "source": rewrite.source,
            "degraded_reason": rewrite.degraded_reason,
        }
        # vector_rank can embed hundreds of evidence rows on first use; run it
        # on a worker thread with its own short-lived Database session so the
        # event loop stays responsive and no Session crosses threads.
        vector = await asyncio.to_thread(
            vector_rank,
            db,
            settings,
            project_id=project_id,
            question=retrieval_query,
            document_ids=document_ids,
        )
        with db.session() as session:
            retrieved = search_rrf(
                session,
                project_id=project_id,
                question=retrieval_query,
                keywords=rewrite.keywords,
                document_ids=document_ids,
                limit=MAX_EVIDENCE_PER_TURN,
                per_document=3,
                run_id=turn.run_id,
                rewrite_source=rewrite.source,
                degraded_reason=rewrite.degraded_reason,
                vector_ids=vector.get("ids") or None,
                vector_ready=bool(vector.get("ready")),
                vector_reason=vector.get("reason"),
            )

    if cancel_event.is_set():
        return _cancelled_result(db, turn_id, assistant_id, project_id)

    if not project_id or not documents:
        if project_id and project_has_documents:
            text = (
                "指定的文献范围为空：所选文献或 P 编号在当前项目中没有可用匹配。"
                "请调整范围后再提问；本次不会回退检索整个项目。"
            )
        else:
            text = "当前还没有可检索的文献。请先在首页添加 PDF 或打开一个文献项目，我会基于本地证据回答。"
        return _finish_without_model(
            db,
            turn_id,
            assistant_id,
            text=text,
            answer_status="out_of_scope",
            project_id=project_id,
        )

    with db.session() as session:
        results = merge_evidence_results(
            session,
            project_id=project_id,
            documents=documents,
            selected_ids=(scope or {}).get("evidence_ids") or [],
            retrieved=list(retrieved["results"]),
        )
    if not results:
        return _finish_without_model(
            db,
            turn_id,
            assistant_id,
            text="当前文献包未检索到与该问题相关的证据。可以换一种说法，或指定 P1–P6 中的某一篇。",
            answer_status="not_reported",
            project_id=project_id,
            retrieved_document_ids=[],
            all_document_ids=document_ids,
        )

    alias_map = AliasMap()
    evidence_payload = []
    for item in results:
        alias_map.add(item["evidence_id"])
        evidence_payload.append(
            {
                "alias": alias_map.alias_for(item["evidence_id"]),
                "document_id": item["document_id"],
                "paper_no": paper_map.get(item["document_id"], ""),
                "page_index": item["page_index"],
                "text": item["quote"],
            }
        )

    stage = "understanding" if kind == "understanding" else "chat"
    payload = {
        "question": question,
        "conversation_summary": history_context,
        "evidence": evidence_payload,
    }
    if kind == "understanding":
        payload["student_answer"] = question

    provisional: _ProvisionalAnswer | None = None
    if stage == "chat":
        provisional = _ProvisionalAnswer(
            db,
            turn_id=turn_id,
            message_id=assistant_id,
            project_id=project_id,
            conversation_id=conversation_id,
            seq=assistant_seq,
            run_id=turn.run_id,
            cancel_event=cancel_event,
            json_mode=True,
            label="正在生成回答 · 引用核验中",
        )
    try:
        if kind == "understanding":
            raw = await gateway.run_agent(
                "understanding",
                payload,
                alias_map=alias_map.as_dict(),
                project_id=project_id,
                stream=False,
                run_id=turn.run_id,
                fault=fault,
                cancel_event=cancel_event,
            )
        else:
            # The gateway binds exactly one provisional channel from the
            # runtime's effective mode: tool arguments for the tool path, plain
            # JSON text when the provider has no tool support. Both callbacks
            # are offered; the gateway never feeds both.
            raw = await gateway.run_agent(
                "chat",
                payload,
                alias_map=alias_map.as_dict(),
                project_id=project_id,
                stream=True,
                run_id=turn.run_id,
                fault=fault,
                cancel_event=cancel_event,
                on_tool_delta=provisional.feed if provisional is not None else None,
                on_text_delta=provisional.feed if provisional is not None else None,
                on_reset=provisional.reset if provisional is not None else None,
            )
    except CoScienceError as exc:
        prefix = provisional.text if provisional is not None else ""
        if provisional is not None:
            provisional.close()
        if exc.code == "CANCELLED":
            return _cancelled_result(db, turn_id, assistant_id, project_id, prefix=prefix)
        if not _fail_turn(db, turn_id, assistant_id, project_id, exc, prefix=prefix):
            return _cancelled_result(db, turn_id, assistant_id, project_id, prefix=prefix)
        return {"turn_id": turn_id, "status": "failed", "error": exc.to_problem()}

    if provisional is not None:
        provisional.close()
    meta = raw.pop("_meta", {})
    with db.session() as session:
        evidence_rows = {
            e.id: e
            for e in session.execute(select(Evidence).where(Evidence.id.in_(list(alias_map.mapping.values())))).scalars().all()
        }
        cleaned, report = clean_and_validate(
            raw,
            alias_map=alias_map,
            evidence_by_id=evidence_rows,
            project_id=project_id,
            allowed_document_ids=set(document_ids),
        )
        # A cancelled turn must not overwrite the cancelled state.
        turn = session.get(Turn, turn_id)
        assistant = session.get(Message, assistant_id)
        if turn is None or turn.status == "cancelled" or cancel_event.is_set():
            prefix = provisional.text if provisional is not None else ""
            _store_cancelled(session, turn, assistant, prefix=prefix)
            return {"turn_id": turn_id, "status": "cancelled"}

        if kind == "understanding":
            content = _build_understanding_content(cleaned, evidence_rows, paper_map, report)
        else:
            content = _build_answer_content(cleaned, evidence_rows, paper_map, report, retrieved, document_ids)

        content["scope"] = {
            "used_document_ids": content.get("used_document_ids", []),
            "retrieved_not_used_document_ids": sorted(
                {r["document_id"] for r in retrieved["results"]} - set(content.get("used_document_ids", []))
            ),
            "not_retrieved_document_ids": sorted(set(document_ids) - {r["document_id"] for r in retrieved["results"]}),
        }
        content["provider_mode"] = meta.get("provider_mode")
        content["model_call_id"] = meta.get("model_call_id")
        content["query_expansion"] = {
            **rewrite_info,
            "strategy": retrieved.get("strategy"),
            "routes": retrieved.get("routes", []),
            "vector_ready": retrieved.get("vector_ready", False),
            "vector_reason": retrieved.get("vector_reason"),
        }

        # The validated blocks and citation chips replace the provisional
        # plain-text snapshot only now, after alias and evidence checks pass.
        assistant.content_json = content
        assistant.status = "complete"
        assistant.used_document_ids_json = content.get("used_document_ids", [])
        turn.status = "complete"
        turn.output_json = content
        turn.finished_at = dt.datetime.now(dt.UTC)
        for evidence_id in content.get("cited_evidence_ids", []):
            session.add(
                MessageEvidenceLink(
                    id=new_id("mel"),
                    message_id=assistant_id,
                    evidence_id=evidence_id,
                    support_level="unverified",
                    citation_state="verified" if evidence_id not in content.get("unverified_evidence_ids", []) else "unverified",
                )
            )
        # The conversation link already exists from create_turn; add the answer
        # message and every cited evidence once the turn succeeds.
        linked_question_id = (turn.input_json or {}).get("question_id")
        if linked_question_id:
            from .userdata import link_question_target

            link_question_target(session, linked_question_id, "message", assistant_id)
            for evidence_id in content.get("cited_evidence_ids", []):
                link_question_target(session, linked_question_id, "evidence", evidence_id)
        emit(
            session,
            project_id,
            "message.completed",
            {
                "message_id": assistant_id,
                "conversation_id": conversation_id,
                "seq": assistant_seq,
                "turn_id": turn_id,
                "run_id": turn.run_id,
                "content": content,
            },
        )
        log(
            "turn.completed",
            turn_id=turn_id,
            run_id=turn.run_id,
            project_id=project_id,
            provider_mode=meta.get("provider_mode"),
            evidence_count=len(content.get("cited_evidence_ids", [])),
            violations=len(report.violations),
        )
        return {"turn_id": turn_id, "status": "complete", "message_id": assistant_id, "content": content}


async def run_turn(db: Database, gateway: ModelGateway, settings: Settings, turn_id: str) -> dict[str, Any]:
    """Run a turn, always release its slot, and never leave it streaming."""
    try:
        return await _run_turn(db, gateway, settings, turn_id)
    except Exception as exc:  # noqa: BLE001 - must not leave a dangling spinner
        log("turn.unexpected_error", level="error", turn_id=turn_id, error=repr(exc)[:300])
        _fail_turn_unexpected(db, turn_id)
        return {"turn_id": turn_id, "status": "failed"}
    finally:
        cancellations.remove(turn_id)


def _fail_turn_unexpected(db: Database, turn_id: str) -> None:
    with db.session() as session:
        turn = session.get(Turn, turn_id)
        if turn is None:
            return
        assistant = session.execute(
            select(Message).where(Message.conversation_id == turn.conversation_id, Message.run_id == turn.run_id, Message.role == "assistant")
        ).scalars().first()
        if turn.status not in ("cancelled", "complete", "failed"):
            turn.status = "failed"
            turn.error_code = "INTERNAL_ERROR"
            turn.finished_at = dt.datetime.now(dt.UTC)
        if assistant is not None and assistant.status == "streaming":
            existing = dict(assistant.content_json or {})
            prefix = str(existing.get("text") or "") if existing.get("provisional") else ""
            message = "本轮回答因内部错误中断，请重试。"
            text = f"{prefix}\n\n{message}" if prefix.strip() else message
            blocks: list[dict[str, Any]] = []
            if prefix.strip():
                blocks.append({"type": "text", "text": prefix, "citation_state": "unverified"})
            blocks.append(
                {"type": "error", "text": message, "code": "INTERNAL_ERROR", "retryable": True}
            )
            assistant.status = "failed"
            assistant.content_json = {
                "kind": "answer",
                "text": text,
                "blocks": blocks,
                "answer_status": "failed",
                "provisional": False,
                "citation_state": "unverified",
                "used_document_ids": [],
                "cited_evidence_ids": [],
                "unverified_evidence_ids": [],
            }
            emit(
                session,
                turn.project_id,
                "message.failed",
                {
                    "turn_id": turn_id,
                    "message_id": assistant.id,
                    "conversation_id": turn.conversation_id,
                    "seq": assistant.seq,
                    "run_id": turn.run_id,
                    "content": assistant.content_json,
                    "error": {"code": "INTERNAL_ERROR"},
                },
            )


def _citation_block(text, evidence_ids, evidence_rows, verification_note=None):
    quotes = [evidence_rows[item].quote_raw for item in evidence_ids]
    # A numbered list and its leading paper label describe the layout of an
    # answer; check the claim itself for numbers and direction.
    claim = re.sub(r"^ {0,3}\d{1,9}[.)][ \t]+", "", text, flags=re.M)
    claim = re.sub(r"^(?:\*\*P\d+\*\*|P\d+)[ \t]*[:：][ \t]*", "", claim, flags=re.I | re.M)
    numbers = verify_numbers(claim, quotes)
    direction_warning = citation_direction_warning(claim, quotes)
    checks: list[dict[str, str]] = []
    if direction_warning:
        checks.append({"kind": "direction", "detail": direction_warning})
    if not numbers.ok:
        checks.append({"kind": "numeric", "detail": rationale(numbers)})
    model_note = (verification_note or "").strip() or None
    note = "；".join(
        dict.fromkeys(value for value in [model_note, *(check["detail"] for check in checks)] if value)
    ) or None
    return {
        "type": "citation",
        "text": text,
        "evidence_ids": evidence_ids,
        "citation_state": "unverified" if note else "verified",
        "verification": {"model_note": model_note, "checks": checks, "needs_review": bool(note)},
        "verification_note": note,
    }


def _verification_summary(blocks: list[dict[str, Any]]) -> dict[str, Any]:
    citations = [block for block in blocks if block.get("type") == "citation"]
    uncited = [block for block in blocks if block.get("uncited")]
    notes: list[str] = []
    checks: list[dict[str, str]] = []
    for block in citations:
        verification = block.get("verification") or {}
        if verification.get("model_note"):
            notes.append(verification["model_note"])
        for check in verification.get("checks") or []:
            checks.append(check)
    needs_review = sum(1 for block in citations if block.get("citation_state") == "unverified") + len(uncited)
    return {
        "needs_review_count": needs_review,
        "model_notes": list(dict.fromkeys(notes)),
        "deterministic_checks": list({(check["kind"], check["detail"]): check for check in checks}.values()),
    }


def _build_answer_content(cleaned, evidence_rows, paper_map, report, retrieved, document_ids) -> dict[str, Any]:
    statements = cleaned.get("statements") or []
    blocks: list[dict[str, Any]] = []
    cited: list[str] = []
    unverified: list[str] = []
    used_docs: set[str] = set()
    verification_notes: list[str] = []
    for statement in statements:
        if not isinstance(statement, dict):
            continue
        text = str(statement.get("text", "")).strip()
        if not text:
            continue
        evidence_ids = [e for e in statement.get("evidence_ids", []) if e in evidence_rows]
        if not evidence_ids:
            blocks.append({"type": "text", "text": text, "uncited": True})
            continue
        block = _citation_block(text, evidence_ids, evidence_rows, statement.get("verification_note"))
        note = block["verification_note"]
        if note:
            verification_notes.append(note)
            for evidence_id in evidence_ids:
                if evidence_id not in unverified:
                    unverified.append(evidence_id)
        for evidence_id in evidence_ids:
            if evidence_id not in cited:
                cited.append(evidence_id)
            used_docs.add(evidence_rows[evidence_id].document_id)
        blocks.append(block)
    answer_status = cleaned.get("answer_status", "answered")
    if answer_status in ("not_reported", "insufficient_evidence") and retrieved.get("results"):
        answer_status = "insufficient_verification"
        cleaned.setdefault("uncertainties", []).append(
            f"检索命中 {len(retrieved['results'])} 条相关证据，因此不能声称未报告。"
        )
    if not any(b.get("type") == "citation" for b in blocks):
        answer_status = "insufficient_evidence" if statements else answer_status
    if not blocks:
        blocks.append(
            {
                "type": "text",
                "text": "当前文献包未检索到足够证据回答该问题；以下论文未被检索命中，不代表整个领域没有相关研究。",
            }
        )
    return {
        "kind": "answer",
        "text": "\n".join(b["text"] for b in blocks),
        "blocks": blocks,
        "answer_status": answer_status,
        "uncertainties": cleaned.get("uncertainties", []),
        "used_document_ids": sorted(used_docs),
        "used_paper_nos": sorted({paper_map.get(d, "") for d in used_docs if paper_map.get(d)}),
        "cited_evidence_ids": cited,
        "unverified_evidence_ids": unverified,
        "violations": report.violations[:6],
        "verification_notes": list(dict.fromkeys(verification_notes)),
        "verification_summary": _verification_summary(blocks),
        "retrieval_strategy": retrieved.get("strategy"),
        "scope_document_ids": sorted(document_ids),
    }


def _unique_evidence_ids(values: Any, evidence_rows: dict[str, Evidence]) -> list[str]:
    result: list[str] = []
    for evidence_id in values or []:
        if evidence_id in evidence_rows and evidence_id not in result:
            result.append(evidence_id)
    return result


def _build_understanding_content(cleaned, evidence_rows, paper_map, report) -> dict[str, Any]:
    blocks: list[dict[str, Any]] = []
    omissions = []
    omission_cited: list[str] = []
    for omission in cleaned.get("omissions") or []:
        evidence_ids = _unique_evidence_ids(omission.get("evidence_ids"), evidence_rows)
        if not evidence_ids:
            continue
        omissions.append({"text": omission.get("text", ""), "evidence_ids": evidence_ids})
        omission_cited.extend(evidence_ids)
        blocks.append({"type": "citation", "text": f"遗漏：{omission.get('text', '')}", "evidence_ids": evidence_ids, "citation_state": "verified"})
    strength_cited: list[str] = []
    for strength in cleaned.get("strengths") or []:
        evidence_ids = _unique_evidence_ids(strength.get("evidence_ids"), evidence_rows)
        strength_cited.extend(evidence_ids)
        blocks.insert(0, {"type": "text", "text": f"正确部分：{strength.get('text', '')}", "evidence_ids": evidence_ids})
    if not omissions:
        blocks.append({"type": "text", "text": "没有发现可核验的真实遗漏；我不会为了演示而硬找问题。"})
    cited: list[str] = []
    for evidence_id in [*strength_cited, *omission_cited]:
        if evidence_id not in cited:
            cited.append(evidence_id)
    return {
        "kind": "understanding",
        "text": "\n".join(b["text"] for b in blocks),
        "blocks": blocks,
        "omissions": omissions,
        "misconceptions": cleaned.get("misconceptions", []),
        "follow_up": cleaned.get("follow_up", []),
        "used_document_ids": sorted({evidence_rows[e].document_id for e in cited}),
        "used_paper_nos": sorted({paper_map.get(evidence_rows[e].document_id, "") for e in cited}),
        "cited_evidence_ids": cited,
        "unverified_evidence_ids": [],
        "violations": report.violations[:6],
    }


def _finish_without_model(
    db: Database,
    turn_id: str,
    assistant_id: str,
    *,
    text: str,
    answer_status: str,
    project_id: str | None,
    retrieved_document_ids: list[str] | None = None,
    all_document_ids: list[str] | None = None,
) -> dict[str, Any]:
    with db.session() as session:
        turn = session.get(Turn, turn_id)
        assistant = session.get(Message, assistant_id)
        if turn is None or assistant is None or turn.status == "cancelled":
            return {"turn_id": turn_id, "status": "cancelled"}
        content = {
            "kind": "answer",
            "text": text,
            "blocks": [{"type": "text", "text": text}],
            "answer_status": answer_status,
            "used_document_ids": [],
            "used_paper_nos": [],
            "cited_evidence_ids": [],
            "unverified_evidence_ids": [],
            "scope": {
                "used_document_ids": [],
                "retrieved_not_used_document_ids": [],
                "not_retrieved_document_ids": sorted(all_document_ids or []),
            },
        }
        assistant.content_json = content
        assistant.status = "complete"
        turn.status = "complete"
        turn.output_json = content
        turn.finished_at = dt.datetime.now(dt.UTC)
        emit(
            session,
            project_id,
            "message.completed",
            {
                "message_id": assistant_id,
                "conversation_id": turn.conversation_id,
                "seq": assistant.seq,
                "turn_id": turn_id,
                "run_id": turn.run_id,
                "content": content,
            },
        )
        return {"turn_id": turn_id, "status": "complete", "message_id": assistant_id, "content": content}


async def _run_smalltalk_turn(
    db: Database,
    gateway: ModelGateway,
    *,
    turn_id: str,
    assistant_id: str,
    project_id: str | None,
    conversation_id: str,
    seq: int,
    run_id: str,
    question: str,
    history_context: str,
    project_has_documents: bool,
    research_direction: str,
    fault: str | None,
    cancel_event: asyncio.Event,
) -> dict[str, Any]:
    """Answer ordinary conversation with the real model's natural text.

    No retrieval, no evidence aliases and no citation validation run here.  A
    casual reply must never invent a paper reference; the content carries empty
    citation lists so the UI cannot render evidence chips for it.
    """
    payload: dict[str, Any] = {"question": question, "conversation_summary": history_context}
    if project_id:
        payload["project"] = {
            "has_documents": project_has_documents,
            "research_direction": research_direction,
        }

    if cancel_event.is_set():
        return _cancelled_result(db, turn_id, assistant_id, project_id)
    provisional = _ProvisionalAnswer(
        db,
        turn_id=turn_id,
        message_id=assistant_id,
        project_id=project_id,
        conversation_id=conversation_id,
        seq=seq,
        run_id=run_id,
        cancel_event=cancel_event,
        json_mode=False,
        label="正在生成回答",
    )
    try:
        raw = await gateway.complete_text_contract(
            "chat_text",
            payload,
            project_id=project_id or "",
            run_id=run_id,
            fault=fault,
            cancel_event=cancel_event,
            on_text_delta=provisional.feed,
            on_reset=provisional.reset,
        )
    except CoScienceError as exc:
        prefix = provisional.text
        provisional.close()
        if exc.code == "CANCELLED":
            return _cancelled_result(db, turn_id, assistant_id, project_id, prefix=prefix)
        if not _fail_turn(db, turn_id, assistant_id, project_id, exc, prefix=prefix):
            return _cancelled_result(db, turn_id, assistant_id, project_id, prefix=prefix)
        return {"turn_id": turn_id, "status": "failed", "error": exc.to_problem()}

    provisional.close()
    text = str(raw.get("text") or "").strip()
    if not text:
        exc = CoScienceError(
            "MODEL_SCHEMA_VIOLATION",
            message="模型没有返回可显示的正文。",
            detail={"stage": "chat_text"},
        )
        if not _fail_turn(db, turn_id, assistant_id, project_id, exc, prefix=provisional.text):
            return _cancelled_result(db, turn_id, assistant_id, project_id, prefix=provisional.text)
        return {"turn_id": turn_id, "status": "failed", "error": exc.to_problem()}

    truncated = bool(raw.get("truncated"))
    if truncated:
        text = f"{text}\n\n（回答达到长度上限，已截断；可以降低思考强度或增大输出预算后重试。）"
    meta = raw.get("_meta") or {}
    content: dict[str, Any] = {
        "kind": "answer",
        "text": text,
        "blocks": [{"type": "text", "text": text}],
        "answer_status": "partial" if truncated else "answered",
        "reply_mode": "smalltalk",
        "truncated": truncated,
        "uncertainties": [],
        "used_document_ids": [],
        "used_paper_nos": [],
        "cited_evidence_ids": [],
        "unverified_evidence_ids": [],
        "violations": [],
        "scope": {
            "used_document_ids": [],
            "retrieved_not_used_document_ids": [],
            "not_retrieved_document_ids": [],
        },
        "provider_mode": meta.get("provider_mode"),
        "model_call_id": meta.get("model_call_id"),
        "model_attempts": raw.get("attempts"),
    }
    with db.session() as session:
        turn = session.get(Turn, turn_id)
        assistant = session.get(Message, assistant_id)
        if assistant is None:
            raise CoScienceError("NOT_FOUND", message="消息不存在。")
        if turn is None or turn.status == "cancelled" or cancel_event.is_set():
            _store_cancelled(session, turn, assistant, prefix=provisional.text)
            return {"turn_id": turn_id, "status": "cancelled"}
        assistant.content_json = content
        assistant.status = "complete"
        assistant.used_document_ids_json = []
        turn.status = "complete"
        turn.output_json = content
        turn.finished_at = dt.datetime.now(dt.UTC)
        emit(
            session,
            project_id,
            "message.completed",
            {
                "message_id": assistant_id,
                "conversation_id": conversation_id,
                "seq": seq,
                "turn_id": turn_id,
                "run_id": run_id,
                "content": content,
            },
        )
        log(
            "turn.completed",
            turn_id=turn_id,
            run_id=run_id,
            project_id=project_id,
            provider_mode=meta.get("provider_mode"),
            evidence_count=0,
            violations=0,
            reply_mode="smalltalk",
            truncated=truncated,
        )
        return {"turn_id": turn_id, "status": "complete", "message_id": assistant_id, "content": content}


def _store_cancelled(session: Session, turn: Turn | None, assistant: Message | None, *, prefix: str = "") -> None:
    """Persist a cancelled turn without discarding already generated text."""
    if turn is not None:
        if turn.status in ("complete", "failed", "cancelled"):
            return
        turn.status = "cancelled"
        turn.finished_at = dt.datetime.now(dt.UTC)
    if assistant is None:
        return
    existing = dict(assistant.content_json or {})
    text = prefix if prefix.strip() else str(existing.get("text") or "")
    if not text.strip():
        text = "已停止本次回答。"
    blocks: list[dict[str, Any]] = []
    text_block: dict[str, Any] = {"type": "text", "text": text}
    if text != "已停止本次回答。":
        # The prefix was never put through the evidence whitelist; the chip
        # state must say so instead of pretending a citation was located.
        text_block["citation_state"] = "unverified"
    blocks.append(text_block)
    blocks.append({"type": "run_status", "state": "cancelled", "label": "已停止 · 引用核验未完成"})
    content = {
        **existing,
        "kind": "answer",
        "text": text,
        "blocks": blocks,
        "answer_status": "cancelled",
        "provisional": False,
        "citation_state": "unverified",
        "cited_evidence_ids": [],
        "unverified_evidence_ids": [],
        "used_document_ids": [],
    }
    assistant.status = "cancelled"
    assistant.content_json = content
    if turn is not None:
        emit(
            session,
            turn.project_id,
            "turn.cancelled",
            {
                "turn_id": turn.id,
                "message_id": assistant.id,
                "conversation_id": turn.conversation_id,
                "seq": assistant.seq,
                "run_id": turn.run_id,
                "content": content,
            },
        )


def _finalize_cancelled_if_running(
    db: Database,
    turn_id: str,
    assistant_id: str,
    project_id: str | None,
    *,
    prefix: str = "",
) -> None:
    with db.session() as session:
        turn = session.get(Turn, turn_id)
        assistant = session.get(Message, assistant_id)
        if turn is None or turn.status != "running":
            return
        cancellations.cancel(turn_id)
        _store_cancelled(session, turn, assistant, prefix=prefix)


def _cancelled_result(
    db: Database,
    turn_id: str,
    assistant_id: str,
    project_id: str | None,
    *,
    prefix: str = "",
) -> dict[str, Any]:
    _finalize_cancelled_if_running(db, turn_id, assistant_id, project_id, prefix=prefix)
    return {"turn_id": turn_id, "status": "cancelled"}


def _fail_turn(
    db: Database,
    turn_id: str,
    assistant_id: str,
    project_id: str | None,
    exc: CoScienceError,
    *,
    prefix: str = "",
) -> bool:
    """Mark a turn failed unless cancellation already won the race.

    Returns False when the persisted turn is cancelled (or its event fired), so
    the caller can report ``cancelled`` instead of overwriting the terminal
    state with a late model error.  Any text generated before the failure is
    kept above the explicit error block; it was never evidence-validated.
    """
    with db.session() as session:
        turn = session.get(Turn, turn_id)
        assistant = session.get(Message, assistant_id)
        if turn is None or assistant is None:
            return True
        cancel_event = cancellations.get(turn_id)
        if turn.status == "cancelled" or (cancel_event is not None and cancel_event.is_set()):
            return False
        turn.status = "failed"
        turn.error_code = exc.code
        turn.finished_at = dt.datetime.now(dt.UTC)
        existing = dict(assistant.content_json or {})
        if not prefix.strip() and existing.get("provisional"):
            prefix = str(existing.get("text") or "")
        blocks: list[dict[str, Any]] = []
        text = exc.message
        if prefix.strip():
            text = f"{prefix}\n\n{exc.message}"
            blocks.append({"type": "text", "text": prefix, "citation_state": "unverified"})
        blocks.append(
            {"type": "error", "text": exc.message, "code": exc.code, "retryable": bool(exc.retryable)}
        )
        assistant.status = "failed"
        assistant.content_json = {
            "kind": "answer",
            "text": text,
            "blocks": blocks,
            "answer_status": "failed",
            "provisional": False,
            "citation_state": "unverified",
            "used_document_ids": [],
            "cited_evidence_ids": [],
            "unverified_evidence_ids": [],
        }
        emit(
            session,
            project_id,
            "message.failed",
            {
                "message_id": assistant_id,
                "conversation_id": turn.conversation_id,
                "seq": assistant.seq,
                "turn_id": turn_id,
                "run_id": turn.run_id,
                "content": assistant.content_json,
                "error": exc.to_problem(),
            },
        )
        return True


def cancel_turn(db: Database, turn_id: str) -> dict[str, Any]:
    # Stop the in-flight request before reading the persisted prefix; the
    # streaming callback checks this event before its next write.
    cancellations.cancel(turn_id)
    with db.session() as session:
        turn = session.get(Turn, turn_id)
        if turn is None:
            raise CoScienceError("NOT_FOUND", scope={"turn_id": turn_id})
        if turn.status in ("complete", "failed", "cancelled"):
            return {"turn_id": turn_id, "status": turn.status}
        assistant = session.execute(
            select(Message).where(
                Message.conversation_id == turn.conversation_id,
                Message.run_id == turn.run_id,
                Message.role == "assistant",
            )
        ).scalars().first()
        _store_cancelled(session, turn, assistant)
        return {"turn_id": turn_id, "status": "cancelled"}
