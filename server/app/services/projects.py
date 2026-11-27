"""Project lifecycle, research profile versioning and bootstrap snapshot."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..errors import CoScienceError
from ..ids import new_id
from ..models import (
    Artifact,
    Conversation,
    Document,
    Matrix,
    Message,
    PaperCard,
    Project,
    ResearchProfile,
    Task,
    Template,
)
from ..parsing.pdf import PARSER_VERSION
from .datetimes import isoformat_utc, now_iso_utc
from .templates import build_default_template
from .validity import impact_preview, research_profile_hash

_PROFILE_FIELDS = ("research_direction", "research_question", "purpose")
_PROJECT_FIELDS = ("name", *_PROFILE_FIELDS)
_FIELD_LABELS = {
    "name": "项目名称",
    "research_direction": "研究方向",
    "research_question": "研究问题",
    "purpose": "研究目的",
}


def _clean_text(value: Any, *, field: str, required: bool = False) -> str:
    if value is None and not required:
        return ""
    if not isinstance(value, str):
        raise CoScienceError("VALIDATION_FAILED", message=f"{_FIELD_LABELS[field]}必须是字符串。")
    text = value.strip()
    if required and not text:
        raise CoScienceError("VALIDATION_FAILED", message=f"{_FIELD_LABELS[field]}不能为空。")
    return text


def _add_research_profile(session: Session, project: Project, *, version: int) -> ResearchProfile:
    profile = ResearchProfile(
        id=new_id("rp"),
        project_id=project.id,
        direction_hash=research_profile_hash(project.research_direction, project.research_question, project.purpose),
        question=project.research_question,
        purpose=project.purpose,
        version=version,
        is_current=True,
    )
    session.add(profile)
    return profile


def _add_default_template(session: Session, project_id: str) -> Template:
    template = build_default_template(project_id)
    session.add(template)
    return template


def create_project(
    session: Session,
    *,
    name: str,
    research_direction: str = "",
    research_question: str = "",
    purpose: str = "",
) -> Project:
    project = Project(
        id=new_id("prj"),
        name=_clean_text(name, field="name", required=True),
        research_direction=_clean_text(research_direction, field="research_direction"),
        research_question=_clean_text(research_question, field="research_question"),
        purpose=_clean_text(purpose, field="purpose"),
        schema_version=1,
    )
    session.add(project)
    session.flush()
    _add_research_profile(session, project, version=1)
    _add_default_template(session, project.id)
    return project


def get_project(session: Session, project_id: str) -> Project:
    project = session.get(Project, project_id)
    if project is None or project.deleted_at is not None:
        raise CoScienceError("NOT_FOUND", message="项目不存在或已被删除。", scope={"project_id": project_id})
    return project


def list_projects(session: Session) -> list[Project]:
    return list(
        session.execute(select(Project).where(Project.deleted_at.is_(None)).order_by(Project.updated_at.desc())).scalars()
    )


def update_project(session: Session, project_id: str, changes: dict[str, Any]) -> dict[str, Any]:
    project = get_project(session, project_id)
    if not isinstance(changes, dict):
        raise CoScienceError("VALIDATION_FAILED", message="项目修改必须是对象。")
    normalized: dict[str, str] = {}
    for field in _PROJECT_FIELDS:
        if field not in changes:
            continue
        value = changes[field]
        if value is None and field != "name":
            continue
        normalized[field] = _clean_text(value, field=field, required=field == "name")
    changed_fields = {
        key: value
        for key, value in normalized.items()
        if (getattr(project, key) or "").strip() != value
    }
    if not changed_fields:
        return {"project_id": project.id, "changed": [], "impact": impact_preview(set())}

    previous = {key: getattr(project, key) for key in changed_fields}
    for key, value in changed_fields.items():
        setattr(project, key, value)

    changed_keys: set[str] = set()
    if set(_PROFILE_FIELDS) & set(changed_fields):
        changed_keys.add("profile_hash")
        current = session.execute(
            select(ResearchProfile).where(ResearchProfile.project_id == project.id, ResearchProfile.is_current.is_(True))
        ).scalars().first()
        if current:
            current.is_current = False
            next_version = current.version + 1
        else:
            next_version = 1
        _add_research_profile(session, project, version=next_version)
    if "name" in changed_fields:
        changed_keys.add("name")

    invalidated_cards = 0
    if "profile_hash" in changed_keys:
        # Focus changes invalidate AI products but never parsed text or user data.
        invalidated_cards = session.execute(
            PaperCard.__table__.update()
            .where(PaperCard.project_id == project.id, PaperCard.is_current.is_(True))
            .values(is_current=False)
        ).rowcount or 0
        session.execute(
            Matrix.__table__.update()
            .where(Matrix.project_id == project.id, Matrix.is_current.is_(True))
            .values(is_current=False, status="stale")
        )
        session.execute(
            Artifact.__table__.update()
            .where(
                Artifact.project_id == project.id,
                Artifact.kind.in_(["materials", "verify"]),
                Artifact.is_current.is_(True),
            )
            .values(is_current=False)
        )

    return {
        "project_id": project.id,
        "changed": sorted(changed_fields),
        "previous": previous,
        "invalidated_cards": invalidated_cards,
        "impact": impact_preview(changed_keys),
    }


def bootstrap(session: Session, mode: str, live_configured: bool) -> dict[str, Any]:
    recent_project = session.execute(
        select(Project).where(Project.deleted_at.is_(None)).order_by(Project.updated_at.desc()).limit(1)
    ).scalars().first()
    recent_conversation = session.execute(
        select(Conversation).order_by(Conversation.updated_at.desc()).limit(1)
    ).scalars().first()
    unfinished = session.execute(
        select(Task).where(Task.state.in_(["pending", "running", "interrupted", "paused"])).order_by(Task.created_at.desc()).limit(5)
    ).scalars().all()
    documents = []
    if recent_project:
        documents = list(
            session.execute(
                select(Document)
                .where(Document.project_id == recent_project.id, Document.deleted_at.is_(None))
                .order_by(Document.paper_no)
                .limit(6)
            ).scalars()
        )
    last_message = None
    if recent_conversation:
        last_message = session.execute(
            select(Message).where(Message.conversation_id == recent_conversation.id).order_by(Message.seq.desc()).limit(1)
        ).scalars().first()

    return {
        "model_mode": mode,
        "live_configured": live_configured,
        "parser_version": PARSER_VERSION,
        "recent_project": _bootstrap_project_payload(recent_project) if recent_project else None,
        "recent_conversation": (
            {"id": recent_conversation.id, "title": recent_conversation.title, "project_id": recent_conversation.project_id}
            if recent_conversation
            else None
        ),
        "last_message_preview": _message_preview(last_message),
        "unfinished_tasks": [
            {"id": t.id, "kind": t.kind, "state": t.state, "project_id": t.project_id, "units_completed": t.units_completed, "units_total": t.units_total}
            for t in unfinished
        ],
        "recent_documents": [
            {"id": d.id, "paper_no": d.paper_no, "title": d.title, "status": d.status} for d in documents
        ],
        "server_time": now_iso_utc(),
    }


def project_payload(project: Project) -> dict[str, Any]:
    """API shape for a project row; timestamps always carry an explicit UTC ``Z``."""
    return {
        "id": project.id,
        "name": project.name,
        "research_direction": project.research_direction,
        "research_question": project.research_question,
        "purpose": project.purpose,
        "status": project.status,
        "schema_version": project.schema_version,
        "created_at": isoformat_utc(project.created_at),
        "updated_at": isoformat_utc(project.updated_at),
    }


def _message_preview(message: Message | None) -> str | None:
    """Bounded text preview without assuming legacy content_json is a dict."""
    if message is None:
        return None
    content = message.content_json if isinstance(message.content_json, dict) else {}
    text = content.get("text")
    return str(text)[:120] if text is not None else ""


def _bootstrap_project_payload(project: Project) -> dict[str, Any]:
    return {
        "id": project.id,
        "name": project.name,
        "research_direction": project.research_direction,
        "research_question": project.research_question,
        "purpose": project.purpose,
        "status": project.status,
        "created_at": isoformat_utc(project.created_at),
    }
