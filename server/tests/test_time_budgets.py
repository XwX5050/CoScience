from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys

from app.config import Settings

SERVER_ROOT = pathlib.Path(__file__).resolve().parents[1]


def _parse_timeouts(timeout: str | None = None, grace: str | None = None) -> tuple[float, float]:
    env = os.environ.copy()
    env.pop("COSCIENCE_PARSE_TIMEOUT_SECONDS", None)
    env.pop("COSCIENCE_PARSE_TIMEOUT_GRACE_SECONDS", None)
    if timeout is not None:
        env["COSCIENCE_PARSE_TIMEOUT_SECONDS"] = timeout
    if grace is not None:
        env["COSCIENCE_PARSE_TIMEOUT_GRACE_SECONDS"] = grace
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            "import json; from app.parsing import pool; print(json.dumps([pool.PARSE_TIMEOUT_SECONDS, pool.PARSE_TIMEOUT_GRACE_SECONDS]))",
        ],
        cwd=SERVER_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    timeout_value, grace_value = json.loads(completed.stdout)
    return timeout_value, grace_value


def test_default_task_budget_is_thirty_minutes(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv("COSCIENCE_TASK_DEADLINE_SECONDS", raising=False)
    settings = Settings(data_dir=tmp_path / "data", log_dir=tmp_path / "logs")
    assert settings.task_deadline_seconds == 1800


def test_default_parse_budget_is_ten_minutes_with_bounded_grace() -> None:
    assert _parse_timeouts() == (600, 5)


def test_environment_budget_overrides_remain_effective(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("COSCIENCE_TASK_DEADLINE_SECONDS", "42")
    settings = Settings(data_dir=tmp_path / "data", log_dir=tmp_path / "logs")
    assert settings.task_deadline_seconds == 42
    assert _parse_timeouts("17", "9") == (17, 9)
