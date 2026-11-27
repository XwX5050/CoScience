"""Session helpers shared by paper-card and matrix generation.

These helpers must stay behaviour-identical: paper cards and matrices both
resolve the current card, the research-profile hash and source-matched
evidence through them.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Block, Evidence, PaperCard
from .validity import current_profile_hash


def current_card(session: Session, document_id: str) -> PaperCard | None:
    return (
        session.execute(
            select(PaperCard)
            .where(PaperCard.document_id == document_id, PaperCard.is_current.is_(True))
            .order_by(PaperCard.artifact_version.desc())
        )
        .scalars()
        .first()
    )


def project_profile_hash(session: Session, project_id: str) -> str:
    """Profile identity shared by generation and task reuse.

    Delegates to :func:`app.services.validity.current_profile_hash` so a legacy
    project without a ``ResearchProfile`` row falls back to its live research
    fields in both paths instead of hashing one side as an empty string.
    """
    return current_profile_hash(session, project_id)


def source_kind_for(source: str) -> str:
    """Template source -> block kind. body maps to ordinary text blocks."""
    return {"body": "text", "table": "table", "figure_caption": "figure_caption"}.get(source, "text")


def evidence_with_kinds(
    session: Session, project_id: str, document_id: str
) -> list[tuple[Evidence, str]]:
    """Active evidence of the document joined with its block kind."""
    rows = session.execute(
        select(Evidence, Block).join(Block, Evidence.block_id == Block.id).where(Evidence.project_id == project_id, Evidence.document_id == document_id, Evidence.state == "active")
    ).all()
    return [(evidence, block.kind or "text") for evidence, block in rows]
