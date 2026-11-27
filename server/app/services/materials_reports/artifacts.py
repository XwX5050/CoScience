"""Atomic artifact files plus validated reads.

Writes go to a temporary file in the same directory and are renamed into place,
so a failed generation can never leave a half-written JSON artifact behind.
Reads verify project, kind and content hash before any cached content is used.

Read failures are part of the product contract, not an implementation detail:
a missing file or corrupt JSON means "unavailable" and may be regenerated, while
a permission or transient I/O failure raises an explicit error. Treating the
latter as unavailable would answer 404 and pay for a new model generation even
though the existing artifact may still be intact. The same helper is shared with
export collection so both paths classify artifacts identically.
"""

from __future__ import annotations

import datetime as dt
import errno
import hashlib
import json
import os
import pathlib
import tempfile
from typing import Any

from sqlalchemy.orm import Session

from ...config import Settings
from ...errors import CoScienceError
from ...ids import new_id
from ...models import Artifact
from ...observability import log

# A write that cannot reach the local disk is a DISK_FULL failure, not a generic
# internal error: EACCES is the directory/file permission counterpart of ENOSPC.
_STORAGE_WRITE_ERRNOS = frozenset({errno.ENOSPC, errno.EACCES})


def artifact_dir(settings: Settings, project_id: str) -> pathlib.Path:
    path = settings.projects_dir / project_id / "artifacts"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _raise_storage_write_error(exc: OSError) -> None:
    if exc.errno in _STORAGE_WRITE_ERRNOS or isinstance(exc, PermissionError):
        raise CoScienceError(
            "DISK_FULL",
            message="磁盘空间不足或产物目录不可写，无法写入分析产物。",
            detail={"errno": exc.errno, "error": type(exc).__name__},
        ) from exc


def write_artifact(
    settings: Settings,
    project_id: str,
    kind: str,
    content: dict[str, Any],
) -> tuple[str, str, str]:
    temp_name: str | None = None
    try:
        directory = artifact_dir(settings, project_id)
        name = f"{kind}_{dt.datetime.now(dt.UTC).strftime('%Y%m%d%H%M%S')}_{new_id('a')[-6:]}.json"
        path = directory / name
        payload = json.dumps(content, ensure_ascii=False, indent=2)
        digest = hashlib.sha256(payload.encode()).hexdigest()

        descriptor, temp_name = tempfile.mkstemp(prefix=f".{name}.", suffix=".tmp", dir=directory)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
        temp_name = None
    except OSError as exc:
        _raise_storage_write_error(exc)
        raise
    finally:
        if temp_name is not None:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
    return str(path), digest, name


def artifact_content(artifact: Artifact) -> dict[str, Any] | None:
    """Read a JSON artifact, classifying storage failures explicitly.

    ``None`` means genuinely unavailable: no trusted path/hash, a missing file,
    corrupt/non-UTF-8 JSON, a hash mismatch, or a non-object payload. A
    permission or transient I/O failure raises ``INTERNAL_ERROR`` instead. The
    error must propagate to the caller; silently omitting or regenerating the
    product would hide a file-system problem and can trigger a paid model call.
    """
    if not artifact.path or not artifact.content_hash:
        return None
    try:
        text = pathlib.Path(artifact.path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except UnicodeDecodeError:
        return None
    except OSError as exc:
        raise CoScienceError(
            "INTERNAL_ERROR",
            message="无法读取本地分析产物，请检查文件权限或磁盘状态后重试。",
            detail={"artifact_id": artifact.id, "errno": exc.errno, "error": type(exc).__name__},
            scope={"artifact_id": artifact.id},
        ) from exc
    if hashlib.sha256(text.encode()).hexdigest() != artifact.content_hash:
        return None
    try:
        content = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(content, dict):
        return None
    return content


def load_artifact_json(
    session: Session,
    artifact: Artifact,
    *,
    project_id: str,
    kind: str,
) -> dict[str, Any] | None:
    """Read a cached artifact back, validating project, kind and content hash.

    A row without a reliable path or hash (legacy data) is never blindly reused.
    """
    if artifact.project_id != project_id or artifact.kind != kind:
        return None
    return artifact_content(artifact)


def discard_artifact_file(path: str | pathlib.Path | None) -> None:
    """Best-effort removal of a final artifact file after a failed commit.

    The database is the source of truth: a final file whose Artifact row was
    rolled back must not remain as an orphan. Cleanup failure is logged, never
    allowed to mask the original persistence error.
    """
    if not path:
        return
    try:
        pathlib.Path(path).unlink()
    except FileNotFoundError:
        return
    except OSError as exc:
        try:
            log("artifact.cleanup_failed", level="warning", path=str(path), error=str(exc)[:200])
        except Exception:
            # Cleanup diagnostics must never mask the original persistence error.
            pass


def demote_current(session: Session, project_id: str, kind: str, key: str) -> None:
    session.execute(
        Artifact.__table__.update()
        .where(
            Artifact.project_id == project_id,
            Artifact.kind == kind,
            Artifact.key == key,
            Artifact.is_current.is_(True),
        )
        .values(is_current=False)
    )
