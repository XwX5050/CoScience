"""Optional local embeddings (BAAI/bge-small-zh-v1.5, 512d) with offline cache.

The model is never downloaded during a query. It must be prepared by the user
or bundled with the app; missing model/files simply disables the vector route.
"""

from __future__ import annotations

import contextlib
import math
import os
import pathlib
import sys
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import REPO_ROOT, Settings
from ..models import Document, Evidence, EvidenceVector

MODEL_NAME = "BAAI/bge-small-zh-v1.5"
MODEL_VERSION = "bge-small-zh-v1.5:512"
DIM = 512

_lock = threading.Lock()
_embed_lock = threading.Lock()
_model: Any = None
_model_error: str | None = None
_model_error_dir: pathlib.Path | None = None
_model_error_kind: str | None = None  # "missing" | "load"
_model_error_at: float | None = None
_LOAD_RETRY_SECONDS = 30.0
_embedder_override: Callable[[list[str]], list[list[float]]] | None = None


def resolve_model_dir(settings: Settings) -> pathlib.Path | None:
    if settings.embedding_model_dir:
        return pathlib.Path(settings.embedding_model_dir).expanduser()
    candidates = [
        pathlib.Path(getattr(sys, "_MEIPASS", "")) / "runtime/models" if getattr(sys, "frozen", False) else None,
        REPO_ROOT / "server/runtime/models",
        settings.data_dir / "models",
    ]
    for candidate in candidates:
        if candidate and candidate.exists():
            return candidate
    return None


def _load_model(settings: Settings) -> Any:
    """Load the offline model, allowing retries once conditions change.

    A failure is only sticky while its cause persists: a missing directory is
    rechecked on every call (cheap ``exists()``), and a failed load attempt is
    retried immediately when a different directory is configured or after a
    cooldown. Without this, preparing the model directory at runtime could
    never activate the vector route.
    """
    global _model, _model_error, _model_error_dir, _model_error_kind, _model_error_at
    if _model is not None:
        return _model
    with _lock:
        if _model is not None:
            return _model
        model_dir = resolve_model_dir(settings)
        if model_dir is None or not model_dir.exists():
            _model_error = "embedding model directory not found"
            _model_error_kind = "missing"
            _model_error_dir = model_dir
            _model_error_at = time.monotonic()
            return None
        if _model_error is not None:
            elapsed = _model_error_at is None or (time.monotonic() - _model_error_at) >= _LOAD_RETRY_SECONDS
            retry = _model_error_kind == "missing" or _model_error_dir != model_dir or elapsed
            if not retry:
                return None
        os.environ.setdefault("HF_HUB_OFFLINE", "1")
        os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
        try:
            from fastembed import TextEmbedding

            _model = TextEmbedding(
                model_name=MODEL_NAME,
                cache_dir=str(model_dir),
                threads=1,
                local_files_only=True,
            )
            _model_error = None
            _model_error_kind = None
            _model_error_dir = None
            _model_error_at = None
        except Exception as exc:  # noqa: BLE001 - optional enhancement
            _model_error = f"embedding model unavailable: {exc}"[:300]
            _model_error_kind = "load"
            _model_error_dir = model_dir
            _model_error_at = time.monotonic()
    return _model


def _embed(texts: list[str], settings: Settings) -> list[list[float]]:
    if _embedder_override is not None:
        with _embed_lock:
            return _embedder_override(texts)
    model = _load_model(settings)
    if model is None:
        raise RuntimeError(_model_error or "embedding model unavailable")
    # Model calls are serialized: the onnxruntime session is single-threaded and
    # concurrent callers must queue instead of interleaving.
    with _embed_lock:
        return [[float(value) for value in vector] for vector in model.embed(texts)]


def set_embedder_for_tests(embedder: Callable[[list[str]], list[list[float]]] | None) -> None:
    global _embedder_override
    _embedder_override = embedder


def _cosine(left: list[float], right: list[float]) -> float:
    dot = sum(a * b for a, b in zip(left, right, strict=False))
    left_norm = math.sqrt(sum(a * a for a in left)) or 1.0
    right_norm = math.sqrt(sum(b * b for b in right)) or 1.0
    return dot / (left_norm * right_norm)


def ensure_vectors(
    session: Session,
    settings: Settings,
    *,
    project_id: str,
    document_ids: list[str] | None = None,
    batch_size: int = 64,
) -> dict[str, Any]:
    if document_ids is not None and not document_ids:
        return {"embedded": 0, "reused": 0}
    stmt = (
        select(Evidence)
        .join(Document, Document.id == Evidence.document_id)
        .where(
            Evidence.project_id == project_id,
            Evidence.state == "active",
            Document.project_id == project_id,
            Document.deleted_at.is_(None),
        )
    )
    if document_ids:
        stmt = stmt.where(Evidence.document_id.in_(document_ids))
    evidence_rows = list(session.execute(stmt).scalars())
    if not evidence_rows:
        return {"embedded": 0, "reused": 0}
    cached = {
        row.evidence_id: row
        for row in session.execute(
            select(EvidenceVector).where(
                EvidenceVector.evidence_id.in_([evidence.id for evidence in evidence_rows]),
                EvidenceVector.model == MODEL_VERSION,
            )
        ).scalars()
    }
    pending: list[Evidence] = []
    reused = 0
    for evidence in evidence_rows:
        row = cached.get(evidence.id)
        if row is not None and row.quote_hash == evidence.quote_hash:
            reused += 1
        else:
            pending.append(evidence)
    if not pending:
        return {"embedded": 0, "reused": reused}

    # Only the hashes this call is missing may be queried: loading every cached
    # vector in the database turns a small turn into an unbounded read.
    missing_hashes = {evidence.quote_hash for evidence in pending}
    by_hash = {
        row.quote_hash: row
        for row in session.execute(
            select(EvidenceVector.quote_hash, EvidenceVector.dim, EvidenceVector.vector_json).where(
                EvidenceVector.model == MODEL_VERSION,
                EvidenceVector.quote_hash.in_(missing_hashes),
            )
        ).all()
    }
    missing: list[Evidence] = []
    for evidence in pending:
        shared = by_hash.get(evidence.quote_hash)
        if shared is not None:
            session.merge(
                EvidenceVector(
                    evidence_id=evidence.id,
                    quote_hash=evidence.quote_hash,
                    model=MODEL_VERSION,
                    dim=shared.dim,
                    vector_json=shared.vector_json,
                )
            )
            reused += 1
            continue
        missing.append(evidence)
    embedded = 0
    for start in range(0, len(missing), batch_size):
        chunk = missing[start : start + batch_size]
        vectors = _embed([evidence.quote_raw for evidence in chunk], settings)
        for evidence, vector in zip(chunk, vectors, strict=False):
            session.merge(
                EvidenceVector(
                    evidence_id=evidence.id,
                    quote_hash=evidence.quote_hash,
                    model=MODEL_VERSION,
                    dim=len(vector),
                    vector_json=vector,
                )
            )
            embedded += 1
    return {"embedded": embedded, "reused": reused}


@contextlib.contextmanager
def _session_scope(source: Any) -> Iterator[Session]:
    """Run vector work in a session owned by the caller's thread.

    A ``Session`` is used as-is (synchronous callers and tests), while a
    ``Database`` or session factory gets a fresh short-lived session. A worker
    thread must never receive the request/turn session: SQLAlchemy sessions are
    not thread-safe and a rollback in the worker would corrupt the caller.
    """
    if isinstance(source, Session):
        try:
            yield source
        except Exception:
            source.rollback()
            raise
        return
    session_factory = getattr(source, "session", None)
    if callable(session_factory):
        with session_factory() as session:
            yield session
        return
    if callable(source):
        session = source()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()
        return
    raise TypeError("vector_rank expects a Session, Database or session factory")


def vector_rank(
    source: Any,
    settings: Settings,
    *,
    project_id: str,
    question: str,
    document_ids: list[str] | None = None,
    limit: int = 40,
) -> dict[str, Any]:
    if not settings.vector_search:
        return {"ready": False, "reason": "disabled", "ids": [], "embedded": 0, "reused": 0}
    if document_ids is not None and not document_ids:
        return {"ready": False, "reason": "empty document scope", "ids": [], "embedded": 0, "reused": 0}
    try:
        with _session_scope(source) as session:
            stats = ensure_vectors(session, settings, project_id=project_id, document_ids=document_ids)
            query_vector = _embed([question], settings)[0]
            rows = session.execute(
                select(Evidence, EvidenceVector)
                .join(EvidenceVector, EvidenceVector.evidence_id == Evidence.id)
                .join(Document, Document.id == Evidence.document_id)
                .where(
                    Evidence.project_id == project_id,
                    Evidence.state == "active",
                    EvidenceVector.model == MODEL_VERSION,
                    Document.project_id == project_id,
                    Document.deleted_at.is_(None),
                )
            ).all()
            scored = [
                (_cosine(query_vector, vector.vector_json), evidence.id)
                for evidence, vector in rows
                if not document_ids or evidence.document_id in document_ids
            ]
            scored.sort(reverse=True)
            result = {
                "ready": True,
                "reason": None,
                "ids": [evidence_id for _, evidence_id in scored[:limit]],
                "embedded": stats["embedded"],
                "reused": stats["reused"],
            }
        return result
    except Exception as exc:  # noqa: BLE001 - fallback to keyword pipeline
        return {"ready": False, "reason": str(exc)[:200], "ids": [], "embedded": 0, "reused": 0}
