"""SECURITY28 canary unit tests: fail-closed reporting, scans and tool payloads.

These tests do not start the desktop app; the end-to-end acceptance is
``python3 scripts/security_canary.py``. They pin the pieces that must never
silently degrade: a missing required leg, a failed check, a leaked canary in
the report, SQLite/file scans, and the schema-driven faux-provider payloads
used by the real chat/card/matrix/materials/report workloads.
"""

from __future__ import annotations

import http.client
import importlib.util
import json
import os
import pathlib
import signal
import sqlite3
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "security_canary.py"


def _load_canary():
    spec = importlib.util.spec_from_file_location("security_canary_under_test", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


canary = _load_canary()


def _runtime_stub() -> dict:
    return {"version": "0.2.0", "protocol_version": 1, "sha256": "0" * 64}


def _tauri_stub() -> dict:
    return {"binary": "/tmp/coscience-desktop", "sha256": "0" * 64}


def _python_stub() -> dict:
    return {"interpreter": "/tmp/python", "entry": "/tmp/serve.py", "mode": "source-venv"}


A_KEY = "sk-coscience-canary-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
B_KEY = "sk-coscience-canary-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
A_HEADER = "hdr-coscience-canary-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
B_HEADER = "hdr-coscience-canary-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"


def _clean_cleanup() -> dict:
    return {
        "tracked": [4242, 4243],
        "groups": {"4242": 4242, "4243": 4243},
        "remaining": [],
        "clean": True,
        "app_pid": 4200,
        "app_exit_code": 0,
        "killed_by_harness": False,
    }


def _mark_all_clean(run, *, cleanup: bool = True) -> None:
    for key in canary.LEG_KEYS:
        run.check(key, f"{key}_ok", True, "clean")
    if cleanup:
        canary.record_cleanup(run, _clean_cleanup())


def _build_report(run, extra: dict | None = None, *, include_cleanup: bool = True) -> dict:
    merged: dict = {"process_cleanup": _clean_cleanup()} if include_cleanup else {}
    if extra:
        merged.update(extra)
    return run.build_report(
        canary_key=A_KEY,
        header_value=A_HEADER,
        provider_b_key=B_KEY,
        provider_b_header=B_HEADER,
        runtime=_runtime_stub(),
        tauri=_tauri_stub(),
        python=_python_stub(),
        extra=merged,
    )


def test_report_fails_closed_when_a_required_leg_is_missing() -> None:
    run = canary.CanaryRun()
    for key in canary.LEG_KEYS:
        if key != "python-report":
            run.check(key, f"{key}_ok", True, "clean")

    report = _build_report(run)

    assert report["status"] == "failed"
    assert report["scope"] == "partial"
    assert report["full_path_verified"] is False
    assert report["manifest"]["status"] == "failed"
    assert report["manifest"]["full_path_verified"] is False
    assert [entry["leg"] for entry in report["unverified_legs"]] == ["python-report"]
    assert "python-report" not in report["executed_legs"]


def test_report_passes_only_when_every_required_leg_is_clean() -> None:
    run = canary.CanaryRun()
    _mark_all_clean(run)

    report = _build_report(run)

    assert report["status"] == "passed"
    assert report["scope"] == "full"
    assert report["full_path_verified"] is True
    assert report["manifest"]["status"] == "passed"
    assert report["unverified_legs"] == []
    assert report["failed_legs"] == []
    assert sorted(report["executed_legs"]) == sorted(canary.LEG_KEYS)
    assert set(report["canaries"]) == {"provider_a", "provider_b"}


def test_report_fails_when_a_required_check_fails() -> None:
    run = canary.CanaryRun()
    _mark_all_clean(run)
    run.check("durable-scan", "sqlite_wal_clean", False, "canary found in WAL")

    report = _build_report(run)

    assert report["status"] == "failed"
    assert report["full_path_verified"] is False
    assert report["failed_legs"] == ["durable-scan"]
    assert report["unverified_legs"] == []
    assert any("sqlite_wal_clean" in problem for problem in report["problems"])


def test_report_never_contains_a_raw_canary() -> None:
    run = canary.CanaryRun()
    _mark_all_clean(run)
    run.problem(f"leak {A_KEY} {B_KEY} {A_HEADER} {B_HEADER}")

    report = _build_report(
        run,
        extra={
            "child_environments": {
                "python": {"canary_hits": [A_KEY, B_KEY, A_HEADER, B_HEADER]},
                "runtime": {"canary_hit_sha256": [A_KEY]},
            },
            "other": {"leak": B_KEY, B_HEADER: A_KEY},
        },
    )

    text = json.dumps(report, ensure_ascii=False)
    for value in (A_KEY, B_KEY, A_HEADER, B_HEADER):
        assert value not in text
        if len(value) > 16:
            assert value[:16] not in text
    assert "[redacted-canary]" in text
    assert report["status"] == "failed"
    assert report["full_path_verified"] is False
    assert "[redacted-canary]" in json.dumps(report["child_environments"], ensure_ascii=False)


def test_final_report_validation_rejects_and_minimizes_raw_values() -> None:
    report = _passing_report()
    values = [A_KEY, B_KEY, A_HEADER, B_HEADER]
    assert canary.report_contains_canaries(report, values) is False
    assert canary.report_contains_canaries({"leak": B_KEY}, values) is True
    minimal = canary.minimal_canary_report(report["canaries"])
    assert minimal["status"] == "failed"
    assert minimal["full_path_verified"] is False
    assert canary.report_contains_canaries(minimal, values) is False


def _passing_report() -> dict:
    run = canary.CanaryRun()
    _mark_all_clean(run)
    return _build_report(run)


def test_report_contains_all_four_canary_hashes() -> None:
    report = _passing_report()
    canaries = report["canaries"]
    hashes = [
        canaries[provider][field]
        for provider in ("provider_a", "provider_b")
        for field in ("key_sha256", "header_sha256")
    ]
    assert len(hashes) == 4
    assert len(set(hashes)) == 4
    assert all(len(value) == 12 and all(character in "0123456789abcdef" for character in value) for value in hashes)
    assert report["canary"] == canaries["provider_a"]
    assert report["provider_b_key_sha256"] == canaries["provider_b"]["key_sha256"]
    assert report["provider_b_header_sha256"] == canaries["provider_b"]["header_sha256"]
    assert canary.report_full_path_verified(report) is True


def test_report_full_path_verified_accepts_a_clean_full_report() -> None:
    report = _passing_report()
    assert canary.report_full_path_verified(report) is True
    summary = canary.report_summary(report)
    assert summary["full_path_verified"] is True
    assert summary["status"] == "passed"
    assert summary["scope"] == "full"
    assert summary["claimed_status"] == "passed"
    assert summary["malformed"] is False
    assert set(summary["required_legs"]) == set(canary.LEG_KEYS)
    assert set(summary["executed_legs"]) == set(canary.LEG_KEYS)
    assert summary["failed_legs"] == []
    assert summary["unverified_legs"] == []


def test_report_full_path_verified_rejects_missing_legs_and_inconsistent_manifests() -> None:
    report = _passing_report()

    missing = json.loads(json.dumps(report))
    missing["required_legs"] = missing["required_legs"][:-1]
    missing["manifest"]["required_legs"] = missing["manifest"]["required_legs"][:-1]
    assert canary.report_full_path_verified(missing) is False

    partial = json.loads(json.dumps(report))
    partial["scope"] = "partial"
    partial["manifest"]["scope"] = "partial"
    assert canary.report_full_path_verified(partial) is False

    failed = json.loads(json.dumps(report))
    failed["legs"][0]["checks"][0]["ok"] = False
    failed["legs"][0]["ok"] = False
    assert canary.report_full_path_verified(failed) is False

    unverified = json.loads(json.dumps(report))
    unverified["unverified_legs"] = [{"leg": "python-chat", "reason": "not executed"}]
    assert canary.report_full_path_verified(unverified) is False

    problem = json.loads(json.dumps(report))
    problem["problems"].append("contradiction")
    assert canary.report_full_path_verified(problem) is False

    flattened = json.loads(json.dumps(report))
    flattened["checks"][0]["ok"] = False
    assert canary.report_full_path_verified(flattened) is False

    manifest_scope = json.loads(json.dumps(report))
    manifest_scope["manifest"]["scope"] = "partial"
    assert canary.report_full_path_verified(manifest_scope) is False

    manifest_executed = json.loads(json.dumps(report))
    manifest_executed["manifest"]["executed_legs"] = []
    assert canary.report_full_path_verified(manifest_executed) is False

    extra_executed = json.loads(json.dumps(report))
    extra_executed["executed_legs"].append("extra-leg")
    assert canary.report_full_path_verified(extra_executed) is False

    manifest_mismatch = json.loads(json.dumps(report))
    manifest_mismatch["manifest"]["full_path_verified"] = False
    assert canary.report_full_path_verified(manifest_mismatch) is False

    assert canary.report_full_path_verified(None) is False
    missing_summary = canary.report_summary(None)
    assert missing_summary["status"] == "missing"
    assert missing_summary["full_path_verified"] is False
    assert missing_summary["required_legs"] == []


def test_report_predicate_rejects_missing_or_duplicate_canary_fields() -> None:
    report = _passing_report()

    no_canaries = json.loads(json.dumps(report))
    del no_canaries["canaries"]
    assert canary.report_full_path_verified(no_canaries) is False

    duplicate = json.loads(json.dumps(report))
    duplicate["canaries"]["provider_b"]["key_sha256"] = duplicate["canaries"]["provider_a"]["key_sha256"]
    assert canary.report_full_path_verified(duplicate) is False

    legacy_mismatch = json.loads(json.dumps(report))
    legacy_mismatch["canary"]["key_sha256"] = "000000000000"
    assert canary.report_full_path_verified(legacy_mismatch) is False

    b_mismatch = json.loads(json.dumps(report))
    b_mismatch["provider_b_header_sha256"] = "000000000000"
    assert canary.report_full_path_verified(b_mismatch) is False

    bad_hash = json.loads(json.dumps(report))
    bad_hash["canaries"]["provider_a"]["header_sha256"] = "not-a-sha"
    assert canary.report_full_path_verified(bad_hash) is False


def test_report_summary_handles_malformed_types_without_raising() -> None:
    report = _passing_report()
    cases = (
        ("required_legs", 3),
        ("executed_legs", "not-a-list"),
        ("failed_legs", 1),
        ("unverified_legs", "not-a-list"),
        ("checks", 7),
        ("problems", 5),
        ("legs", 1),
        ("manifest", []),
        ("canaries", []),
    )
    for field, value in cases:
        malformed = json.loads(json.dumps(report))
        malformed[field] = value
        assert canary.report_full_path_verified(malformed) is False
        summary = canary.report_summary(malformed)
        assert summary["status"] == "invalid"
        assert summary["claimed_status"] == "invalid"
        assert summary["full_path_verified"] is False
        assert summary["malformed"] is True
        assert summary["checks"] == 0
        assert summary["problems"] == 0
        assert summary["required_legs"] == []
        assert summary["errors"]


def test_report_summary_fails_closed_for_contradictory_passed_reports() -> None:
    report = _passing_report()
    report["problems"].append("contradiction")
    summary = canary.report_summary(report)
    assert summary["status"] == "failed"
    assert summary["claimed_status"] == "passed"
    assert summary["full_path_verified"] is False
    assert summary["malformed"] is False
    assert summary["problems"] == 1

    flattened = json.loads(json.dumps(_passing_report()))
    flattened["checks"][0]["ok"] = False
    summary = canary.report_summary(flattened)
    assert summary["status"] == "failed"
    assert summary["claimed_status"] == "passed"
    assert summary["full_path_verified"] is False

    manifest = json.loads(json.dumps(_passing_report()))
    manifest["manifest"]["scope"] = "partial"
    summary = canary.report_summary(manifest)
    assert summary["status"] == "failed"
    assert summary["full_path_verified"] is False


class _LiveProcess:
    pid = 4242
    returncode: int | None = None

    def poll(self) -> int | None:
        return None


class _ExitedProcess:
    pid = 4243
    returncode: int | None = 0

    def poll(self) -> int | None:
        return 0


def test_binary_harness_marker_detects_stale_binaries(tmp_path: pathlib.Path) -> None:
    harness = tmp_path / "harness.bin"
    harness.write_bytes(b"prefix:" + canary.CANARY_HARNESS_MARKER + b":suffix")
    stale = tmp_path / "stale.bin"
    stale.write_bytes(b"COSCIENCE_START_ROUTE=COSCIENCE_QA_PROBE")

    assert canary.binary_has_canary_harness(harness) is True
    assert canary.binary_has_canary_harness(stale) is False
    assert canary.binary_has_canary_harness(tmp_path / "missing.bin") is False


def test_binary_harness_marker_spans_a_scan_chunk_boundary(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "large.bin"
    chunk = 4 * 1024 * 1024
    prefix = b"\0" * (chunk - 5)
    path.write_bytes(prefix + canary.CANARY_HARNESS_MARKER + b"\0" * 32)

    assert canary.binary_has_canary_harness(path) is True


def test_wait_status_timeout_reports_the_last_phase(tmp_path: pathlib.Path) -> None:
    control = tmp_path / "control"
    control.mkdir()
    (control / "status.json").write_text(
        json.dumps({"phase": "starting", "updated_at": 1.0}), encoding="utf-8"
    )

    with pytest.raises(TimeoutError) as caught:
        canary.wait_status(control, {"switched_b"}, 0.1, _LiveProcess())

    message = str(caught.value)
    assert "starting" in message
    assert "进程仍在运行" in message
    assert "4242" in message
    assert "status.json" in message


def test_wait_status_timeout_reports_a_missing_status_file(tmp_path: pathlib.Path) -> None:
    control = tmp_path / "control"
    control.mkdir()

    with pytest.raises(TimeoutError) as caught:
        canary.wait_status(control, {"switched_b"}, 0.1, _LiveProcess())

    message = str(caught.value)
    assert "status.json" in message
    assert "未生成" in message
    assert "未启动" in message
    assert "进程仍在运行" in message


def test_wait_status_explains_an_early_exit_without_a_status(tmp_path: pathlib.Path) -> None:
    control = tmp_path / "control"
    control.mkdir()

    with pytest.raises(RuntimeError) as caught:
        canary.wait_status(control, {"switched_b"}, 0.1, _ExitedProcess())

    message = str(caught.value)
    assert "exit 0" in message
    assert "status.json" in message
    assert "单实例" in message


def test_wait_status_surfaces_a_failed_harness_phase(tmp_path: pathlib.Path) -> None:
    control = tmp_path / "control"
    control.mkdir()
    (control / "status.json").write_text(
        json.dumps({"phase": "failed", "error": "provider hot switch A->B not ready"}),
        encoding="utf-8",
    )

    with pytest.raises(RuntimeError) as caught:
        canary.wait_status(control, {"switched_b"}, 0.1, _LiveProcess())

    assert "provider hot switch A->B not ready" in str(caught.value)


def test_scan_file_and_tree_detect_the_canary(tmp_path: pathlib.Path) -> None:
    needle = b"sk-unique-canary-value"
    leaked = tmp_path / "nested" / "events.jsonl"
    leaked.parent.mkdir(parents=True)
    leaked.write_bytes(b'{"event":"ok"}\n' + needle + b"\n")
    clean = tmp_path / "clean.log"
    clean.write_text("nothing here\n", encoding="utf-8")

    hits = canary.scan_file(leaked, [needle])
    assert hits and hits[0]["path"].endswith("events.jsonl")
    assert canary.scan_file(clean, [needle]) == []
    tree_hits = canary.scan_tree(tmp_path, [needle])
    assert len(tree_hits) == 1


def test_scan_sqlite_detects_a_canary_in_a_column(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "coscience.sqlite3"
    connection = sqlite3.connect(path)
    connection.execute("create table settings (id text, value_json text)")
    connection.execute("insert into settings values (?, ?)", ("one", '{"api_key":"sk-unique-canary-value"}'))
    connection.commit()
    connection.close()

    hits = canary.scan_sqlite(path, [b"sk-unique-canary-value"])
    assert hits and hits[0]["table"] == "settings" and hits[0]["column"] == "value_json"
    assert canary.scan_sqlite(path, [b"not-present"]) == []


def test_scan_environment_never_serializes_raw_canary(monkeypatch) -> None:
    values = [A_KEY, B_KEY, A_HEADER, B_HEADER]
    monkeypatch.setattr(canary, "process_environment", lambda pid: "\n".join(values))

    result = canary.scan_environment(
        1234,
        [value.encode() for value in values],
        ["COSCIENCE_LLM_API_KEY"],
    )

    text = json.dumps(result, ensure_ascii=False)
    for value in values:
        assert value not in text
        if len(value) > 16:
            assert value[:16] not in text
    assert result["canary_hits"] == 4
    assert len(result["canary_hit_sha256"]) == 4


def _assert_schema(schema: dict, value: object, path: str = "$") -> None:
    if not isinstance(schema, dict):
        return
    if "enum" in schema:
        assert value in schema["enum"], f"{path}: {value!r} not in {schema['enum']}"
        return
    kind = schema.get("type")
    if kind == "object" or "properties" in schema:
        assert isinstance(value, dict), f"{path}: object expected"
        properties = schema.get("properties") or {}
        for required in schema.get("required") or []:
            assert required in value, f"{path}: missing {required}"
        if schema.get("additionalProperties") is False:
            assert set(value) <= set(properties), f"{path}: extra {set(value) - set(properties)}"
        for key, item in value.items():
            if key in properties:
                _assert_schema(properties[key], item, f"{path}.{key}")
    elif kind == "array":
        assert isinstance(value, list), f"{path}: array expected"
        assert len(value) >= schema.get("minItems", 0), f"{path}: too few items"
        if "maxItems" in schema:
            assert len(value) <= schema["maxItems"], f"{path}: too many items"
        for index, item in enumerate(value):
            _assert_schema(schema.get("items") or {}, item, f"{path}[{index}]")
    elif kind == "string":
        assert isinstance(value, str), f"{path}: string expected"
        assert len(value) >= schema.get("minLength", 0), f"{path}: too short"
        if "maxLength" in schema:
            assert len(value) <= schema["maxLength"], f"{path}: too long"
    elif kind in {"integer", "number"}:
        assert isinstance(value, (int, float)) and not isinstance(value, bool), f"{path}: number expected"
    elif kind == "boolean":
        assert isinstance(value, bool), f"{path}: boolean expected"


def _tool_schemas() -> list[tuple[str, dict]]:
    from app.ai.contracts import ContractContext, build_tool, get_contract

    contexts = {
        "submit_keywords": ContractContext(stage="query_rewrite"),
        "submit_answer": ContractContext(
            stage="chat", alias_map={"E1": "ev1"}, document_ids=("doc1",)
        ),
        "submit_understanding": ContractContext(
            stage="understanding", alias_map={"E1": "ev1"}, document_ids=("doc1",)
        ),
        "submit_card_summary": ContractContext(
            stage="paper_card", document_ids=("doc1",), group_kind="summary"
        ),
        "submit_card_group": ContractContext(
            stage="paper_card",
            document_ids=("doc1",),
            group_kind="fields",
            group_keys=("background_and_problem", "core_contribution", "theoretical_framework"),
        ),
        "submit_matrix_cells": ContractContext(
            stage="matrix",
            document_ids=("doc1", "doc2"),
            group_kind="cells",
            group_keys=("dimension_a", "dimension_b"),
        ),
        "submit_matrix_differences": ContractContext(
            stage="matrix",
            document_ids=("doc1", "doc2"),
            group_kind="diffs",
            group_keys=("dimension_a",),
            alias_map={"E1": "ev1", "E2": "ev2"},
        ),
        "submit_materials_cards": ContractContext(
            stage="materials", document_ids=("doc1", "doc2"), group_kind="cards"
        ),
        "submit_materials_summary": ContractContext(
            stage="materials",
            document_ids=("doc1", "doc2"),
            group_kind="summary",
            alias_map={"E1": "ev1"},
        ),
        "submit_report": ContractContext(
            stage="report",
            document_ids=("doc1",),
            group_kind="report",
            group_keys=("research_question", "argument_chain", "method_data", "results", "limitations"),
            alias_map={"E1": "ev1"},
        ),
    }
    stages = {
        "submit_keywords": "query_rewrite",
        "submit_answer": "chat",
        "submit_understanding": "understanding",
        "submit_card_summary": "paper_card",
        "submit_card_group": "paper_card",
        "submit_matrix_cells": "matrix",
        "submit_matrix_differences": "matrix",
        "submit_materials_cards": "materials",
        "submit_materials_summary": "materials",
        "submit_report": "report",
    }
    schemas = []
    for name, context in contexts.items():
        tool = build_tool(get_contract(stages[name]), context)
        schemas.append((tool["name"], tool["parameters"]))
    return schemas


@pytest.mark.parametrize("tool_name,schema", _tool_schemas())
def test_tool_arguments_fit_the_real_contract_schema(tool_name: str, schema: dict) -> None:
    arguments = canary.tool_arguments(tool_name, schema)
    _assert_schema(schema, arguments)


def test_tool_arguments_cover_every_matrix_cell_and_card() -> None:
    schemas = dict(_tool_schemas())
    cells = canary.tool_arguments("submit_matrix_cells", schemas["submit_matrix_cells"])
    assert len(cells["cells"]) == 4
    assert len({(cell["document_id"], cell["dimension_key"]) for cell in cells["cells"]}) == 4

    cards = canary.tool_arguments("submit_materials_cards", schemas["submit_materials_cards"])
    assert [card["document_id"] for card in cards["cards"]] == ["doc1", "doc2"]


def _read_sse(response: http.client.HTTPResponse) -> list[str]:
    events = []
    while True:
        line = response.readline()
        if not line:
            break
        text = line.decode("utf-8", "replace").strip()
        if text.startswith("data:"):
            events.append(text.split(":", 1)[1].strip())
    return events


def test_faux_provider_records_auth_header_and_tool_arguments() -> None:
    provider = canary.FauxProvider("X-Canary", "CANCEL_TEST", "SLOW_TEST")
    provider.start()
    try:
        schema = {
            "type": "object",
            "additionalProperties": False,
            "required": ["keywords"],
            "properties": {"keywords": {"type": "array", "minItems": 2, "maxItems": 6, "items": {"type": "string"}}},
        }
        body = {
            "model": "canary-model-a",
            "tools": [{"type": "function", "function": {"name": "submit_keywords", "parameters": schema}}],
        }
        connection = http.client.HTTPConnection("127.0.0.1", provider.port, timeout=10)
        connection.request(
            "POST",
            "/v1/chat/completions",
            body=json.dumps(body),
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer sk-canary-value",
                "X-Canary": "header-canary-value",
            },
        )
        response = connection.getresponse()
        events = _read_sse(response)
        connection.close()

        calls = provider.since(0)
        assert len(calls) == 1
        assert calls[0]["authorization"] == "Bearer sk-canary-value"
        assert calls[0]["header"] == "header-canary-value"
        assert calls[0]["tool"] == "submit_keywords"
        assert calls[0]["model"] == "canary-model-a"

        payloads = [json.loads(event) for event in events if event not in {"[DONE]"}]
        arguments = "".join(
            choice.get("delta", {}).get("tool_calls", [{}])[0].get("function", {}).get("arguments", "")
            for payload in payloads
            for choice in payload.get("choices", [])
            if choice.get("delta", {}).get("tool_calls")
        )
        assert json.loads(arguments) == {"keywords": ["canary", "audit"]}
    finally:
        provider.stop()


def test_tracked_sidecar_pids_accumulate_across_restarts() -> None:
    tracked: dict[str, set[int]] = {}
    canary.track_sidecar_pids(tracked, {"pids": {"python": 10, "runtime": 11}})
    canary.track_sidecar_pids(tracked, {"pids": {"python": 20, "runtime": 21}})
    canary.track_sidecar_pids(tracked, {"pids": None})
    canary.track_sidecar_pids(tracked, {"pids": {"python": None, "runtime": "22"}})
    canary.track_sidecar_pids(tracked, {"pids": {"python": 0, "runtime": 1}})
    canary.track_sidecar_pids(tracked, None)

    assert tracked == {"python": {10, 20}, "runtime": {11, 21}}


def test_descendant_pids_follows_the_parent_chain_only() -> None:
    table = {
        1: (0, 1),
        100: (1, 100),
        101: (100, 101),
        102: (100, 102),
        103: (101, 101),
        999: (1, 999),
    }

    assert canary.descendant_pids(100, table) == [101, 102, 103]
    assert canary.descendant_pids(101, table) == [103]
    assert canary.descendant_pids(999, table) == []


def test_process_state_reports_running_and_gone() -> None:
    process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True
    )
    try:
        assert canary.process_state(process.pid) == "running"
    finally:
        process.kill()
        process.wait(timeout=10)

    assert canary.process_state(process.pid) == "gone"


def test_cleanup_sidecars_never_targets_its_own_process() -> None:
    cleanup = canary.cleanup_sidecars([os.getpid(), 1, 0], wait=0)

    assert cleanup["tracked"] == []
    assert cleanup["remaining"] == []
    assert cleanup["clean"] is True


@pytest.mark.skipif(os.name == "nt", reason="POSIX process groups")
def test_cleanup_sidecars_kills_every_tracked_group() -> None:
    script = (
        "import subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "print(child.pid, flush=True)\n"
        "time.sleep(60)\n"
    )
    shell = subprocess.Popen(
        [sys.executable, "-c", script],
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        child_pid = int(shell.stdout.readline().strip())
        assert canary.process_state(shell.pid) == "running"
        assert canary.process_state(child_pid) == "running"
        assert child_pid in canary.descendant_pids(shell.pid)

        cleanup = canary.cleanup_sidecars([shell.pid, child_pid], wait=5)

        assert cleanup["clean"] is True
        assert cleanup["remaining"] == []
        assert cleanup["tracked"] == sorted([shell.pid, child_pid])
        # The shell is our direct child: killed, but a zombie until reaped.
        assert canary.process_state(shell.pid) in {"gone", "zombie"}
        assert canary.process_state(child_pid) in {"gone", "zombie"}
        shell.wait(timeout=10)
        assert canary.process_state(shell.pid) == "gone"
    finally:
        for pid in (shell.pid, child_pid):
            try:
                os.killpg(os.getpgid(pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        shell.wait(timeout=10)


def test_record_cleanup_reports_reaped_children_as_a_check() -> None:
    run = canary.CanaryRun()
    _mark_all_clean(run)

    report = _build_report(run)
    assert report["status"] == "passed"
    assert any(
        check["check"] == canary.CLEANUP_CHECK and check["ok"] for check in report["checks"]
    )


def test_record_cleanup_fails_the_report_when_a_child_survives() -> None:
    run = canary.CanaryRun()
    _mark_all_clean(run, cleanup=False)

    canary.record_cleanup(
        run, {"tracked": [4242], "remaining": [4242], "clean": False, "groups": {"4242": 4242}}
    )

    report = _build_report(
        run,
        extra={
            "process_cleanup": {
                "tracked": [4242],
                "groups": {"4242": 4242},
                "remaining": [4242],
                "clean": False,
                "app_pid": 4200,
                "app_exit_code": 0,
            }
        },
    )
    assert report["status"] == "failed"
    assert canary.CLEANUP_LEG in report["failed_legs"]
    assert any(canary.CLEANUP_CHECK in problem for problem in report["problems"])


def test_record_cleanup_flags_leftovers_even_before_the_leg_ran() -> None:
    run = canary.CanaryRun()

    canary.record_cleanup(run, {"tracked": [4242], "remaining": [4242], "clean": False})

    assert run.legs[canary.CLEANUP_LEG].executed is False
    assert any(canary.CLEANUP_CHECK in problem for problem in run.problems)


class _FailedPsResult:
    returncode = 1
    stdout = ""
    stderr = "ps: cannot query the process table"


def _failing_ps(*args, **kwargs) -> _FailedPsResult:
    return _FailedPsResult()


def _empty_ps(*args, **kwargs) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=args, returncode=0, stdout="", stderr="")


def test_process_state_never_treats_a_failed_ps_query_as_gone(monkeypatch) -> None:
    process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True
    )
    try:
        monkeypatch.setattr(canary.subprocess, "run", _failing_ps)
        assert canary.process_state(process.pid) == "unknown"
    finally:
        monkeypatch.undo()
        process.kill()
        process.wait(timeout=10)


def test_process_state_revalidates_liveness_before_declaring_a_pid_gone(monkeypatch) -> None:
    process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True
    )
    try:
        monkeypatch.setattr(canary.subprocess, "run", _empty_ps)
        # ps returned nothing, but os.kill proves this PID still exists.
        assert canary.process_state(process.pid) == "unknown"
    finally:
        monkeypatch.undo()
        process.kill()
        process.wait(timeout=10)


def test_process_table_failure_is_not_swallowed(monkeypatch) -> None:
    monkeypatch.setattr(canary.subprocess, "run", _failing_ps)

    with pytest.raises(RuntimeError, match="ps"):
        canary.process_table()
    with pytest.raises(RuntimeError, match="ps"):
        canary.descendant_pids(123)


def test_cleanup_sidecars_fails_closed_when_ps_cannot_be_queried(monkeypatch) -> None:
    process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True
    )
    try:
        monkeypatch.setattr(canary.subprocess, "run", _failing_ps)
        monkeypatch.setattr(canary.os, "killpg", lambda *args: None)

        cleanup = canary.cleanup_sidecars([process.pid], wait=0.3)

        assert cleanup["remaining"] == [process.pid]
        assert cleanup["clean"] is False

        run = canary.CanaryRun()
        for key in canary.LEG_KEYS:
            run.check(key, f"{key}_ok", True, "clean")
        canary.record_cleanup(run, cleanup)
        report = _build_report(
            run,
            extra={
                "process_cleanup": {
                    **cleanup,
                    "app_pid": 4200,
                    "app_exit_code": 0,
                }
            },
        )
        assert report["status"] == "failed"
        assert canary.report_full_path_verified(report) is False
    finally:
        monkeypatch.undo()
        process.kill()
        process.wait(timeout=10)


def test_report_full_path_verified_requires_a_complete_reaped_cleanup() -> None:
    report = _passing_report()
    assert canary.report_full_path_verified(report) is True

    missing = json.loads(json.dumps(report))
    missing.pop("process_cleanup")
    assert canary.report_full_path_verified(missing) is False
    assert canary.report_summary(missing)["full_path_verified"] is False

    leftover = json.loads(json.dumps(report))
    leftover["process_cleanup"]["remaining"] = [4242]
    leftover["process_cleanup"]["clean"] = False
    assert canary.report_full_path_verified(leftover) is False
    assert canary.report_summary(leftover)["status"] == "failed"
    assert canary.report_summary(leftover)["full_path_verified"] is False

    inconsistent = json.loads(json.dumps(report))
    inconsistent["process_cleanup"]["clean"] = False
    assert canary.report_full_path_verified(inconsistent) is False

    empty_tracked = json.loads(json.dumps(report))
    empty_tracked["process_cleanup"]["tracked"] = []
    assert canary.report_full_path_verified(empty_tracked) is False

    incomplete = json.loads(json.dumps(report))
    del incomplete["process_cleanup"]["app_pid"]
    assert canary.report_full_path_verified(incomplete) is False
    assert canary.report_summary(incomplete)["malformed"] is True

    malformed = json.loads(json.dumps(report))
    malformed["process_cleanup"] = "clean"
    assert canary.report_full_path_verified(malformed) is False
    assert canary.report_summary(malformed)["malformed"] is True

    no_check = json.loads(json.dumps(report))
    no_check["checks"] = [check for check in no_check["checks"] if check["check"] != canary.CLEANUP_CHECK]
    for leg in no_check["legs"]:
        leg["checks"] = [check for check in leg["checks"] if check["check"] != canary.CLEANUP_CHECK]
    assert canary.report_full_path_verified(no_check) is False
    assert canary.report_summary(no_check)["status"] == "failed"

    failed_check = json.loads(json.dumps(report))
    for check in failed_check["checks"]:
        if check["check"] == canary.CLEANUP_CHECK:
            check["ok"] = False
    for leg in failed_check["legs"]:
        for check in leg["checks"]:
            if check["check"] == canary.CLEANUP_CHECK:
                check["ok"] = False
    assert canary.report_full_path_verified(failed_check) is False
    assert canary.report_summary(failed_check)["status"] == "failed"


def test_a_legacy_report_without_cleanup_evidence_is_not_full_path() -> None:
    report = _passing_report()
    report["checks"] = [check for check in report["checks"] if check["check"] != canary.CLEANUP_CHECK]
    for leg in report["legs"]:
        leg["checks"] = [check for check in leg["checks"] if check["check"] != canary.CLEANUP_CHECK]
    report.pop("process_cleanup")

    summary = canary.report_summary(report)
    assert canary.report_full_path_verified(report) is False
    assert summary["full_path_verified"] is False
    assert summary["status"] != "passed"


def test_build_report_cannot_claim_passed_without_cleanup_evidence() -> None:
    run = canary.CanaryRun()
    _mark_all_clean(run, cleanup=False)
    report = _build_report(run, include_cleanup=False)

    assert report["status"] == "failed"
    assert report["scope"] == "partial"
    assert report["full_path_verified"] is False
    assert report["manifest"]["status"] == "failed"

    # The check alone is not evidence; the cleanup record must be present too.
    run = canary.CanaryRun()
    _mark_all_clean(run)
    report = _build_report(run, include_cleanup=False)
    assert report["status"] == "failed"
    assert report["full_path_verified"] is False


def test_process_table_rejects_an_empty_successful_response(monkeypatch) -> None:
    monkeypatch.setattr(canary.subprocess, "run", _empty_ps)

    with pytest.raises(RuntimeError, match="process table"):
        canary.process_table()
    with pytest.raises(RuntimeError, match="process table"):
        canary.descendant_pids(123)


def test_process_table_rejects_unparsable_rows(monkeypatch) -> None:
    def garbled(*args, **kwargs) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess(args=args, returncode=0, stdout="\nnot-a-ps-row\n", stderr="")

    monkeypatch.setattr(canary.subprocess, "run", garbled)

    with pytest.raises(RuntimeError, match="process table"):
        canary.process_table()


def test_empty_process_table_cannot_hide_real_live_descendants(monkeypatch) -> None:
    script = (
        "import subprocess, sys, time\n"
        "kids = [\n"
        "    subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True)\n"
        "    for _ in range(2)\n"
        "]\n"
        "print(' '.join(str(kid.pid) for kid in kids), flush=True)\n"
        "time.sleep(60)\n"
    )
    app = subprocess.Popen(
        [sys.executable, "-c", script],
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    sidecars: list[int] = []
    try:
        sidecars = [int(value) for value in app.stdout.readline().split()]
        assert len(sidecars) == 2
        assert [os.getpgid(pid) for pid in sidecars] == sidecars  # independent groups
        assert canary.descendant_pids(app.pid) == sorted(sidecars)

        real_run = subprocess.run

        def empty_process_table(*args, **kwargs):
            command = args[0] if args else kwargs.get("args")
            if isinstance(command, list) and command[:2] == ["ps", "-axo"]:
                return subprocess.CompletedProcess(
                    args=command, returncode=0, stdout="", stderr=""
                )
            return real_run(*args, **kwargs)

        monkeypatch.setattr(canary.subprocess, "run", empty_process_table)
        with pytest.raises(RuntimeError, match="process table"):
            canary.descendant_pids(app.pid)

        # Without descendant discovery only the already-reported sidecar is
        # tracked; the omitted live sidecar survives and must not be certified.
        cleanup = canary.cleanup_sidecars([sidecars[0]], wait=0.3)
        assert cleanup["remaining"] == []
        assert cleanup["clean"] is True
        assert canary.process_state(sidecars[1]) == "running"

        run = canary.CanaryRun()
        for key in canary.LEG_KEYS:
            run.check(key, f"{key}_ok", True, "clean")
        canary.record_cleanup(
            run,
            {
                **cleanup,
                "clean": False,
                "discovery_error": "RuntimeError: ps process table returned no output",
            },
        )
        report = _build_report(
            run,
            extra={
                "process_cleanup": {
                    **cleanup,
                    "clean": False,
                    "discovery_error": "RuntimeError: ps process table returned no output",
                    "app_pid": 4200,
                    "app_exit_code": 0,
                }
            },
        )
        assert report["status"] == "failed"
        assert not any(
            check["check"] == canary.CLEANUP_CHECK and check["ok"] for check in report["checks"]
        )
    finally:
        monkeypatch.undo()
        for pid in sidecars:
            try:
                os.killpg(os.getpgid(pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        app.kill()
        app.wait(timeout=10)


def test_report_rejects_an_incomplete_descendant_discovery() -> None:
    report = _passing_report()
    discovery = json.loads(json.dumps(report))
    discovery["process_cleanup"]["discovery_error"] = "RuntimeError: ps process table returned no output"
    assert canary.report_full_path_verified(discovery) is False
    assert canary.report_summary(discovery)["status"] == "failed"

    run = canary.CanaryRun()
    _mark_all_clean(run)
    built = _build_report(
        run,
        extra={
            "process_cleanup": {
                **_clean_cleanup(),
                "clean": False,
                "discovery_error": "RuntimeError: ps process table returned no output",
            }
        },
    )
    assert built["status"] == "failed"
    assert built["full_path_verified"] is False
