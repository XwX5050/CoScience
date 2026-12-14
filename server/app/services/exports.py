"""Export with pre-flight evidence checks, checksums and CSV injection defence.

Coverage: active documents (5-sentence summaries + evidence links), the current
matrix (dimensions/cells/difference groups with both sides), current materials
artifacts, ready on-demand reports, notes with links, questions with
question links, project conversations with ordered/branched messages and
message evidence links, body annotations, and a deduplicated evidence locator
table. Products of active documents keep their original
evidence references: a manually invalidated/superseded/out-of-scope reference
is reported by the pre-flight check (default 409) instead of being filtered
away. Merged/soft-deleted documents, products built before the latest parse
that actually superseded evidence, incomplete matrices and partial material
items are excluded read-side; product-, matrix-cell/group- and item-level
exclusions are listed as non-blocking ``warnings``/``omissions`` in the checks.

The implementation is split into ``export_collect`` (selection),
``export_checks`` (pre-flight) and ``export_format`` (JSON/CSV/Markdown); this
module keeps the public entry points and their historical import paths.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import pathlib
from typing import Any

from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from ..config import Settings
from ..errors import CoScienceError
from ..ids import new_id
from ..models import Export
from .export_checks import counts_for, evidence_check, evidence_check_data
from .export_collect import artifact_content, collect_export_data, matrix_dimensions
from .export_format import (
    CSV_HEADER,
    FORMULA_PREFIXES,
    csv_payload,
    json_payload,
    markdown_payload,
    safe_cell,
)
from .materials_reports.artifacts import _raise_storage_write_error, discard_artifact_file

EXPORT_DIRNAME = "exports"

# SQLite primary result codes that mean the database filesystem cannot be
# written right now: SQLITE_READONLY, SQLITE_IOERR and SQLITE_FULL.
_STORAGE_SQLITE_CODES = frozenset({8, 10, 13})
_STORAGE_SQLITE_MESSAGES = (
    "database or disk is full",
    "disk i/o error",
    "attempt to write a readonly database",
    "readonly database",
)

# Compatibility aliases for the private helpers that used to live here.
_collect = collect_export_data
_artifact_content = artifact_content
_matrix_dimensions = matrix_dimensions
_safe_cell = safe_cell
_json_payload = json_payload
_csv_payload = csv_payload
_markdown_payload = markdown_payload


def export_counts(session: Session, project_id: str) -> dict[str, int]:
    """Counts of the data the next export would include, without writing it."""
    return counts_for(collect_export_data(session, project_id))


__all__ = [
    "CSV_HEADER",
    "FORMULA_PREFIXES",
    "create_export",
    "evidence_check",
    "export_counts",
    "export_path",
]


def _export_location(settings: Settings, project_id: str) -> tuple[pathlib.Path, pathlib.Path]:
    """Return (configured write directory, canonical root) for a project's exports.

    Only the shared projects directory is resolved; the project and ``exports``
    components stay literal so a symlinked project or exports directory cannot
    retarget either the write location or the download containment check.
    """
    if not project_id or project_id in {".", ".."} or "/" in project_id or "\\" in project_id:
        raise CoScienceError("VALIDATION_FAILED", message="导出路径越界。")
    projects_root = settings.projects_dir.resolve()
    canonical_root = projects_root / project_id / EXPORT_DIRNAME
    if not canonical_root.is_relative_to(projects_root):
        raise CoScienceError("VALIDATION_FAILED", message="导出路径越界。")
    return settings.projects_dir / project_id / EXPORT_DIRNAME, canonical_root


def _export_write_error(exc: OSError, project_id: str) -> CoScienceError:
    """Classify a failed export write with the shared artifact storage rules.

    ``_raise_storage_write_error`` owns the ENOSPC/EACCES/PermissionError ->
    ``DISK_FULL`` decision; every other ``OSError`` becomes ``INTERNAL_ERROR``.
    The message is export-specific because the shared helper talks about
    analysis artifacts.
    """
    detail = {"errno": exc.errno, "error": type(exc).__name__}
    try:
        _raise_storage_write_error(exc)
    except CoScienceError:
        return CoScienceError(
            "DISK_FULL",
            message="磁盘空间不足或导出目录不可写，无法写入导出文件。",
            detail=detail,
            scope={"project_id": project_id},
        )
    return CoScienceError(
        "INTERNAL_ERROR",
        message="导出文件写入失败，请检查磁盘状态后重试。",
        detail=detail,
        scope={"project_id": project_id},
    )


def _is_storage_dbapi_error(exc: DBAPIError) -> bool:
    """Recognise real disk-full/read-only DBAPI failures, not every SQL error."""
    origin: BaseException | None = exc.orig
    seen: set[int] = set()
    while origin is not None and id(origin) not in seen:
        seen.add(id(origin))
        if isinstance(origin, OSError):
            try:
                _raise_storage_write_error(origin)
            except CoScienceError:
                return True
        code = getattr(origin, "sqlite_errorcode", None)
        if isinstance(code, int) and (code & 0xFF) in _STORAGE_SQLITE_CODES:
            return True
        name = getattr(origin, "sqlite_errorname", "")
        if isinstance(name, str) and (
            name == "SQLITE_FULL" or name.startswith("SQLITE_READONLY") or name.startswith("SQLITE_IOERR")
        ):
            return True
        if any(marker in str(origin).lower() for marker in _STORAGE_SQLITE_MESSAGES):
            return True
        origin = origin.__cause__
    return False


def _export_db_error(exc: DBAPIError, project_id: str) -> CoScienceError:
    """Map a failed export flush; non-storage database errors stay INTERNAL_ERROR."""
    origin = exc.orig
    detail: dict[str, Any] = {"message": str(origin or exc)[:200]}
    if origin is not None:
        detail["error"] = type(origin).__name__
        code = getattr(origin, "sqlite_errorcode", None)
        if isinstance(code, int):
            detail["sqlite_errorcode"] = code
    if _is_storage_dbapi_error(exc):
        return CoScienceError(
            "DISK_FULL",
            message="磁盘空间不足或导出目录不可写，无法写入导出记录。",
            detail=detail,
            scope={"project_id": project_id},
        )
    return CoScienceError(
        "INTERNAL_ERROR",
        message="导出记录写入失败，请稍后重试。",
        detail=detail,
        scope={"project_id": project_id},
    )


def create_export(
    db_settings: Settings, session: Session, project_id: str, kind: str, scope: dict[str, Any]
) -> dict[str, Any]:
    if kind not in {"markdown", "csv", "json"}:
        raise CoScienceError("VALIDATION_FAILED", message="导出格式仅支持 markdown/csv/json。")
    scope = scope or {}
    data = collect_export_data(session, project_id)
    check = evidence_check_data(data)
    if not check["ok"] and not scope.get("allow_unverified"):
        raise CoScienceError(
            "EVIDENCE_STALE",
            message="导出前检查发现失效或缺失引用，请重新解析或移除后再导出。",
            detail={"issues": check["issues"][:10]},
            scope={"project_id": project_id},
        )
    data["dimensions"] = matrix_dimensions(session, data["matrix"])
    provider_mode = scope.get("provider_mode") or db_settings.mode
    export_id = new_id("exp")
    out_dir, canonical_root = _export_location(db_settings, project_id)
    if out_dir.parent.is_symlink() or out_dir.is_symlink():
        raise CoScienceError("VALIDATION_FAILED", message="导出路径越界。")
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise _export_write_error(exc, project_id) from exc
    if out_dir.resolve() != canonical_root:
        raise CoScienceError("VALIDATION_FAILED", message="导出路径越界。")

    if kind == "json":
        payload = json_payload(data, check, provider_mode=provider_mode)
        content = json.dumps(payload, ensure_ascii=False, indent=2)
        filename = "coscience_export.json"
    elif kind == "csv":
        content = csv_payload(data)
        filename = "coscience_export.csv"
    else:
        content = markdown_payload(data)
        filename = "coscience_export.md"

    path = out_dir / f"{export_id}_{filename}"
    manifest_path = out_dir / f"{export_id}_manifest.json"
    encoded = content.encode("utf-8")
    try:
        try:
            path.write_bytes(encoded)
        except OSError as exc:
            raise _export_write_error(exc, project_id) from exc
        checksum = hashlib.sha256(encoded).hexdigest()
        manifest = {
            "export_id": export_id,
            "schema_version": 1,
            "project_id": project_id,
            "kind": kind,
            "provider_mode": provider_mode,
            "checksum": checksum,
            "checks": check,
            "created_at": dt.datetime.now(dt.UTC).isoformat().replace("+00:00", "Z"),
            "file": path.name,
        }
        try:
            manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError as exc:
            raise _export_write_error(exc, project_id) from exc
        row = Export(
            id=export_id,
            project_id=project_id,
            kind=kind,
            scope_json=scope,
            status="ready",
            manifest_path=str(manifest_path),
            content_path=str(path),
            checksum=checksum,
        )
        session.add(row)
        try:
            session.flush()
        except DBAPIError as exc:
            raise _export_db_error(exc, project_id) from exc
        except OSError as exc:
            raise _export_write_error(exc, project_id) from exc
    except BaseException:
        # An export file is only valid together with its Export row: a failed
        # manifest write or flush must not leave content/manifest orphans.
        discard_artifact_file(manifest_path)
        discard_artifact_file(path)
        raise
    return {
        "export_id": export_id,
        "kind": kind,
        "checksum": checksum,
        "content_path": str(path),
        "manifest_path": str(manifest_path),
        "checks": check,
    }


def export_path(session: Session, settings: Settings, export_id: str) -> tuple[pathlib.Path, str]:
    row = session.get(Export, export_id)
    if row is None or not row.content_path:
        raise CoScienceError("NOT_FOUND", scope={"export_id": export_id})
    _, root = _export_location(settings, row.project_id)
    path = pathlib.Path(row.content_path)
    resolved = path.resolve()
    if not resolved.is_relative_to(root):
        raise CoScienceError("VALIDATION_FAILED", message="导出路径越界。")
    return resolved, row.checksum
