"""Read models used by the API layer."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..errors import CoScienceError
from ..models import (
    Block,
    Claim,
    Conversation,
    DifferenceGroup,
    DifferenceSide,
    Document,
    Evidence,
    EvidenceLink,
    Matrix,
    MatrixCell,
    Message,
    MessageEvidenceLink,
    Note,
    NoteLink,
    Question,
    QuestionLink,
    Template,
)
from .datetimes import isoformat_utc
from .matrices import paper_no_sort_key
from .templates import content_hash, template_fields


def matrix_view(session: Session, matrix_id: str) -> dict[str, Any]:
    matrix = session.get(Matrix, matrix_id)
    if matrix is None:
        raise CoScienceError("NOT_FOUND", scope={"matrix_id": matrix_id})
    project_id = matrix.project_id
    project_document_ids = select(Document.id).where(Document.project_id == project_id)
    # A matrix read model is strictly project-scoped: a forged cell/side row
    # that points at another project's paper must neither render its text nor
    # widen the document set.
    cells = list(
        session.execute(
            select(MatrixCell)
            .join(Document, MatrixCell.document_id == Document.id)
            .where(
                MatrixCell.matrix_id == matrix_id,
                MatrixCell.project_id == project_id,
                Document.project_id == project_id,
            )
        ).scalars()
    )
    groups = list(
        session.execute(
            select(DifferenceGroup).where(
                DifferenceGroup.matrix_id == matrix_id,
                DifferenceGroup.project_id == project_id,
            )
        ).scalars()
    )
    sides = (
        list(
            session.execute(
                select(DifferenceSide).where(
                    DifferenceSide.group_id.in_([group.id for group in groups]),
                    DifferenceSide.document_id.in_(project_document_ids),
                )
            ).scalars()
        )
        if groups
        else []
    )
    sides_by_group: dict[str, list[DifferenceSide]] = {}
    for side in sides:
        sides_by_group.setdefault(side.group_id, []).append(side)

    # The matrix owns its document set: papers removed from the project (or
    # deleted after the matrix was built) still render their historical
    # metadata, while papers that were never part of it never appear.
    document_ids = {cell.document_id for cell in cells} | {side.document_id for side in sides}
    documents = (
        list(
            session.execute(
                select(Document).where(Document.id.in_(document_ids), Document.project_id == project_id)
            ).scalars()
        )
        if document_ids
        else []
    )
    documents.sort(key=lambda document: paper_no_sort_key(document.paper_no))
    claim_ids = {cell.claim_id for cell in cells if cell.claim_id}
    links_by_claim: dict[str, list[EvidenceLink]] = {}
    if claim_ids:
        # Claim backlinks are part of the read model: filter both the claim and
        # the evidence by the matrix project so a forged link cannot leak
        # another project's evidence id.
        for link in session.execute(
            select(EvidenceLink)
            .join(Claim, EvidenceLink.claim_id == Claim.id)
            .join(Evidence, EvidenceLink.evidence_id == Evidence.id)
            .where(
                EvidenceLink.claim_id.in_(claim_ids),
                Claim.project_id == project_id,
                Evidence.project_id == project_id,
            )
        ).scalars():
            links_by_claim.setdefault(link.claim_id, []).append(link)

    cell_payloads = [
        {
            "id": cell.id,
            "document_id": cell.document_id,
            "dimension_key": cell.dimension_key,
            "text": cell.text,
            "stance": cell.stance,
            "review_state": cell.review_state,
            "evidence_count": cell.evidence_count,
            "evidence_ids": [link.evidence_id for link in links_by_claim.get(cell.claim_id or "", [])],
        }
        for cell in cells
    ]
    # columns come from the template snapshot this matrix was built with,
    # never from a hardcoded list; history keeps its own view.
    template = session.get(Template, matrix.template_id) if matrix.template_id else None
    if template is not None and template.project_id != project_id:
        # A cross-project template id must not leak its name, labels or column
        # keys into this matrix view.
        template = None
    dimensions = template_fields(template)
    return {
        "id": matrix.id,
        "project_id": matrix.project_id,
        "status": matrix.status,
        "artifact_version": matrix.artifact_version,
        "provider_mode": matrix.provider_mode,
        "model_id": matrix.model_id,
        "run_id": matrix.run_id,
        "template_id": matrix.template_id,
        "template_version": matrix.template_version,
        "template_name": template.name if template else None,
        "template_content_hash": content_hash(dimensions) if template else None,
        "documents": [{"id": d.id, "paper_no": d.paper_no, "title": d.title} for d in documents],
        "dimensions": dimensions,
        "cells": cell_payloads,
        "difference_groups": [
            {
                "id": g.id,
                "dimension_key": g.dimension_key,
                "relation": g.relation,
                "comparability": g.comparability,
                "rationale": g.rationale,
                "sides": [
                    {
                        "document_id": s.document_id,
                        "side": s.side,
                        "position": s.position,
                        "evidence_ids": s.evidence_ids_json,
                    }
                    for s in sorted(sides_by_group.get(g.id, []), key=lambda x: x.side)
                ],
            }
            for g in groups
            # sides are filtered by project above; a group whose every side
            # belonged to another project has nothing left to render.
            if sides_by_group.get(g.id)
        ],
    }


def evidence_view(session: Session, evidence_id: str) -> dict[str, Any]:
    evidence = session.get(Evidence, evidence_id)
    if evidence is None:
        raise CoScienceError("NOT_FOUND", message="引用不存在或已失效。", scope={"evidence_id": evidence_id})
    # The evidence row owns the project scope: a forged document id must not
    # render another project's paper metadata (or leak that document's id).
    document = (
        session.execute(
            select(Document).where(Document.id == evidence.document_id, Document.project_id == evidence.project_id)
        )
        .scalars()
        .first()
    )
    block = session.get(Block, evidence.block_id)
    # Claim backlinks are resolved in one batch but only for this project's
    # claims; a forged link to another project's claim is dropped entirely.
    links = list(
        session.execute(
            select(EvidenceLink)
            .join(Claim, EvidenceLink.claim_id == Claim.id)
            .where(
                EvidenceLink.evidence_id == evidence_id,
                Claim.project_id == evidence.project_id,
            )
        ).scalars()
    )
    backlinks: list[dict[str, Any]] = [
        {"type": "claim", "claim_id": link.claim_id, "relation": link.relation, "origin": link.origin} for link in links
    ]

    # conversations/messages that cited this evidence (strict project scope);
    # all related rows are fetched in one batch per table.
    message_links = list(
        session.execute(select(MessageEvidenceLink).where(MessageEvidenceLink.evidence_id == evidence_id)).scalars()
    )
    message_ids = {message_link.message_id for message_link in message_links}
    messages = (
        {
            message.id: message
            for message in session.execute(
                select(Message).where(
                    Message.id.in_(message_ids),
                    Message.project_id == evidence.project_id,
                )
            ).scalars()
        }
        if message_ids
        else {}
    )
    conversation_ids = {message.conversation_id for message in messages.values()}
    conversations = (
        {
            conversation.id: conversation
            for conversation in session.execute(
                select(Conversation).where(Conversation.id.in_(conversation_ids))
            ).scalars()
        }
        if conversation_ids
        else {}
    )
    question_links: dict[str, QuestionLink] = {}
    if message_ids:
        for question_link in session.execute(
            select(QuestionLink).where(
                QuestionLink.target_type == "message",
                QuestionLink.target_id.in_(message_ids),
                QuestionLink.question_id.in_(
                    select(Question.id).where(Question.project_id == evidence.project_id)
                ),
            )
        ).scalars():
            question_links.setdefault(question_link.target_id, question_link)
    for message_link in message_links:
        message = messages.get(message_link.message_id)
        if message is None:
            continue
        conversation = conversations.get(message.conversation_id)
        question_link = question_links.get(message.id)
        preview = str(message.content_json.get("text") or "")[:120]
        if not preview:
            for part in message.content_json.get("blocks", []):
                if part.get("text"):
                    preview = str(part["text"])[:120]
                    break
        backlinks.append(
            {
                "type": "message",
                "message_id": message.id,
                "conversation_id": conversation.id if conversation else message.conversation_id,
                "question_id": question_link.question_id if question_link else None,
                "support_level": message_link.support_level,
                "citation_state": message_link.citation_state,
                "preview": preview,
                "created_at": isoformat_utc(message.created_at),
            }
        )

    # notes that link this evidence (strict project scope), fetched in a batch
    note_links = list(
        session.execute(select(NoteLink).where(NoteLink.target_type == "evidence", NoteLink.target_id == evidence_id)).scalars()
    )
    note_ids = {note_link.note_id for note_link in note_links}
    notes = (
        {
            note.id: note
            for note in session.execute(
                select(Note).where(Note.id.in_(note_ids), Note.project_id == evidence.project_id)
            ).scalars()
        }
        if note_ids
        else {}
    )
    for note_link in note_links:
        note = notes.get(note_link.note_id)
        if note is None:
            continue
        backlinks.append(
            {
                "type": "note",
                "note_id": note.id,
                "title": note.title,
                "excerpt": (note.body or "")[:80],
            }
        )

    return {
        "id": evidence.id,
        "project_id": evidence.project_id,
        "document_id": document.id if document else "",
        "paper_no": document.paper_no if document else "",
        "title": document.title if document else "",
        "page_index": evidence.page_index,
        "page_number": evidence.page_index + 1,
        "bbox": evidence.bbox_json,
        "quote": evidence.quote_raw,
        "state": evidence.state,
        "confidence": evidence.confidence,
        "section": block.section if block else None,
        "char_start": evidence.char_start,
        "char_end": evidence.char_end,
        "parser_version": evidence.parser_version,
        "quote_hash": evidence.quote_hash,
        "backlinks": backlinks,
    }
