"""Bounded, read-merge-write checkpoints under ``TaskStep.detail_json["ai"]``.

One group's success is persisted immediately in its own transaction so a crash
loses at most the in-flight group. Writes merge into the existing ``detail_json``
instead of replacing it: ``artifact_version``, other stages and other producers'
keys survive. A group result over 64 KiB is rejected with ``INTERNAL_ERROR``
instead of silently truncating a checkpoint.

Without a ``task_step_id`` the store is memory-only: direct (non-task) calls can
reuse successful groups during one generation but never pretend to be
crash-recoverable.
"""

from __future__ import annotations

import copy
from collections.abc import Callable, Mapping
from typing import Any

from ..errors import CoScienceError
from ..models import Task, TaskStep
from .grouping import MAX_GROUP_DETAIL_BYTES, bounded_detail

AI_DETAIL_KEY = "ai"
TERMINAL_TASK_STATES = frozenset({"complete", "partial", "failed", "cancelled"})


class CheckpointStore:
    """Group checkpoints for one task step (or one in-memory generation)."""

    def __init__(
        self,
        db: Any | None = None,
        task_step_id: str | None = None,
        *,
        limit: int = MAX_GROUP_DETAIL_BYTES,
    ) -> None:
        self.db = db
        self.task_step_id = task_step_id
        self.limit = limit
        self._memory: dict[str, Any] = {}
        self.last_write_skipped = False

    @property
    def persistent(self) -> bool:
        return self.db is not None and bool(self.task_step_id)

    # -- reads -----------------------------------------------------------
    def load(self) -> dict[str, Any]:
        if not self.persistent:
            return copy.deepcopy(self._memory)
        with self.db.session() as session:
            step = session.get(TaskStep, self.task_step_id)
            if step is None:
                return {}
            return copy.deepcopy(step.detail_json or {})

    def stage_detail(self, stage: str) -> dict[str, Any]:
        detail = self.load()
        ai = detail.get(AI_DETAIL_KEY)
        value = ai.get(stage) if isinstance(ai, dict) else None
        return copy.deepcopy(value) if isinstance(value, dict) else {}

    def group(self, stage: str, group_key: str) -> dict[str, Any] | None:
        groups = self.stage_detail(stage).get("groups")
        if not isinstance(groups, dict):
            return None
        value = groups.get(group_key)
        return copy.deepcopy(value) if isinstance(value, dict) else None

    def reusable(self, stage: str, group_key: str, *, expected_hash: str) -> Any | None:
        """Return a succeeded group's value only when its hash matches.

        A hash mismatch discards the stale group so a later retry cannot mix
        inputs from two generations (design §8.5.4).
        """
        record = self.group(stage, group_key)
        if record is None:
            return None
        if record.get("state") == "succeeded" and record.get("hash") == expected_hash:
            key = str(record.get("result_key") or "result")
            return copy.deepcopy(record.get(key))
        self._mutate(lambda detail: self._drop_group(detail, stage, group_key))
        return None

    # -- writes ----------------------------------------------------------
    def record_success(
        self,
        stage: str,
        group_key: str,
        *,
        group_hash: str,
        result: Any,
        contract_version: str,
        model_id: str,
        request_id: str = "",
        model_call_id: str = "",
        template_hash: str = "",
        document_id: str = "",
        result_key: str = "result",
        stage_meta: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        try:
            bounded = bounded_detail(result, limit=self.limit)
        except CoScienceError:
            # Keep the hash and a diagnosable failure instead of silently
            # dropping the group; the implementation must split further.
            self.record_failure(
                stage,
                group_key,
                group_hash=group_hash,
                error_code="INTERNAL",
                contract_version=contract_version,
                model_id=model_id,
                request_id=request_id,
                stage_meta=stage_meta,
            )
            raise
        record: dict[str, Any] = {
            "state": "succeeded",
            "hash": group_hash,
            "contract_version": contract_version,
            "model_id": model_id,
            "result_key": result_key,
            result_key: bounded,
        }
        if request_id:
            record["request_id"] = request_id
        if model_call_id:
            record["model_call_id"] = model_call_id
        if template_hash:
            record["template_hash"] = template_hash
        if document_id:
            record["document_id"] = document_id

        def mutate(detail: dict[str, Any]) -> None:
            stage_obj = self._stage_object(detail, stage)
            meta = {"contract_version": contract_version, "model_id": model_id}
            if template_hash:
                meta["template_hash"] = template_hash
            if document_id:
                meta["document_id"] = document_id
            meta.update(stage_meta or {})
            self._merge_meta(stage_obj, meta)
            groups = stage_obj.setdefault("groups", {})
            groups[group_key] = record

        self._mutate(mutate)
        return copy.deepcopy(record)

    def record_failure(
        self,
        stage: str,
        group_key: str,
        *,
        group_hash: str,
        error_code: str,
        contract_version: str,
        model_id: str,
        request_id: str = "",
        stage_meta: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        record: dict[str, Any] = {
            "state": "failed",
            "hash": group_hash,
            "error_code": error_code,
            "contract_version": contract_version,
            "model_id": model_id,
        }
        if request_id:
            record["request_id"] = request_id

        def mutate(detail: dict[str, Any]) -> None:
            stage_obj = self._stage_object(detail, stage)
            self._merge_meta(stage_obj, stage_meta or {})
            groups = stage_obj.setdefault("groups", {})
            groups[group_key] = record

        self._mutate(mutate)
        return copy.deepcopy(record)

    def merge_stage_meta(self, stage: str, meta: Mapping[str, Any]) -> None:
        def mutate(detail: dict[str, Any]) -> None:
            stage_obj = self._stage_object(detail, stage)
            self._merge_meta(stage_obj, meta)

        self._mutate(mutate)

    def finalize(self, stage: str, *, artifact_version: str | None = None, model_call_id: str | None = None) -> None:
        """Keep the top-level keys existing task code reads, merging ``ai``."""

        def mutate(detail: dict[str, Any]) -> None:
            if artifact_version is not None:
                detail["artifact_version"] = artifact_version
            if model_call_id is not None:
                detail["model_call_id"] = model_call_id

        self._mutate(mutate)

    # -- internals -------------------------------------------------------
    @staticmethod
    def _stage_object(detail: dict[str, Any], stage: str) -> dict[str, Any]:
        ai = detail.setdefault(AI_DETAIL_KEY, {})
        if not isinstance(ai, dict):
            ai = {}
            detail[AI_DETAIL_KEY] = ai
        stage_obj = ai.setdefault(stage, {})
        if not isinstance(stage_obj, dict):
            stage_obj = {}
            ai[stage] = stage_obj
        groups = stage_obj.setdefault("groups", {})
        if not isinstance(groups, dict):
            groups = {}
            stage_obj["groups"] = groups
        return stage_obj

    @staticmethod
    def _merge_meta(stage_obj: dict[str, Any], meta: Mapping[str, Any]) -> None:
        for key, value in meta.items():
            if value is not None:
                stage_obj[key] = value

    @staticmethod
    def _drop_group(detail: dict[str, Any], stage: str, group_key: str) -> None:
        ai = detail.get(AI_DETAIL_KEY)
        if not isinstance(ai, dict):
            return
        stage_obj = ai.get(stage)
        if not isinstance(stage_obj, dict):
            return
        groups = stage_obj.get("groups")
        if isinstance(groups, dict):
            groups.pop(group_key, None)

    def _mutate(self, mutate: Callable[[dict[str, Any]], None]) -> bool:
        self.last_write_skipped = False
        if not self.persistent:
            mutate(self._memory)
            return True
        with self.db.session() as session:
            step = session.get(TaskStep, self.task_step_id)
            if step is None:
                raise CoScienceError(
                    "NOT_FOUND",
                    message="检查点对应的任务步骤不存在。",
                    retryable=False,
                    scope={"task_step_id": self.task_step_id},
                )
            task = session.get(Task, step.task_id)
            if task is not None and task.state in TERMINAL_TASK_STATES:
                # A late coroutine must not resurrect metadata of a finished
                # or cancelled task.
                self.last_write_skipped = True
                return False
            detail = copy.deepcopy(step.detail_json or {})
            mutate(detail)
            step.detail_json = detail
            return True
