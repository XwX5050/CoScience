"""Research-oriented extraction and user-requested deep-read reports.

This module is the compatibility entry point. Cache identity, artifact storage
and the two generators live in ``services.materials_reports``; the public
functions, constants and private helper aliases below keep their old import
paths. The generation entry points accept the new optional run identity,
deadline and cancellation keywords and forward them to the generators.

Materials and on-demand reports share one persistence contract:
- identical VALID inputs reuse the same artifact (reused=true, no model call);
- the cache identity covers the research profile, the selected documents, the
  CURRENT evidence content/version, the model id and the generation logic;
- a missing or corrupt artifact is unavailable, while a permission or transient
  I/O failure is an explicit error and never a silent paid regeneration;
- a failed generation marks the Report failed with readable error_json and
  removes a final artifact file whose database commit rolled back;
- restore (GET) never calls the model and never reparses PDFs.
"""

from __future__ import annotations

import asyncio
import datetime as dt
from typing import Any

from sqlalchemy.orm import Session

from ..config import Settings
from ..db import Database
from ..llm.gateway import SYSTEM_PROMPT, ModelGateway
from .materials_reports import artifacts as _artifacts
from .materials_reports import identity as _identity
from .materials_reports import materials_generation as _materials_generation
from .materials_reports import report_generation as _report_generation

__all__ = [
    "MATERIALS_LOGIC_VERSION",
    "RELEVANCE_LEVELS",
    "REPORT_LOGIC_VERSION",
    "SYSTEM_PROMPT",
    "artifact_content",
    "current_materials",
    "current_report",
    "extract_materials",
    "generate_report",
]

MATERIALS_LOGIC_VERSION = _identity.MATERIALS_LOGIC_VERSION
# Relevance levels are an explicit enum; the textual reason stays free-form.
# Legacy material without a level is "unrated" (未评估) — never treated as low.
RELEVANCE_LEVELS = _identity.RELEVANCE_LEVELS
REPORT_LOGIC_VERSION = _identity.REPORT_LOGIC_VERSION

# Private aliases kept for callers that imported them from this module before
# the split; the implementations now live in materials_reports helpers.
_artifact_dir = _artifacts.artifact_dir
_write_artifact = _artifacts.write_artifact
_load_artifact_json = _artifacts.load_artifact_json
_demote_current = _artifacts.demote_current
# Shared read contract for export collection and materials/report restore:
# None only when the artifact is genuinely missing/corrupt; permission and
# transient I/O failures raise INTERNAL_ERROR and must not trigger regeneration.
artifact_content = _artifacts.artifact_content
_sha = _identity.sha
_materials_identity = _identity.materials_identity
_report_identity = _identity.report_identity


async def extract_materials(
    db: Database,
    gateway: ModelGateway,
    settings: Settings,
    *,
    project_id: str,
    direction: str | None = None,
    question: str | None = None,
    purpose: str | None = None,
    document_ids: list[str] | None = None,
    relevance: str | None = None,
    run_id: str | None = None,
    task_step_id: str | None = None,
    deadline_at: dt.datetime | None = None,
    cancel_event: asyncio.Event | None = None,
) -> dict[str, Any]:
    return await _materials_generation.extract_materials(
        db,
        gateway,
        settings,
        project_id=project_id,
        direction=direction,
        question=question,
        purpose=purpose,
        document_ids=document_ids,
        relevance=relevance,
        run_id=run_id,
        task_step_id=task_step_id,
        deadline_at=deadline_at,
        cancel_event=cancel_event,
    )


def current_materials(
    session: Session,
    project_id: str,
    *,
    direction: str | None = None,
    question: str | None = None,
    purpose: str | None = None,
    document_ids: list[str] | None = None,
    model_id: str = "",
) -> dict[str, Any]:
    return _materials_generation.current_materials(
        session,
        project_id,
        direction=direction,
        question=question,
        purpose=purpose,
        document_ids=document_ids,
        model_id=model_id,
    )


async def generate_report(
    db: Database,
    gateway: ModelGateway,
    settings: Settings,
    *,
    project_id: str,
    document_id: str,
    focus: str = "",
    run_id: str | None = None,
    task_step_id: str | None = None,
    deadline_at: dt.datetime | None = None,
    cancel_event: asyncio.Event | None = None,
) -> dict[str, Any]:
    return await _report_generation.generate_report(
        db,
        gateway,
        settings,
        project_id=project_id,
        document_id=document_id,
        focus=focus,
        run_id=run_id,
        task_step_id=task_step_id,
        deadline_at=deadline_at,
        cancel_event=cancel_event,
    )


def current_report(session: Session, document_id: str, focus: str = "", model_id: str = "") -> dict[str, Any]:
    return _report_generation.current_report(session, document_id, focus=focus, model_id=model_id)
