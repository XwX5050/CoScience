"""Pre-flight evidence validation for exports.

The check validates everything that WOULD be exported, using the same
read-side selection as the formatters. Products keep their original evidence
references, so a manually invalidated / superseded / out-of-scope reference is
a blocking issue (default 409) instead of being filtered away before the
check. Historical rows that are not part of the export never appear here; the
selection reports product-, matrix-cell/group- and item-level omissions
separately as non-blocking warnings. An id that exists nowhere is flagged
``missing`` so an ``allow_unverified`` export cannot leave an unexplained
dangling reference. Question/message evidence citations and annotation
evidence follow the same check as notes; conversation/message question links
are relation rows and carry no evidence to validate. Message citations are
checked in both representations: independent MessageEvidenceLink rows and the
``content`` fields consumed by the chat Thread (citation blocks, cited/
unverified ids, understanding omissions).
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from ..models import DifferenceSide
from .export_collect import collect_export_data
from .export_format import content_evidence_ids, messages_entries, used_evidence_ids


def evidence_check(session: Session, project_id: str) -> dict[str, Any]:
    """Validate the currently exportable data for a project."""
    return evidence_check_data(collect_export_data(session, project_id))


def counts_for(data: dict[str, Any]) -> dict[str, int]:
    """Counts shared by the export checks, /export-counts and the UI."""
    return {
        "documents": len(data["documents"]),
        "claims": len(data["claims"]),
        "evidence": len(data["evidence"]),
        "matrix_cells": len(data["cells"]),
        "difference_groups": len(data["difference_groups"]),
        "materials": len(data["materials"]),
        "reports": len(data["reports"]),
        "notes": len(data["notes"]),
        "questions": len(data.get("questions") or []),
        "question_links": len(data.get("question_links") or []),
        "conversations": len(data.get("conversations") or []),
        "messages": len(data.get("messages") or []),
        "message_evidence_links": len(data.get("message_evidence_links") or []),
        "annotations": len(data.get("annotations") or []),
    }


def evidence_check_data(data: dict[str, Any]) -> dict[str, Any]:
    issues: list[dict[str, Any]] = []
    project_id = data["project"].id
    document_ids = {document.id for document in data["documents"]}
    evidence = data["evidence"]
    all_evidence = data.get("all_evidence") or {}
    referenced: set[str] = set()

    def check_evidence(evidence_id: str, *, owner_document_id: str | None, origin: str, ref: str) -> bool:
        referenced.add(evidence_id)
        row = evidence.get(evidence_id)
        if row is None:
            archived = all_evidence.get(evidence_id)
            if archived is None:
                # No row anywhere: make the dangling id explicit so a permitted
                # export can render a "missing" locator instead of nothing.
                issues.append(
                    {
                        "code": "EVIDENCE_STALE",
                        "origin": origin,
                        "ref": ref,
                        "evidence_id": evidence_id,
                        "missing": True,
                    }
                )
                return False
            issue = {
                "code": "EVIDENCE_STALE",
                "origin": origin,
                "ref": ref,
                "evidence_id": evidence_id,
                "state": archived.state,
                "document_id": archived.document_id,
            }
            if archived.document_id not in document_ids:
                issue["archived"] = True
            issues.append(issue)
            return False
        if row.project_id != project_id:
            issues.append(
                {
                    "code": "EVIDENCE_CROSS_PROJECT",
                    "origin": origin,
                    "ref": ref,
                    "evidence_id": evidence_id,
                    "state": row.state,
                    "document_id": row.document_id,
                }
            )
            return False
        if row.document_id not in document_ids:
            issues.append(
                {
                    "code": "EVIDENCE_OUT_OF_SCOPE",
                    "origin": origin,
                    "ref": ref,
                    "evidence_id": evidence_id,
                    "state": row.state,
                    "document_id": row.document_id,
                }
            )
            return False
        if row.state != "active":
            issues.append(
                {
                    "code": "EVIDENCE_STALE",
                    "origin": origin,
                    "ref": ref,
                    "evidence_id": evidence_id,
                    "state": row.state,
                    "document_id": row.document_id,
                }
            )
            return False
        if row.page_index is None or row.page_index < 0:
            issues.append({"code": "EVIDENCE_INVALID_LOCATION", "origin": origin, "ref": ref, "evidence_id": evidence_id})
            return False
        if not (row.quote_raw or "").strip():
            issues.append({"code": "EVIDENCE_QUOTE_EMPTY", "origin": origin, "ref": ref, "evidence_id": evidence_id})
            return False
        if not row.bbox_json or len(row.bbox_json) != 4:
            issues.append({"code": "EVIDENCE_INVALID_LOCATION", "origin": origin, "ref": ref, "evidence_id": evidence_id})
            return False
        if owner_document_id is not None and row.document_id != owner_document_id:
            issues.append({"code": "EVIDENCE_DOCUMENT_MISMATCH", "origin": origin, "ref": ref, "evidence_id": evidence_id})
            return False
        return True

    # summaries: each sentence's links must be real EvidenceLink rows
    links_by_claim: dict[str, list[str]] = {}
    for link in data["links"]:
        links_by_claim.setdefault(link.claim_id, []).append(link.evidence_id)
    for claim in data["claims"]:
        evidence_ids = links_by_claim.get(claim.id, [])
        if claim.statement_type == "direct" and not evidence_ids:
            issues.append({"code": "SUMMARY_WITHOUT_EVIDENCE", "origin": "summary", "ref": claim.id})
        for evidence_id in evidence_ids:
            check_evidence(evidence_id, owner_document_id=claim.document_id, origin="summary", ref=claim.id)

    # matrix cells: reported cells must use real EvidenceLink rows, not counters
    for cell in data["cells"]:
        claim_links = data["cell_links"].get(cell.claim_id, []) if cell.claim_id else []
        if cell.stance == "reported":
            if not claim_links:
                issues.append({"code": "CELL_WITHOUT_EVIDENCE", "origin": "matrix_cell", "ref": cell.id})
            for evidence_id in claim_links:
                check_evidence(evidence_id, owner_document_id=cell.document_id, origin="matrix_cell", ref=cell.id)

    # difference sides: distinct papers per group, each side must have evidence
    sides_by_group: dict[str, list[DifferenceSide]] = {}
    for side in data["difference_sides"]:
        sides_by_group.setdefault(side.group_id, []).append(side)
    for group in data["difference_groups"]:
        sides = sorted(sides_by_group.get(group.id, []), key=lambda row: row.side)
        for side in sides:
            for evidence_id in side.evidence_ids_json:
                check_evidence(evidence_id, owner_document_id=side.document_id, origin="difference_side", ref=side.id)
            if not side.evidence_ids_json:
                issues.append(
                    {"code": "DIFFERENCE_SIDE_WITHOUT_EVIDENCE", "origin": "difference_side", "ref": side.id, "document_id": side.document_id}
                )
        if sides and len(sides) >= 2 and len({side.document_id for side in sides[:2]}) < 2:
            issues.append({"code": "DIFFERENCE_SAME_PAPER", "origin": "difference_group", "ref": group.id})

    # materials cards: evidence must belong to the card's own paper. Summary
    # and challenges are cross-paper items; they keep their whole text and
    # original references so a bad reference becomes an issue, never a
    # silently stripped item.
    for entry in data["materials"]:
        content = entry["content"]
        for card in content.get("cards") or []:
            if not isinstance(card, dict):
                continue
            card_document = card.get("document_id")
            for item in card.get("usable_content") or []:
                if not isinstance(item, dict):
                    continue
                for evidence_id in item.get("evidence_ids") or []:
                    check_evidence(evidence_id, owner_document_id=card_document, origin="material", ref=card.get("document_id", ""))
        summary = content.get("summary")
        if isinstance(summary, dict):
            for evidence_id in summary.get("evidence_ids") or []:
                check_evidence(evidence_id, owner_document_id=None, origin="material", ref="summary")
        for item in content.get("challenges") or []:
            if not isinstance(item, dict):
                continue
            for evidence_id in item.get("evidence_ids") or []:
                check_evidence(evidence_id, owner_document_id=None, origin="material", ref="challenges")

    # reports: every paragraph's evidence must exist and belong to the paper
    for entry in data["reports"]:
        report = entry["report"]
        content = entry["content"]
        for section in content.get("sections") or []:
            if not isinstance(section, dict):
                continue
            for paragraph in section.get("paragraphs") or []:
                if not isinstance(paragraph, dict):
                    continue
                for evidence_id in paragraph.get("evidence_ids") or []:
                    check_evidence(evidence_id, owner_document_id=report.document_id, origin="report", ref=report.id)
        for quote in content.get("key_quotes") or []:
            if not isinstance(quote, dict):
                continue
            for evidence_id in quote.get("evidence_ids") or []:
                check_evidence(evidence_id, owner_document_id=report.document_id, origin="report", ref=report.id)

    # notes: evidence links must resolve
    for link in data["note_links"]:
        if link.target_type == "evidence":
            check_evidence(link.target_id, owner_document_id=None, origin="note", ref=link.note_id)

    # questions and messages: evidence citations are user-visible references,
    # so they follow the same strict check as notes. Conversation/message
    # question links are relation rows without evidence content.
    for link in data.get("question_links") or []:
        if link.target_type == "evidence":
            check_evidence(link.target_id, owner_document_id=None, origin="question", ref=link.question_id)

    # Message citations live in two places: the independent
    # MessageEvidenceLink rows and the message content itself (citation
    # blocks, cited/unverified ids, understanding omissions). Both are what
    # the Thread renders, so both must pass the same strict check.
    message_links: dict[str, list[str]] = {}
    for link in data.get("message_evidence_links") or []:
        message_links.setdefault(link.message_id, []).append(link.evidence_id)
    for message in messages_entries(data):
        evidence_ids: list[str] = []
        for evidence_id in [
            *content_evidence_ids(message["content"]),
            *message_links.get(message["id"], []),
        ]:
            if evidence_id not in evidence_ids:
                evidence_ids.append(evidence_id)
        for evidence_id in evidence_ids:
            check_evidence(evidence_id, owner_document_id=None, origin="message", ref=message["id"])

    for annotation in data.get("annotations") or []:
        if annotation.evidence_id:
            check_evidence(
                annotation.evidence_id,
                owner_document_id=annotation.document_id,
                origin="annotation",
                ref=annotation.id,
            )

    # Every id the formatters would actually emit must reach the check, even
    # when a product exposes references outside the Claim/EvidenceLink graph
    # (for example a card summary sentence). No dangling id without an issue.
    for evidence_id in used_evidence_ids(data):
        if isinstance(evidence_id, str) and evidence_id not in referenced:
            check_evidence(evidence_id, owner_document_id=None, origin="export", ref=evidence_id)

    omissions = list(data.get("omissions") or [])
    return {
        "ok": not issues,
        "issues": issues,
        "warnings": omissions,
        "omissions": omissions,
        **counts_for(data),
    }
