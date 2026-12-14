"""User-authored data: annotations, notes, questions and correction revisions.

These rows are never overwritten by re-runs; every change is appended as a
revision so history stays auditable.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..errors import CoScienceError
from ..ids import new_id
from ..models import (
    Annotation,
    Claim,
    Document,
    Evidence,
    EvidenceLink,
    MatrixCell,
    Message,
    Note,
    NoteLink,
    Question,
    QuestionLink,
    Revision,
)
from .datetimes import isoformat_utc

ALLOWED_ANNOTATION_KINDS = {"support", "refute", "question", "definition"}
ALLOWED_QUESTION_STATUS = {"open", "partial", "resolved"}
ALLOWED_EVIDENCE_STATES = {"active", "superseded", "invalid"}
ALLOWED_EVIDENCE_CONFIDENCE = {"high", "low_confidence", "unlocatable"}
# Re-sending one of these states is an explicit human freeze, not a no-op:
# parse persistence must see the revision to stop auto-reviving the quote.
MANUAL_EVIDENCE_STATES = {"superseded", "invalid"}


def _require_text(value: Any, message: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise CoScienceError("VALIDATION_FAILED", message=message)
    return value


def _clean_locator(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise CoScienceError("VALIDATION_FAILED", message="locator 必须是对象。")
    locator = dict(raw)
    if "page_index" in locator:
        page_index = locator.get("page_index")
        if page_index is None:
            locator.pop("page_index", None)
        elif type(page_index) is not int or page_index < 0:
            raise CoScienceError("VALIDATION_FAILED", message="locator.page_index 必须是非负整数。")
    if "rects" in locator and locator["rects"] is not None:
        raw_rects = locator["rects"]
        if not isinstance(raw_rects, list):
            raise CoScienceError("VALIDATION_FAILED", message="locator.rects 必须是数组。")
        cleaned_rects: list[list[float]] = []
        for item in raw_rects[:64]:
            if not isinstance(item, (list, tuple)) or len(item) != 4:
                continue
            try:
                x0, y0, x1, y1 = (float(item[0]), float(item[1]), float(item[2]), float(item[3]))
            except (TypeError, ValueError):
                continue
            if 0.0 <= x0 < x1 <= 1.0 and 0.0 <= y0 < y1 <= 1.0:
                cleaned_rects.append([round(x0, 6), round(y0, 6), round(x1, 6), round(y1, 6)])
        locator["rects"] = cleaned_rects
    return locator


def create_annotation(session: Session, project_id: str, document_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    document = session.get(Document, document_id)
    if document is None or document.project_id != project_id:
        raise CoScienceError("NOT_FOUND", scope={"document_id": document_id})

    evidence_id = payload.get("evidence_id")
    if evidence_id is not None and not isinstance(evidence_id, str):
        raise CoScienceError("VALIDATION_FAILED", message="evidence_id 必须是字符串。")
    if isinstance(evidence_id, str):
        evidence_id = evidence_id.strip() or None

    # Explicit evidence ownership errors take precedence over empty-content /
    # kind / comment validation so cross-project or cross-document calls never
    # collapse into VALIDATION_FAILED.
    evidence: Evidence | None = None
    if evidence_id:
        evidence = session.get(Evidence, evidence_id)
        if evidence is None:
            # Stale/missing evidence backlink is dropped instead of rejecting the user note.
            evidence_id = None
        else:
            if evidence.project_id != project_id:
                raise CoScienceError("EVIDENCE_CROSS_PROJECT", scope={"evidence_id": evidence_id})
            if evidence.document_id != document_id:
                raise CoScienceError(
                    "EVIDENCE_OUT_OF_SCOPE",
                    message="证据不属于该论文。",
                    scope={"evidence_id": evidence_id},
                )

    kind = payload.get("kind", "support")
    if kind is None:
        kind = "support"
    if not isinstance(kind, str) or kind not in ALLOWED_ANNOTATION_KINDS:
        raise CoScienceError("VALIDATION_FAILED", message="批注类型不合法。")

    comment = _require_text(payload.get("comment"), "批注备注必须是字符串。")
    quote = _require_text(payload.get("quote"), "引文必须是字符串。").strip()
    locator = _clean_locator(payload.get("locator"))

    if not comment.strip() and not quote:
        raise CoScienceError("VALIDATION_FAILED", message="批注内容不能为空。")

    # Only check cross-page mismatch when page_index is explicitly present;
    # document-level annotations (no page_index) keep their explicit same-doc backlink.
    page_index = locator.get("page_index")
    if evidence is not None and page_index is not None and evidence.page_index != page_index:
        evidence_id = None

    annotation = Annotation(
        id=new_id("ann"),
        project_id=project_id,
        document_id=document_id,
        evidence_id=evidence_id,
        kind=kind,
        comment=comment,
        quote=quote,
        locator_json=locator,
    )
    session.add(annotation)
    session.flush()
    return _annotation_payload(annotation)


def _annotation_payload(annotation: Annotation) -> dict[str, Any]:
    return {
        "id": annotation.id,
        "project_id": annotation.project_id,
        "document_id": annotation.document_id,
        "evidence_id": annotation.evidence_id,
        "kind": annotation.kind,
        "comment": annotation.comment,
        "quote": annotation.quote,
        "locator": annotation.locator_json,
        "created_at": isoformat_utc(annotation.created_at),
    }


def list_annotations(session: Session, project_id: str, document_id: str | None = None) -> list[dict[str, Any]]:
    stmt = select(Annotation).where(Annotation.project_id == project_id)
    if document_id:
        stmt = stmt.where(Annotation.document_id == document_id)
    rows = session.execute(stmt.order_by(Annotation.created_at.desc())).scalars().all()
    return [_annotation_payload(a) for a in rows]


def create_note(session: Session, project_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    from .projects import get_project

    get_project(session, project_id)
    body = _require_text(payload.get("body"), "笔记内容必须是字符串。").strip()
    if not body:
        raise CoScienceError("VALIDATION_FAILED", message="笔记内容不能为空。")
    title = payload.get("title")
    if title is None or title == "":
        title = body[:30]
    elif not isinstance(title, str):
        raise CoScienceError("VALIDATION_FAILED", message="笔记标题必须是字符串。")
    links = payload.get("links")
    if links is None:
        links = []
    if not isinstance(links, list):
        raise CoScienceError("VALIDATION_FAILED", message="笔记链接必须是数组。")
    if any(not isinstance(link, dict) for link in links):
        raise CoScienceError("VALIDATION_FAILED", message="每条笔记链接必须是对象。")
    note = Note(id=new_id("note"), project_id=project_id, title=title, body=body)
    session.add(note)
    session.flush()
    for link in links:
        target_type = link.get("type")
        target_id = link.get("id")
        if target_type not in {"evidence", "claim", "matrix_cell", "message"} or not target_id:
            raise CoScienceError("VALIDATION_FAILED", message="笔记链接类型或目标不合法。")
        targets = {
            "evidence": Evidence,
            "claim": Claim,
            "matrix_cell": MatrixCell,
            "message": Message,
        }
        target = session.get(targets[target_type], target_id)
        if target is None or getattr(target, "project_id", None) != project_id:
            raise CoScienceError("NOT_FOUND", message="笔记链接目标不存在或不属于当前项目。")
        session.add(NoteLink(id=new_id("nl"), note_id=note.id, target_type=target_type, target_id=target_id))
    return {
        "id": note.id,
        "project_id": note.project_id,
        "title": note.title,
        "body": note.body,
        "links": links,
        "created_at": isoformat_utc(note.created_at),
    }


def list_notes(session: Session, project_id: str) -> list[dict[str, Any]]:
    notes = session.execute(select(Note).where(Note.project_id == project_id).order_by(Note.created_at.desc())).scalars().all()
    links = session.execute(
        select(NoteLink).where(NoteLink.note_id.in_([n.id for n in notes] or [""]))
    ).scalars().all()
    by_note: dict[str, list[dict[str, str]]] = {}
    for link in links:
        by_note.setdefault(link.note_id, []).append({"type": link.target_type, "id": link.target_id})
    return [
        {
            "id": n.id,
            "title": n.title,
            "body": n.body,
            "links": by_note.get(n.id, []),
            "created_at": isoformat_utc(n.created_at),
        }
        for n in notes
    ]


def create_question_row(session: Session, project_id: str, payload: dict[str, Any]) -> Question:
    from .projects import get_project

    get_project(session, project_id)
    body = _require_text(payload.get("body"), "疑问内容必须是字符串。").strip()
    if not body:
        raise CoScienceError("VALIDATION_FAILED", message="疑问内容不能为空。")
    document_id = payload.get("document_id")
    if document_id:
        document = session.get(Document, document_id)
        if document is None or document.project_id != project_id:
            raise CoScienceError("VALIDATION_FAILED", message="论文不存在或不属于当前项目。", scope={"document_id": document_id})
    question = Question(id=new_id("qst"), project_id=project_id, document_id=document_id, body=body)
    session.add(question)
    session.flush()
    return question


def get_question(session: Session, question_id: str) -> Question:
    question = session.get(Question, question_id)
    if question is None:
        raise CoScienceError("NOT_FOUND", message="疑问不存在。", scope={"question_id": question_id})
    return question


def link_question_target(session: Session, question_id: str, target_type: str, target_id: str) -> None:
    """Idempotently persist a question->target relation (unique per triple)."""
    if target_type not in {"conversation", "message", "evidence"} or not target_id:
        raise CoScienceError("VALIDATION_FAILED", message="疑问关联类型非法。")
    existing = session.execute(
        select(QuestionLink).where(
            QuestionLink.question_id == question_id,
            QuestionLink.target_type == target_type,
            QuestionLink.target_id == target_id,
        )
    ).scalars().first()
    if existing is not None:
        return
    session.add(QuestionLink(id=new_id("ql"), question_id=question_id, target_type=target_type, target_id=str(target_id)))


def _question_relations(session: Session, question: Question) -> dict[str, Any]:
    # Explicit (created_at, id) ordering keeps "latest" deterministic even when
    # a turn writes several links in the same clock tick or an index scan would
    # otherwise decide the order.
    links = list(
        session.execute(
            select(QuestionLink)
            .where(QuestionLink.question_id == question.id)
            .order_by(QuestionLink.created_at, QuestionLink.id)
        ).scalars()
    )
    conversation_ids = [link.target_id for link in links if link.target_type == "conversation"]
    message_ids = [link.target_id for link in links if link.target_type == "message"]
    # keep the freshest conversation/message pair (latest created)
    conversation_id = conversation_ids[-1] if conversation_ids else None
    answer_message_id = None
    if message_ids:
        rows = list(
            session.execute(
                select(Message)
                .where(Message.id.in_(message_ids))
                .order_by(Message.created_at, Message.id)
            ).scalars()
        )
        answer_message_id = rows[-1].id if rows else None
    evidence_ids = [link.target_id for link in links if link.target_type == "evidence"]
    return {
        "conversation_id": conversation_id,
        "answer_message_id": answer_message_id,
        "evidence_ids": evidence_ids,
    }


def question_payload_with_relations(session: Session, question: Question) -> dict[str, Any]:
    return {**_question_payload(question), **_question_relations(session, question)}


def _question_payload(question: Question) -> dict[str, Any]:
    return {
        "id": question.id,
        "project_id": question.project_id,
        "document_id": question.document_id,
        "body": question.body,
        "status": question.status,
        "answer_note": question.answer_note,
        "created_at": isoformat_utc(question.created_at),
        "updated_at": isoformat_utc(question.updated_at),
    }


def list_question_rows(session: Session, project_id: str, status: str | None = None) -> list[Question]:
    stmt = select(Question).where(Question.project_id == project_id)
    if status:
        if status not in ALLOWED_QUESTION_STATUS:
            raise CoScienceError("VALIDATION_FAILED", message="疑问状态不合法。")
        stmt = stmt.where(Question.status == status)
    return list(session.execute(stmt.order_by(Question.created_at.desc())).scalars().all())


def list_questions(session: Session, project_id: str, status: str | None = None) -> list[dict[str, Any]]:
    return [_question_payload(q) for q in list_question_rows(session, project_id, status)]


def update_question(session: Session, question_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    question = session.get(Question, question_id)
    if question is None:
        raise CoScienceError("NOT_FOUND", scope={"question_id": question_id})
    previous = _question_payload(question)
    if "status" in payload and payload["status"] is not None:
        status = payload["status"]
        if not isinstance(status, str) or status not in ALLOWED_QUESTION_STATUS:
            raise CoScienceError("VALIDATION_FAILED", message="疑问状态不合法。")
        question.status = status
    if "answer_note" in payload and payload["answer_note"] is not None:
        answer_note = payload["answer_note"]
        if not isinstance(answer_note, str):
            raise CoScienceError("VALIDATION_FAILED", message="疑问答注必须是字符串。")
        question.answer_note = answer_note
    session.add(
        Revision(
            id=new_id("rev"),
            project_id=question.project_id,
            entity_type="question",
            entity_id=question.id,
            actor="user",
            previous_json=previous,
            next_json=_question_payload(question),
            reason=payload.get("reason", "用户更新疑问状态"),
        )
    )
    session.flush()
    return _question_payload(question)


def record_correction(session: Session, evidence_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    evidence = session.get(Evidence, evidence_id)
    if evidence is None:
        raise CoScienceError("NOT_FOUND", scope={"evidence_id": evidence_id})
    requested_state = payload.get("state")
    requested_confidence = payload.get("confidence")
    if requested_state is not None and (
        not isinstance(requested_state, str) or requested_state not in ALLOWED_EVIDENCE_STATES
    ):
        raise CoScienceError("VALIDATION_FAILED", message="证据状态不合法。")
    if requested_confidence is not None and (
        not isinstance(requested_confidence, str)
        or requested_confidence not in ALLOWED_EVIDENCE_CONFIDENCE
    ):
        raise CoScienceError("VALIDATION_FAILED", message="证据置信度不合法。")
    next_state = evidence.state if requested_state is None else requested_state
    next_confidence = evidence.confidence if requested_confidence is None else requested_confidence
    reaffirms_manual_decision = requested_state in MANUAL_EVIDENCE_STATES
    if (
        next_state == evidence.state
        and next_confidence == evidence.confidence
        and not reaffirms_manual_decision
    ):
        # Re-sending ordinary current values is not a change: no audit row is
        # fabricated for a write that never happened. A repeated manual
        # invalid/superseded decision is different: it is the user's explicit
        # freeze and must stay auditable.
        return {
            "evidence_id": evidence.id,
            "state": evidence.state,
            "confidence": evidence.confidence,
            "revision_id": None,
        }
    previous = {"state": evidence.state, "confidence": evidence.confidence}
    evidence.state = next_state
    evidence.confidence = next_confidence
    revision = Revision(
        id=new_id("rev"),
        project_id=evidence.project_id,
        entity_type="evidence",
        entity_id=evidence.id,
        actor="user",
        previous_json=previous,
        next_json={"state": evidence.state, "confidence": evidence.confidence},
        reason=payload.get("reason", "人工核验证据"),
    )
    session.add(revision)
    session.flush()
    return {
        "evidence_id": evidence.id,
        "state": evidence.state,
        "confidence": evidence.confidence,
        "revision_id": revision.id,
    }


def claim_context(session: Session, claim_id: str) -> dict[str, Any]:
    claim = session.get(Claim, claim_id)
    if claim is None:
        raise CoScienceError("NOT_FOUND", scope={"claim_id": claim_id})
    links = session.execute(select(EvidenceLink).where(EvidenceLink.claim_id == claim_id)).scalars().all()
    return {
        "claim": {"id": claim.id, "text": claim.text, "slot": claim.slot, "kind": claim.kind},
        "evidence_ids": [link.evidence_id for link in links],
    }
