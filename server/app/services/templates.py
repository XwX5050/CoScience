"""Extraction templates: validation, hashing, resolution and versioning.

A template is an ordered list of fields ``{key, label, source, depends_on}``.
Templates are immutable rows: editing any version creates a new version row so
historical matrices keep reading their own snapshot. The full content hash (not
the version number) drives artifact validity, and per-field hashes drive
field-level partial invalidation.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..errors import CoScienceError
from ..ids import new_id
from ..models import Artifact, Matrix, MatrixCell, Project, Revision, Template

SOURCES = ("body", "table", "figure_caption")
# Extraction semantics version: bumped when the way template fields select and
# validate evidence by source changes. Cards generated before a version may
# hold values that were never source-validated; they must be re-extracted
# (explicitly, by the user) instead of being reused via an unchanged field hash.
EXTRACTION_SEMANTICS_VERSION = "2"
SOURCE_LABELS = {"body": "正文", "table": "表格", "figure_caption": "图注"}
KEY_PATTERN = re.compile(r"^[a-z][a-z0-9_]{1,39}$")
MAX_FIELDS = 24
MAX_LABEL_CHARS = 60

DEFAULT_TEMPLATE_FIELDS: list[dict[str, Any]] = [
    {"key": "research_question", "label": "研究问题", "source": "body", "depends_on": []},
    {"key": "core_claim", "label": "核心论点", "source": "body", "depends_on": []},
    {"key": "theory_method", "label": "理论与方法", "source": "body", "depends_on": []},
    {"key": "sample_data", "label": "样本与数据", "source": "body", "depends_on": []},
    {"key": "key_evidence", "label": "关键证据", "source": "body", "depends_on": []},
    {"key": "main_conclusion", "label": "主要结论", "source": "body", "depends_on": []},
    {"key": "applicability", "label": "适用边界", "source": "body", "depends_on": []},
    {"key": "limitation", "label": "局限", "source": "body", "depends_on": []},
]

DEFAULT_TEMPLATE_NAME = "默认精读模板"
# Template content feeds PaperCards and the Matrix built from them. Materials
# and reports are keyed by research profile, documents, evidence content and
# model, never by PaperCards or the template hash, so they must not claim to
# depend on this artifact.
DEFAULT_TEMPLATE_DEPENDS_ON = {"matrix": ["paper_card"]}


def template_depends_on() -> dict[str, list[str]]:
    """The real prerequisites of a template, independent of row age.

    Legacy rows may still store ``materials -> paper_card``; reads normalize to
    this map without rewriting the stored row.
    """
    return {key: list(value) for key, value in DEFAULT_TEMPLATE_DEPENDS_ON.items()}


def _default_fields() -> list[dict[str, Any]]:
    """A fresh, deeply independent copy of the built-in field list."""
    return [{**field, "depends_on": list(field.get("depends_on") or [])} for field in DEFAULT_TEMPLATE_FIELDS]


def build_default_template(project_id: str) -> Template:
    """The immutable v1 default row for a project.

    Project creation and the legacy ``resolve_template`` fallback both use this
    builder so the two rows always share one content hash. Fields are copied:
    a row must never alias the module-level default list.
    """
    return Template(
        id=new_id("tpl"),
        project_id=project_id,
        name=DEFAULT_TEMPLATE_NAME,
        version=1,
        fields_json=_default_fields(),
        depends_on_json={key: list(value) for key, value in DEFAULT_TEMPLATE_DEPENDS_ON.items()},
        is_active=True,
    )


def _reject(message: str) -> None:
    raise CoScienceError("VALIDATION_FAILED", message=message)


def normalize_fields(raw: Any) -> list[dict[str, Any]]:
    """Validate and normalize a template field list (order is the column order)."""
    if not isinstance(raw, list) or not raw:
        _reject("模板至少需要一个字段。")
    if len(raw) > MAX_FIELDS:
        _reject(f"模板字段数量最多 {MAX_FIELDS} 个。")
    seen: set[str] = set()
    fields: list[dict[str, Any]] = []
    for index, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            _reject(f"第 {index} 个字段不是对象。")
        key = str(item.get("key") or "").strip()
        if not KEY_PATTERN.match(key):
            _reject(f"第 {index} 个字段 key 非法：{key!r}（仅小写字母、数字、下划线，以字母开头）。")
        if key in seen:
            _reject(f"字段 key 重复：{key}。")
        seen.add(key)
        label = str(item.get("label") or "").strip()
        if not label or len(label) > MAX_LABEL_CHARS:
            _reject(f"字段 {key} 的 label 不能为空且不超过 {MAX_LABEL_CHARS} 字。")
        source = item.get("source") or "body"
        if source not in SOURCES:
            _reject(f"字段 {key} 的 source 仅限正文/表格/图注（body/table/figure_caption）。")
        depends_on = item.get("depends_on") or []
        if not isinstance(depends_on, list):
            _reject(f"字段 {key} 的 depends_on 必须是数组。")
        depends_on = sorted({str(dep).strip() for dep in depends_on if str(dep).strip()})
        fields.append({"key": key, "label": label, "source": source, "depends_on": depends_on})
    keys = {field["key"] for field in fields}
    for field in fields:
        for dep in field["depends_on"]:
            if dep not in keys:
                _reject(f"字段 {field['key']} 的 depends_on 引用了不存在的字段：{dep}。")
            if dep == field["key"]:
                _reject(f"字段 {field['key']} 的 depends_on 不能引用自身。")
    _ensure_acyclic(fields)
    return fields


def _ensure_acyclic(fields: list[dict[str, Any]]) -> None:
    graph = {field["key"]: set(field["depends_on"]) for field in fields}
    visiting: set[str] = set()
    done: set[str] = set()

    def visit(node: str, trail: list[str]) -> None:
        if node in done:
            return
        if node in visiting:
            cycle = trail[trail.index(node):] + [node]
            _reject(f"模板字段依赖成环：{' -> '.join(cycle)}。")
        visiting.add(node)
        for dep in sorted(graph.get(node, set())):
            visit(dep, [*trail, node])
        visiting.discard(node)
        done.add(node)

    for key in sorted(graph):
        visit(key, [])


def field_hash(field: dict[str, Any]) -> str:
    canonical = {
        "key": field["key"],
        "label": field["label"],
        "source": field.get("source", "body"),
        "depends_on": sorted(field.get("depends_on") or []),
    }
    return hashlib.sha256(json.dumps(canonical, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def content_hash(fields: list[dict[str, Any]]) -> str:
    return hashlib.sha256("\x1f".join(field_hash(field) for field in fields).encode()).hexdigest()


def template_fields(template: Template | None) -> list[dict[str, Any]]:
    """Normalized fields of a stored template row (its own snapshot).

    Only an actually empty legacy value falls back to the built-in eight
    columns, and that fallback is a fresh deep copy. A non-empty but invalid
    snapshot is corrupt input: it must fail visibly instead of silently
    displaying (or extracting) a template the row never contained.
    """
    if template is None or not template.fields_json:
        return _default_fields()
    try:
        return normalize_fields(template.fields_json)
    except CoScienceError as error:
        raise CoScienceError(
            "VALIDATION_FAILED",
            message=f"模板 {template.id} 的字段定义不合法：{error.message}",
            scope={"template_id": template.id},
            detail={"reason": error.message},
        ) from error


def get_template(session: Session, template_id: str) -> Template:
    template = session.get(Template, template_id)
    if template is None:
        raise CoScienceError("NOT_FOUND", scope={"template_id": template_id})
    return template


def resolve_template(session: Session, project_id: str, template_id: str | None = None) -> Template:
    """The template driving generation: the requested row or the project default."""
    if template_id:
        template = session.get(Template, template_id)
        if template is None or template.project_id != project_id:
            raise CoScienceError(
                "VALIDATION_FAILED",
                message="模板不存在或不属于当前项目。",
                scope={"template_id": template_id, "project_id": project_id},
            )
        return template
    template = (
        session.execute(
            select(Template)
            .where(Template.project_id == project_id, Template.is_active.is_(True))
            .order_by(Template.created_at.desc(), Template.version.desc())
        )
        .scalars()
        .first()
    )
    if template is not None:
        return template
    project = session.get(Project, project_id)
    if project is None:
        raise CoScienceError("NOT_FOUND", scope={"project_id": project_id})
    template = build_default_template(project_id)
    session.add(template)
    session.flush()
    return template


def _template_payload(template: Template) -> dict[str, Any]:
    return {
        "id": template.id,
        "name": template.name,
        "version": template.version,
        "fields": template_fields(template),
        "depends_on": template.depends_on_json,
        "content_hash": content_hash(template_fields(template)),
    }


def create_template(session: Session, project_id: str, *, name: str, fields: Any) -> Template:
    from .projects import get_project

    get_project(session, project_id)
    normalized = normalize_fields(fields)
    template = Template(
        id=new_id("tpl"),
        project_id=project_id,
        name=str(name or "自定义模板").strip()[:60] or "自定义模板",
        version=1,
        fields_json=normalized,
        depends_on_json={key: list(value) for key, value in DEFAULT_TEMPLATE_DEPENDS_ON.items()},
        is_active=True,
    )
    session.add(template)
    session.flush()
    return template


def _template_components(session: Session, rows: list[Template]) -> list[set[str]]:
    """Connected components of the Revision ``previous_json.id`` lineage."""
    known_ids = {row.id for row in rows}
    adjacency: dict[str, set[str]] = {}
    revisions = session.execute(
        select(Revision).where(
            Revision.project_id == rows[0].project_id,
            Revision.entity_type == "template",
        )
    ).scalars()
    for revision in revisions:
        previous = revision.previous_json if isinstance(revision.previous_json, dict) else {}
        previous_id = str(previous.get("id") or "")
        if previous_id in known_ids and revision.entity_id in known_ids:
            adjacency.setdefault(revision.entity_id, set()).add(previous_id)
            adjacency.setdefault(previous_id, set()).add(revision.entity_id)
    components: list[set[str]] = []
    seen: set[str] = set()
    for row in rows:
        if row.id in seen:
            continue
        component: set[str] = set()
        pending = [row.id]
        while pending:
            current = pending.pop()
            if current in component:
                continue
            component.add(current)
            seen.add(current)
            pending.extend(adjacency.get(current, ()))
        components.append(component)
    return components


def _template_chain(session: Session, template: Template) -> list[Template]:
    """Rows forming the version chain ``template`` belongs to.

    The table has no ``family_id``. A patch revision records the exact row a
    version branched from (``previous_json.id`` -> ``entity_id``), so lineage
    forms connected components. The patched row's component is the chain.

    Legacy rows written before provenance existed are recognised by shape:
    a same-name component with no version-1 root is an orphan fragment of the
    same chain and is absorbed *as a whole* (including rows patched from the
    orphan afterwards). A component that contains any version-1 row is a
    separate, independently created template and is never absorbed, even when
    the names collide.
    """
    rows = list(session.execute(select(Template).where(Template.project_id == template.project_id)).scalars())
    by_id = {row.id: row for row in rows}
    components = _template_components(session, rows)
    chain_ids = next(component for component in components if template.id in component)
    for component in components:
        if component & chain_ids:
            continue
        members = [by_id[row_id] for row_id in component]
        if any(row.version <= 1 for row in members):
            continue
        if not any(row.name == template.name for row in members):
            continue
        chain_ids |= component
    return [row for row in rows if row.id in chain_ids]


def _field_diff(previous_fields: list[dict[str, Any]], fields: list[dict[str, Any]]) -> dict[str, Any]:
    previous_keys = [field["key"] for field in previous_fields]
    current_keys = [field["key"] for field in fields]
    previous_by_key = {field["key"]: field for field in previous_fields}
    current_by_key = {field["key"]: field for field in fields}
    added = [key for key in current_keys if key not in previous_by_key]
    removed = [key for key in previous_keys if key not in current_by_key]
    modified = [
        field["key"]
        for field in fields
        if field["key"] in previous_by_key and field_hash(field) != field_hash(previous_by_key[field["key"]])
    ]
    reordered = [key for key in current_keys if key in previous_by_key] != [
        key for key in previous_keys if key in current_by_key
    ]
    return {"added": added, "removed": removed, "modified": modified, "reordered": reordered}


def _invalidate_template_downstream(
    session: Session,
    *,
    project_id: str,
    chain_ids: set[str],
    changed_dimensions: set[str],
) -> None:
    """Stale the matrix built from this template chain and demote verification.

    PaperCards are deliberately left current: their unchanged fields are the
    carry-over source for the next card run. Cells of changed columns lose a
    stale ``verified`` flag, while untouched columns keep their human review.
    """
    matrix = (
        session.execute(
            select(Matrix)
            .where(Matrix.project_id == project_id, Matrix.is_current.is_(True))
            .order_by(Matrix.artifact_version.desc(), Matrix.created_at.desc())
        )
        .scalars()
        .first()
    )
    if matrix is not None and matrix.template_id is not None and matrix.template_id not in chain_ids:
        return
    if matrix is not None:
        # ``stale`` is eligible for local cell carry-over, so never promote a
        # partial/draft product into it: those statuses must stay non-reusable.
        if matrix.status in ("complete", "stale"):
            matrix.status = "stale"
        if changed_dimensions:
            session.execute(
                MatrixCell.__table__.update()
                .where(
                    MatrixCell.matrix_id == matrix.id,
                    MatrixCell.dimension_key.in_(sorted(changed_dimensions)),
                    MatrixCell.review_state == "verified",
                )
                .values(review_state="unreviewed")
            )
    session.execute(
        Artifact.__table__.update()
        .where(
            Artifact.project_id == project_id,
            Artifact.kind == "verify",
            Artifact.is_current.is_(True),
        )
        .values(is_current=False)
    )


def patch_template(session: Session, template_id: str, *, name: str | None = None, fields: Any = None) -> dict[str, Any]:
    """Create the next immutable version row from any version of the chain.

    Editing a superseded version stays supported: the new row takes the chain
    maximum plus one (never ``template.version + 1``, which would duplicate a
    version), every other active row in the chain is deactivated, and the
    reported changes plus the Revision snapshot stay relative to the row the
    caller actually patched. No model calls are consumed here.

    A patch that really changes the template content (compared with the
    currently active row being replaced, not merely with the old row the caller
    edited) marks the associated current matrix stale and demotes verification.
    A content-identical patch does not invalidate anything.
    """
    template = get_template(session, template_id)
    current_fields = template_fields(template)
    next_fields = normalize_fields(fields) if fields is not None else current_fields
    next_name = (str(name).strip()[:60] if name is not None else template.name) or template.name
    previous = _template_payload(template)

    chain = _template_chain(session, template)
    chain_ids = {row.id for row in chain}
    active_rows = [row for row in chain if row.is_active]
    reference = max(active_rows, key=lambda row: row.version) if active_rows else template
    reference_fields: list[dict[str, Any]] | None
    try:
        reference_fields = template_fields(reference)
    except CoScienceError:
        reference_fields = None
    content_changed = reference_fields is None or content_hash(reference_fields) != content_hash(next_fields)
    invalidation_diff = (
        _field_diff(reference_fields, next_fields) if content_changed and reference_fields is not None else {}
    )

    next_version = max(row.version for row in chain) + 1
    for row in chain:
        if row.is_active:
            row.is_active = False
    new_version = Template(
        id=new_id("tpl"),
        project_id=template.project_id,
        name=next_name,
        version=next_version,
        fields_json=next_fields,
        depends_on_json=template_depends_on(),
        is_active=True,
    )
    session.add(new_version)
    session.flush()
    session.add(
        Revision(
            id=new_id("rev"),
            project_id=template.project_id,
            entity_type="template",
            entity_id=new_version.id,
            actor="user",
            previous_json=previous,
            next_json=_template_payload(new_version),
            reason="创建新模板版本",
        )
    )
    if content_changed:
        changed_dimensions = set(invalidation_diff.get("added", [])) | set(invalidation_diff.get("removed", [])) | set(
            invalidation_diff.get("modified", [])
        )
        _invalidate_template_downstream(
            session,
            project_id=template.project_id,
            chain_ids=chain_ids,
            changed_dimensions=changed_dimensions,
        )
    return _patch_response(new_version, previous, invalidated=content_changed)


def _patch_response(template: Template, previous: dict[str, Any], *, invalidated: bool) -> dict[str, Any]:
    from .validity import impact_preview

    fields = template_fields(template)
    diff = _field_diff(previous["fields"], fields)
    changed = bool(diff["added"] or diff["removed"] or diff["modified"] or diff["reordered"])
    return {
        "id": template.id,
        "name": template.name,
        "version": template.version,
        "fields": fields,
        "content_hash": content_hash(fields),
        "previous_content_hash": previous["content_hash"],
        "changed": changed,
        "affected": {"added": diff["added"], "removed": diff["removed"], "modified": diff["modified"]},
        "reordered": diff["reordered"],
        "impact": impact_preview({"template_hash"} if invalidated else set()),
    }
