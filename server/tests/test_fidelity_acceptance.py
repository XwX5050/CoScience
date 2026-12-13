from __future__ import annotations

import json
import pathlib
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from scripts import fidelity_acceptance  # noqa: E402

READER_FILE = "continuous-reader.spec.ts"
FLOW_FILE = "flow.spec.ts"


def _metric(page_index: int = 0, **overrides: object) -> dict:
    metric = {
        "page_index": page_index,
        "word_boundary": 1.0,
        "text_recall": 1.0,
        "table_recall": None,
        "reasons": [],
    }
    metric.update(overrides)
    return metric


def _private_document(
    *,
    status: str = "passed",
    metrics: list[dict] | None = None,
    fallback: str | None = None,
    title: str = "PRIVATE TITLE",
    sha256: str = "a" * 64,
    **fidelity_overrides: object,
) -> dict:
    metrics = [_metric()] if metrics is None else metrics
    fidelity = {
        "status": status,
        "score": 1.0,
        "source_pages": len(metrics),
        "failed_pages": [],
        "reason_counts": {},
        "metrics": metrics,
    }
    if fallback is not None:
        fidelity["fallback"] = fallback
    fidelity.update(fidelity_overrides)
    return {
        "sha256": sha256,
        "title": title,
        "page_count": len(metrics),
        "parser_version": "4.2.3-adapter-6",
        "fidelity": fidelity,
    }


def _public_report(*documents: dict) -> dict:
    documents = documents or [{"file": "P1.pdf", "sha256": "b" * 64, "ok": True, "failures": []}]
    return {
        "generated_at_utc": "2026-12-13T00:00:00Z",
        "mode": "check",
        "ok": True,
        "documents": list(documents),
    }


def _private_report(*documents: dict) -> dict:
    documents = documents or [_private_document()]
    return {"private": True, "ok": True, "documents": {f"doc{index + 1}": doc for index, doc in enumerate(documents)}}


def _e2e_report(
    tests: list[tuple[str, str, str]] | None = None,
    *,
    stats: dict | None = None,
    errors: list | None = None,
) -> dict:
    tests = tests or [(READER_FILE, "expected", "passed")]
    suites: dict[str, dict] = {}
    counts = {"expected": 0, "unexpected": 0, "flaky": 0, "skipped": 0}
    for index, (file, test_status, result_status) in enumerate(tests):
        counts[test_status] += 1
        suite = suites.setdefault(
            file,
            {"title": pathlib.Path(file).name, "file": file, "specs": []},
        )
        suite["specs"].append(
            {
                "title": f"case {index}",
                "ok": test_status != "unexpected",
                "tests": [
                    {
                        "status": test_status,
                        "expectedStatus": "passed",
                        "results": [{"status": result_status, "errors": []}],
                    }
                ],
            }
        )
    computed = dict(counts)
    if stats:
        computed.update(stats)
    return {"config": {}, "suites": list(suites.values()), "errors": list(errors or []), "stats": computed}


def _bundle_report(
    *,
    status: str = "passed",
    checks: list[dict] | None = None,
    workflow: dict | None = None,
) -> dict:
    if checks is None:
        checks = [{"check": "app_exists", "ok": True}, {"check": "signed", "ok": False}]
    if workflow is None:
        workflow = {"ready": True}
    return {"app": "CoScience.app", "status": status, "checks": checks, "workflow": workflow, "limitations": []}


def _run(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    public: object = None,
    private: object = None,
    e2e: object = None,
    bundle: object = None,
    missing: tuple[str, ...] = (),
    output: pathlib.Path | None = None,
) -> tuple[int, dict | None]:
    artifacts = tmp_path / "artifacts"
    monkeypatch.setattr(fidelity_acceptance, "ARTIFACTS", artifacts)
    payloads = {
        "public": _public_report() if public is None else public,
        "private": _private_report() if private is None else private,
        "e2e": _e2e_report() if e2e is None else e2e,
        "bundle": _bundle_report() if bundle is None else bundle,
    }
    names = {
        "public": "public-check.json",
        "private": "private.json",
        "e2e": "e2e-report.json",
        "bundle": "bundle.json",
    }
    paths = {key: tmp_path / name for key, name in names.items()}
    for key, payload in payloads.items():
        if key in missing:
            continue
        paths[key].parent.mkdir(parents=True, exist_ok=True)
        if isinstance(payload, bytes):
            paths[key].write_bytes(payload)
        elif isinstance(payload, str):
            paths[key].write_text(payload, encoding="utf-8")
        else:
            paths[key].write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    target = output or artifacts / "original-fidelity-acceptance.json"
    code = fidelity_acceptance.main(
        [
            "--public-check",
            str(paths["public"]),
            "--private",
            str(paths["private"]),
            "--e2e",
            str(paths["e2e"]),
            "--bundle",
            str(paths["bundle"]),
            "--output",
            str(target),
        ]
    )
    report = json.loads(target.read_text(encoding="utf-8")) if target.is_file() else None
    return code, report


def _failure_reasons(report: dict) -> str:
    return "\n".join(item["reason"] for item in report["failures"])


def test_thresholds_match_product_gate() -> None:
    from app.parsing import fidelity as product_fidelity

    assert fidelity_acceptance.MIN_WORD_BOUNDARY == product_fidelity.MIN_WORD_BOUNDARY
    assert fidelity_acceptance.MIN_TEXT_RECALL == product_fidelity.MIN_TEXT_RECALL
    assert fidelity_acceptance.MIN_TABLE_RECALL == product_fidelity.MIN_TABLE_RECALL


def test_success_is_computed_from_all_reports_and_sanitized(tmp_path, monkeypatch) -> None:
    private_document = _private_document(title="PRIVATE SECRET TITLE")
    private_document["fidelity"]["metrics"][0]["missing_examples"] = ["PRIVATE BODY TEXT"]
    code, report = _run(tmp_path, monkeypatch, private=_private_report(private_document))

    assert code == 0
    assert report is not None
    assert report["status"] == "passed"
    assert report["inputs"]["public_check"]["ok"] is True
    assert report["inputs"]["public_check"]["documents"] == 1
    assert report["inputs"]["private"]["ok"] is True
    assert report["inputs"]["e2e"]["expected"] == 1
    assert report["inputs"]["e2e"]["required_file_passed"] == 1
    assert report["inputs"]["bundle"]["ok"] is True
    assert report["b_decision"]["complete"] is True
    assert report["b_decision"]["standard_fallback_documents"] == 0
    assert report["b_decision"]["recommend_standard_fallback"] is False
    assert report["failures"] == []
    serialized = json.dumps(report, ensure_ascii=False)
    assert "PRIVATE SECRET TITLE" not in serialized
    assert "PRIVATE BODY TEXT" not in serialized
    assert "a" * 64 not in serialized
    assert report["privacy"]["private_text_included"] is False


def test_successful_standard_fallback_is_counted_for_b_decision(tmp_path, monkeypatch) -> None:
    code, report = _run(
        tmp_path,
        monkeypatch,
        private=_private_report(_private_document(fallback="standard")),
    )

    assert code == 0
    assert report["status"] == "passed"
    assert report["b_decision"]["standard_fallback_documents"] == 1
    assert report["b_decision"]["failed_or_fallback_samples"] == 1
    assert report["b_decision"]["recommend_standard_fallback"] is False


def test_two_successful_standard_fallbacks_recommend_b(tmp_path, monkeypatch) -> None:
    code, report = _run(
        tmp_path,
        monkeypatch,
        private=_private_report(
            _private_document(fallback="standard", sha256="c" * 64),
            _private_document(fallback="standard", sha256="d" * 64),
        ),
    )

    assert code == 0
    assert report["status"] == "passed"
    assert report["b_decision"]["standard_fallback_documents"] == 2
    assert report["b_decision"]["failed_or_fallback_samples"] == 2
    assert report["b_decision"]["recommend_standard_fallback"] is True


def test_public_check_failure_fails_closed(tmp_path, monkeypatch) -> None:
    public = _public_report(
        {"file": "P1.pdf", "sha256": "b" * 64, "ok": False, "failures": ["word_boundary 0.5 < 0.98"]}
    )
    public["ok"] = False
    code, report = _run(tmp_path, monkeypatch, public=public)

    assert code == 1
    assert report["status"] == "failed"
    assert report["inputs"]["public_check"]["ok"] is False
    assert "P1.pdf" in _failure_reasons(report)


def test_public_check_requires_check_mode(tmp_path, monkeypatch) -> None:
    public = _public_report()
    public["mode"] = "write"
    code, report = _run(tmp_path, monkeypatch, public=public)

    assert code == 1
    assert report["status"] == "failed"
    assert "mode" in _failure_reasons(report)


def test_private_report_without_global_ok_is_computed_from_documents(tmp_path, monkeypatch) -> None:
    private = _private_report()
    private.pop("ok")
    code, report = _run(tmp_path, monkeypatch, private=private)

    assert code == 0
    assert report["status"] == "passed"
    assert report["inputs"]["private"]["ok"] is True
    assert report["b_decision"]["complete"] is True


def test_private_failed_status_fails_closed(tmp_path, monkeypatch) -> None:
    document = _private_document(status="failed", metrics=[_metric(word_boundary=0.5)])
    code, report = _run(tmp_path, monkeypatch, private=_private_report(document))

    assert code == 1
    assert report["status"] == "failed"
    assert report["inputs"]["private"]["ok"] is False
    assert "status" in _failure_reasons(report)


@pytest.mark.parametrize(
    ("field", "value", "threshold"),
    [("word_boundary", 0.5, 0.98), ("text_recall", 0.5, 0.97), ("table_recall", 0.5, 0.98)],
)
def test_private_metrics_are_recomputed_even_when_status_passed(
    tmp_path, monkeypatch, field: str, value: float, threshold: float
) -> None:
    document = _private_document(metrics=[_metric(**{field: value})])
    code, report = _run(tmp_path, monkeypatch, private=_private_report(document))

    assert code == 1
    assert report["status"] == "failed"
    reasons = _failure_reasons(report)
    assert field in reasons
    assert str(threshold) in reasons


def test_private_non_finite_metric_fails_closed(tmp_path, monkeypatch) -> None:
    document = _private_document(metrics=[_metric(word_boundary=float("nan"))])
    code, report = _run(tmp_path, monkeypatch, private=_private_report(document))

    assert code == 1
    assert "finite number" in _failure_reasons(report)


def test_private_source_pages_mismatch_fails(tmp_path, monkeypatch) -> None:
    document = _private_document(source_pages=2)
    code, report = _run(tmp_path, monkeypatch, private=_private_report(document))

    assert code == 1
    assert "source_pages" in _failure_reasons(report)


def test_private_truncated_metrics_fail(tmp_path, monkeypatch) -> None:
    document = _private_document(metrics_truncated=True)
    code, report = _run(tmp_path, monkeypatch, private=_private_report(document))

    assert code == 1
    assert "truncated" in _failure_reasons(report)


def test_private_failed_pages_and_reasons_fail(tmp_path, monkeypatch) -> None:
    document = _private_document(failed_pages=[1], reason_counts={"text_loss": 1})
    code, report = _run(tmp_path, monkeypatch, private=_private_report(document))

    assert code == 1
    reasons = _failure_reasons(report)
    assert "failed_pages" in reasons
    assert "reason_counts" in reasons


def test_private_unknown_fallback_fails(tmp_path, monkeypatch) -> None:
    code, report = _run(tmp_path, monkeypatch, private=_private_report(_private_document(fallback="slow")))

    assert code == 1
    assert "fallback" in _failure_reasons(report)


def test_private_report_must_be_marked_private(tmp_path, monkeypatch) -> None:
    private = _private_report()
    private["private"] = False
    code, report = _run(tmp_path, monkeypatch, private=private)

    assert code == 1
    assert "private" in _failure_reasons(report)


def test_private_error_entry_fails_without_copying_its_message(tmp_path, monkeypatch) -> None:
    document = _private_document()
    document["error"] = "PRIVATE ERROR DETAIL"
    code, report = _run(tmp_path, monkeypatch, private=_private_report(document))

    assert code == 1
    assert "error" in _failure_reasons(report)
    assert "PRIVATE ERROR DETAIL" not in json.dumps(report, ensure_ascii=False)


def test_e2e_unexpected_failure_fails_closed(tmp_path, monkeypatch) -> None:
    e2e = _e2e_report([(READER_FILE, "expected", "passed"), (FLOW_FILE, "unexpected", "failed")])
    code, report = _run(tmp_path, monkeypatch, e2e=e2e)

    assert code == 1
    assert report["status"] == "failed"
    assert "unexpected" in _failure_reasons(report)
    assert FLOW_FILE in _failure_reasons(report)


def test_e2e_stats_must_match_traversed_tests(tmp_path, monkeypatch) -> None:
    e2e = _e2e_report(stats={"expected": 5})
    code, report = _run(tmp_path, monkeypatch, e2e=e2e)

    assert code == 1
    assert "mismatch" in _failure_reasons(report)


def test_e2e_zero_expected_fails_closed(tmp_path, monkeypatch) -> None:
    e2e = _e2e_report([(READER_FILE, "skipped", "skipped")])
    code, report = _run(tmp_path, monkeypatch, e2e=e2e)

    assert code == 1
    assert "expected" in _failure_reasons(report)


def test_e2e_report_level_errors_fail_closed(tmp_path, monkeypatch) -> None:
    e2e = _e2e_report(errors=[{"message": "boom"}])
    code, report = _run(tmp_path, monkeypatch, e2e=e2e)

    assert code == 1
    assert "error entries" in _failure_reasons(report)


def test_e2e_must_include_a_passing_reader_test(tmp_path, monkeypatch) -> None:
    e2e = _e2e_report([(FLOW_FILE, "expected", "passed")])
    code, report = _run(tmp_path, monkeypatch, e2e=e2e)

    assert code == 1
    assert READER_FILE in _failure_reasons(report)


def test_e2e_reader_test_may_not_be_skipped(tmp_path, monkeypatch) -> None:
    e2e = _e2e_report([(READER_FILE, "expected", "passed"), (READER_FILE, "skipped", "skipped")])
    code, report = _run(tmp_path, monkeypatch, e2e=e2e)

    assert code == 1
    assert "non-passing" in _failure_reasons(report)


def test_bundle_failed_status_fails_closed(tmp_path, monkeypatch) -> None:
    code, report = _run(tmp_path, monkeypatch, bundle=_bundle_report(status="failed"))

    assert code == 1
    assert report["status"] == "failed"
    assert "status" in _failure_reasons(report)


def test_bundle_optional_failed_check_is_recorded_without_override(tmp_path, monkeypatch) -> None:
    bundle = _bundle_report(checks=[{"check": "app_exists", "ok": True}, {"check": "signed", "ok": False}])
    code, report = _run(tmp_path, monkeypatch, bundle=bundle)

    assert code == 0
    assert report["status"] == "passed"
    assert report["inputs"]["bundle"]["failed_checks"] == ["signed"]


def test_bundle_required_check_failure_overrides_a_passed_status(tmp_path, monkeypatch) -> None:
    bundle = _bundle_report(
        status="passed",
        checks=[{"check": "app_exists", "ok": False}, {"check": "signed", "ok": False}],
    )
    code, report = _run(tmp_path, monkeypatch, bundle=bundle)

    assert code == 1
    assert report["status"] == "failed"
    reasons = _failure_reasons(report)
    assert "app_exists" in reasons
    assert "disagrees" in reasons


def test_bundle_status_must_agree_with_checks(tmp_path, monkeypatch) -> None:
    bundle = _bundle_report(status="failed", checks=[{"check": "app_exists", "ok": True}])
    code, report = _run(tmp_path, monkeypatch, bundle=bundle)

    assert code == 1
    assert "disagrees" in _failure_reasons(report)


def test_private_report_ok_false_without_failed_document_fails_closed(tmp_path, monkeypatch) -> None:
    private = _private_report()
    private["ok"] = False
    code, report = _run(tmp_path, monkeypatch, private=private)

    assert code == 1
    assert report["status"] == "failed"
    assert "every document passed" in _failure_reasons(report)
    assert report["b_decision"]["complete"] is False
    assert report["b_decision"]["recommend_standard_fallback"] is None


@pytest.mark.parametrize(
    "bundle",
    [
        _bundle_report(checks=[]),
        _bundle_report(checks=[{"check": "app_exists", "ok": "yes"}]),
        _bundle_report(workflow={}),
    ],
)
def test_bundle_malformed_shapes_fail_closed(tmp_path, monkeypatch, bundle: dict) -> None:
    code, report = _run(tmp_path, monkeypatch, bundle=bundle)

    assert code == 1
    assert report["status"] == "failed"


@pytest.mark.parametrize(
    ("missing_key", "label"),
    [("public", "public_check"), ("private", "private"), ("e2e", "e2e"), ("bundle", "bundle")],
)
def test_missing_input_fails_closed_and_still_writes_report(
    tmp_path, monkeypatch, missing_key: str, label: str
) -> None:
    code, report = _run(tmp_path, monkeypatch, missing=(missing_key,))

    assert code == 1
    assert report is not None
    assert report["status"] == "failed"
    assert report["inputs"][label]["ok"] is False
    assert any("not found" in item["reason"] for item in report["failures"])
    expected_complete = missing_key not in {"public", "private"}
    assert report["b_decision"]["complete"] is expected_complete
    if not expected_complete:
        assert report["b_decision"]["recommend_standard_fallback"] is None


@pytest.mark.parametrize(
    ("bad_key", "label"),
    [("public", "public_check"), ("private", "private"), ("e2e", "e2e"), ("bundle", "bundle")],
)
def test_invalid_json_fails_closed(tmp_path, monkeypatch, bad_key: str, label: str) -> None:
    code, report = _run(tmp_path, monkeypatch, **{bad_key: "{not json"})

    assert code == 1
    assert report["status"] == "failed"
    assert report["inputs"][label]["ok"] is False
    assert "not valid JSON" in _failure_reasons(report)


def test_non_utf8_input_fails_closed(tmp_path, monkeypatch) -> None:
    code, report = _run(tmp_path, monkeypatch, private=b"\xff\xfe\x00")

    assert code == 1
    assert report["status"] == "failed"
    assert "UTF-8" in _failure_reasons(report)


def test_wrong_root_shapes_fail_closed(tmp_path, monkeypatch) -> None:
    code, report = _run(tmp_path, monkeypatch, public=[], private="null", e2e="[]", bundle=[])

    assert code == 1
    assert report["status"] == "failed"
    assert len(report["failures"]) >= 4


def test_output_outside_artifacts_exits_two(tmp_path, monkeypatch) -> None:
    outside = tmp_path / "outside.json"
    code, report = _run(tmp_path, monkeypatch, output=outside)

    assert code == 2
    assert report is None
    assert not outside.exists()


def test_output_must_be_json_under_artifacts(tmp_path, monkeypatch) -> None:
    artifacts = tmp_path / "artifacts"
    monkeypatch.setattr(fidelity_acceptance, "ARTIFACTS", artifacts)
    code = fidelity_acceptance.main(
        [
            "--public-check",
            str(tmp_path / "missing-public.json"),
            "--private",
            str(tmp_path / "missing-private.json"),
            "--e2e",
            str(tmp_path / "missing-e2e.json"),
            "--bundle",
            str(tmp_path / "missing-bundle.json"),
            "--output",
            str(artifacts / "report.txt"),
        ]
    )

    assert code == 2
    assert not (artifacts / "report.txt").exists()


def test_command_line_rejects_golden_output_with_exit_two() -> None:
    golden = ROOT / "fixtures/expected/original_fidelity_golden.json"
    before = golden.read_bytes()
    result = subprocess.run(
        [sys.executable, "scripts/fidelity_acceptance.py", "--output", str(golden)],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 2
    assert "artifacts" in result.stderr
    assert golden.read_bytes() == before
