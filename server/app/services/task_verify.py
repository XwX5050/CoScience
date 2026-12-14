"""Deterministic verification report for a finished analysis.

The runner owns scheduling, cancellation and persistence; this module only reads
the current cards, matrix and evidence and decides whether the produced result
is structurally complete and meets the task's acceptance requirement.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..errors import CoScienceError
from ..models import (
    Claim,
    DifferenceGroup,
    DifferenceSide,
    Document,
    Evidence,
    EvidenceLink,
    Matrix,
    MatrixCell,
    PaperCard,
)
from .analysis import SUMMARY_SLOTS
from .templates import resolve_template, template_fields


def build_verification(
    session: Session,
    *,
    project_id: str,
    document_ids: list[str],
    template_id: str | None = None,
    required_genuine: int = 0,
) -> dict[str, Any]:
    try:
        template = resolve_template(session, project_id, template_id)
    except CoScienceError:
        template = None
    dimension_keys = [field["key"] for field in template_fields(template)]
    documents = list(
        session.execute(
            select(Document).where(Document.project_id == project_id, Document.id.in_(document_ids))
        ).scalars()
    )
    summary_checks: list[dict[str, Any]] = []
    for document in documents:
        card = session.execute(
            select(PaperCard)
            .where(PaperCard.document_id == document.id, PaperCard.is_current.is_(True))
            .order_by(PaperCard.artifact_version.desc())
        ).scalars().first()
        claims = list(
            session.execute(
                select(Claim)
                .where(
                    Claim.document_id == document.id,
                    Claim.kind == "summary",
                    Claim.artifact_id == (card.id if card else ""),
                )
                .order_by(Claim.ordinal)
            ).scalars()
        )
        slots = {claim.slot for claim in claims}
        linked_ok = True
        for claim in claims:
            links = list(session.execute(select(EvidenceLink).where(EvidenceLink.claim_id == claim.id)).scalars())
            if not links:
                if (
                    claim.statement_type not in ("not_reported", "not_reported_conflict", "unverified")
                    and claim.status == "ok"
                ):
                    linked_ok = False
                    break
                continue
            for link in links:
                evidence = session.get(Evidence, link.evidence_id)
                if evidence is None or evidence.state != "active" or evidence.document_id != document.id:
                    linked_ok = False
                    break
            if not linked_ok:
                break
        status_ok = all(claim.status in ("ok", "not_reported", "needs_review") for claim in claims)
        needs_review_claims = sum(1 for claim in claims if claim.status == "needs_review")
        summary_checks.append(
            {
                "document_id": document.id,
                "paper_no": document.paper_no,
                "claims": len(claims),
                "slots_ok": slots == set(SUMMARY_SLOTS),
                "links_ok": linked_ok,
                "status_ok": status_ok,
                "needs_review_claims": needs_review_claims,
                "ok": len(claims) == 5 and slots == set(SUMMARY_SLOTS) and linked_ok and status_ok,
            }
        )
    summaries_ok = all(check["ok"] for check in summary_checks) and len(summary_checks) == len(documents)

    matrix = session.execute(
        select(Matrix).where(Matrix.project_id == project_id, Matrix.is_current.is_(True))
    ).scalars().first()
    matrix_ok = False
    cell_count = 0
    if matrix is not None:
        cells = list(session.execute(select(MatrixCell).where(MatrixCell.matrix_id == matrix.id)).scalars())
        cell_count = len(cells)
        combos = {(cell.document_id, cell.dimension_key) for cell in cells}
        matrix_ok = matrix.status == "complete" and len(combos) == len(documents) * len(dimension_keys) and all(
            (document.id, dimension) in combos for document in documents for dimension in dimension_keys
        )

    genuine = 0
    groups = []
    if matrix is not None:
        groups = list(session.execute(select(DifferenceGroup).where(DifferenceGroup.matrix_id == matrix.id)).scalars())
    for group in groups:
        if group.relation not in {"genuine_difference", "conflict"}:
            continue
        sides = list(session.execute(select(DifferenceSide).where(DifferenceSide.group_id == group.id)).scalars())
        if len({side.document_id for side in sides}) < 2:
            continue
        usable = True
        for side in sides:
            if not side.evidence_ids_json:
                usable = False
                break
            for evidence_id in side.evidence_ids_json:
                evidence = session.get(Evidence, evidence_id)
                if evidence is None or evidence.state != "active" or evidence.document_id != side.document_id:
                    usable = False
                    break
            if not usable:
                break
        if usable:
            genuine += 1

    needs_matrix = len(documents) >= 2
    structure_ok = summaries_ok and (not needs_matrix or matrix_ok)
    acceptance_ok = genuine >= required_genuine
    needs_review_count = sum(int(check.get("needs_review_claims") or 0) for check in summary_checks)
    return {
        "documents": len(documents),
        "summaries": summary_checks,
        "summaries_ok": summaries_ok,
        "needs_review_count": needs_review_count,
        "matrix_id": matrix.id if matrix else None,
        "matrix_status": matrix.status if matrix else None,
        "matrix_cells": cell_count,
        "matrix_complete": matrix_ok,
        "genuine_difference_groups": genuine,
        "required_genuine_differences": required_genuine,
        "required_genuine_differences_source": "task acceptance option" if required_genuine else "not required",
        "acceptance_requirement_met": acceptance_ok,
        "structure_ok": structure_ok,
        "requires_matrix": needs_matrix,
        "verified": structure_ok and acceptance_ok,
        "dimensions": len(dimension_keys),
    }
