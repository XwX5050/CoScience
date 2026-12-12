"""Validity keys and invalidation impact (design doc §7.4)."""

from __future__ import annotations

import hashlib
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Project, ResearchProfile

# Bumped when card/matrix reasoning logic changes without a prompt or schema
# change. Together with EXTRACTION_SEMANTICS_VERSION this makes the stage
# fingerprint explicit instead of relying on an old artefact's own hash.
# Version 2 is the grouped contract rollout: pre-grouping cards and matrices are
# readable but are never reused by the new pipeline.
STAGE_LOGIC_VERSIONS = {"paper_card": "2", "matrix": "2"}


def sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def research_profile_hash(direction: str, question: str, purpose: str) -> str:
    return sha256("\x1f".join([direction.strip(), question.strip(), purpose.strip()]))


def compute_validity_key(
    *,
    file_hash: str,
    parser_version: str,
    prompt_hash: str,
    model_id: str,
    profile_hash: str,
    template_hash: str,
    stage_params: dict[str, Any],
) -> str:
    """Artifact validity. ``template_hash`` is the FULL template content hash
    (field key/label/order/source/depends_on), never just a version number."""
    parts = [
        file_hash,
        parser_version,
        prompt_hash,
        model_id,
        profile_hash,
        template_hash,
        repr(sorted(stage_params.items())),
    ]
    return sha256("\x1e".join(parts))


def stage_fingerprint(stage: str) -> str:
    """Fingerprint of the CURRENT stage contract, never of an old artefact.

    Both generation and task reuse compute this from the system prompt and
    response schema that are installed right now, plus explicit extraction and
    stage logic versions. An old card's stored ``prompt_hash`` is provenance
    only; hashing it again would make staleness self-consistent.
    """
    from ..ai.contracts import contract_hash
    from .templates import EXTRACTION_SEMANTICS_VERSION

    if stage not in STAGE_LOGIC_VERSIONS:
        raise ValueError(f"unknown validity stage: {stage}")
    return sha256(
        "\x1f".join(
            [stage, contract_hash(stage), EXTRACTION_SEMANTICS_VERSION, STAGE_LOGIC_VERSIONS[stage]]
        )
    )


def request_model_id(settings: Any, *, fallback: str = "") -> str:
    """Model identity for validity: the configured request model.

    Suppliers may answer with a dated or served model id (for example
    ``gpt-4o-2024-08-06`` for a ``gpt-4o`` request). That response value is
    stored as provenance on the artefact and must not split the cache.
    """
    return str(getattr(settings, "llm_model", "") or fallback)


class _RequestModel:
    """Minimal settings view for a resolved request model id."""

    __slots__ = ("llm_model",)

    def __init__(self, llm_model: str) -> None:
        self.llm_model = llm_model


def card_validity_key(
    *,
    file_hash: str,
    parser_version: str,
    model_id: str,
    profile_hash: str,
    template_hash: str,
) -> str:
    """Validity key shared by card generation and card reuse checks."""
    return current_validity_key(
        _RequestModel(model_id),
        file_hash=file_hash,
        parser_version=parser_version,
        prompt_hash=stage_fingerprint("paper_card"),
        profile_hash=profile_hash,
        template_hash=template_hash,
        stage_params={"stage": "paper_card"},
    )


def matrix_validity_key(
    *,
    parser_version: str,
    model_id: str,
    profile_hash: str,
    template_hash: str,
    document_ids: list[str] | set[str],
    card_versions: dict[str, int],
) -> str:
    """Validity key shared by matrix generation and matrix reuse checks."""
    return current_validity_key(
        _RequestModel(model_id),
        parser_version=parser_version,
        prompt_hash=stage_fingerprint("matrix"),
        profile_hash=profile_hash,
        template_hash=template_hash,
        stage_params={
            "stage": "matrix",
            "documents": sorted(set(document_ids)),
            "cards": sorted(card_versions.items()),
        },
    )


def current_profile_hash(session: Session, project_id: str) -> str:
    """Profile hash used for validity checks: the current profile row, else the
    project's live research fields (projects created by legacy paths)."""
    profile = session.execute(
        select(ResearchProfile).where(ResearchProfile.project_id == project_id, ResearchProfile.is_current.is_(True))
    ).scalars().first()
    if profile:
        return profile.direction_hash
    project = session.get(Project, project_id)
    if project is None:
        return ""
    return research_profile_hash(project.research_direction, project.research_question, project.purpose)


def current_validity_key(
    settings: Any,
    *,
    prompt_hash: str,
    profile_hash: str,
    template_hash: str,
    stage_params: dict[str, Any],
    file_hash: str = "",
    parser_version: str = "",
) -> str:
    """Shared validity formula for reuse checks.

    The model is the CURRENT configured request model, never the model stored
    on the old artifact (that made staleness self-consistent). Card/matrix
    builders resolve the request model first and delegate here, so their keys
    and direct runtime-settings callers cannot drift apart.
    """
    return compute_validity_key(
        file_hash=file_hash,
        parser_version=parser_version,
        prompt_hash=prompt_hash,
        model_id=settings.llm_model,
        profile_hash=profile_hash,
        template_hash=template_hash,
        stage_params=stage_params,
    )


ARTIFACT_DEPENDENCIES = {
    "parse": {"file_hash", "parser_version"},
    "paper_card": {"file_hash", "parser_version", "prompt_hash", "model_id", "profile_hash", "template_hash"},
    "summary": {"file_hash", "parser_version", "prompt_hash", "model_id", "profile_hash", "template_hash"},
    "matrix": {"parser_version", "prompt_hash", "model_id", "profile_hash", "template_hash"},
    "materials": {"prompt_hash", "model_id", "profile_hash"},
    "report": {"prompt_hash", "model_id"},
    # Verification is deterministic over the current cards/matrix; profile or
    # template edits are the explicit paths that demote it.
    "verify": {"profile_hash", "template_hash"},
}


def impact_preview(changed: set[str]) -> dict[str, Any]:
    """Which artifacts a change makes stale. Parse output is never invalidated by
    research-direction/template/model changes.

    ``invalidated`` means "must be regenerated/demoted", not "deleted": historical
    rows, PaperCards kept for field carry-over and all user data remain readable.
    """
    invalidated = sorted(
        kind for kind, deps in ARTIFACT_DEPENDENCIES.items() if deps & changed
    )
    preserved = sorted(set(ARTIFACT_DEPENDENCIES) - set(invalidated))
    return {
        "invalidated": invalidated,
        "preserved": preserved,
        "user_data_preserved": ["annotations", "notes", "questions", "revisions", "reading_progress"],
    }
