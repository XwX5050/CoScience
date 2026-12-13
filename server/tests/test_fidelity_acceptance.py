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
CONTROLLED_FILE = "spaced_two_tables.pdf"


def _public_documents() -> list[dict]:
    sources = json.loads((ROOT / "fixtures/open-papers/sources.json").read_text(encoding="utf-8"))
    golden = json.loads((ROOT / "fixtures/expected/original_fidelity_golden.json").read_text(encoding="utf-8"))
    documents = [
        {"file": paper["file"], "sha256": paper["sha256"], "ok": True, "failures": []}
        for paper in sources["papers"]
    ]
    documents.append(
        {
            "file": CONTROLLED_FILE,
            "sha256": golden["observed"][CONTROLLED_FILE]["sha256"],
            "ok": True,
            "failures": [],
        }
    )
    return documents


def _public_report(documents: list[dict] | None = None) -> dict:
    if documents is None:
        documents = _public_documents()
    return {
        "generated_at_utc": "2026-12-13T00:00:00Z",
        "mode": "check",
        "ok": True,
        "documents": list(documents),
    }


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
    sha256: str | None = None,
    page_count: int | None = None,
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
        "metrics_truncated": False,
    }
    if fallback is not None:
        fidelity["fallback"] = fallback
    fidelity.update(fidelity_overrides)
    document = {
        "title": title,
        "page_count": len(metrics) if page_count is None else page_count,
        "parser_version": "4.2.3-adapter-6",
        "fidelity": fidelity,
    }
    if sha256 is not None:
        document["sha256"] = sha256
    return document


def _private_report(*documents: dict, minimum: int = 2) -> dict:
    payloads = list(documents) or [_private_document()]
    while len(payloads) < minimum:
        payloads.append(_private_document())
    documents_by_id = {}
    for index, document in enumerate(payloads):
        if isinstance(document, dict) and not document.get("sha256"):
            document = dict(document)
            document["sha256"] = f"{index + 1:064x}"
        documents_by_id[f"doc{index + 1}"] = document
    return {"private": True, "ok": True, "documents": documents_by_id}


def _e2e_report(
    tests: list[tuple[str, str, str]] | None = None,
    *,
    stats: dict | None = None,
    errors: list | None = None,
    spec_ok: bool | None = None,
    omit_spec_ok: bool = False,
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
        spec = {
            "title": f"case {index}",
            "ok": spec_ok if spec_ok is not None else test_status != "unexpected",
            "tests": [
                {
                    "status": test_status,
                    "expectedStatus": "passed",
                    "results": [{"status": result_status, "errors": []}],
                }
            ],
        }
        if omit_spec_ok:
            spec.pop("ok")
        suite["specs"].append(spec)
    computed = dict(counts)
    if stats:
        computed.update(stats)
    return {"config": {}, "suites": list(suites.values()), "errors": list(errors or []), "stats": computed}


def _e2e_attempt_report(
    attempts: list[tuple[str, list]],
    *,
    test_status: str = "expected",
    spec_ok: bool = True,
    file: str = READER_FILE,
    stats: dict | None = None,
) -> dict:
    counts = {"expected": 0, "unexpected": 0, "flaky": 0, "skipped": 0}
    counts[test_status] += 1
    if stats:
        counts.update(stats)
    suite = {
        "title": pathlib.Path(file).name,
        "file": file,
        "specs": [
            {
                "title": "case",
                "ok": spec_ok,
                "tests": [
                    {
                        "status": test_status,
                        "expectedStatus": "passed",
                        "results": [
                            {"status": status, "errors": errors}
                            for status, errors in attempts
                        ],
                    }
                ],
            }
        ],
    }
    return {"config": {}, "suites": [suite], "errors": [], "stats": counts}


BUNDLE_REQUIRED = sorted(fidelity_acceptance.BUNDLE_REQUIRED_CHECKS)


def _bundle_checks(*, source_mode: str | None = "full") -> list[dict]:
    checks = []
    for name in BUNDLE_REQUIRED:
        check = {"check": name, "ok": True}
        if name == "source_fingerprint" and source_mode is not None:
            check["mode"] = source_mode
        checks.append(check)
    checks.append({"check": "signed", "ok": False})
    return checks


def _bundle_workflow() -> dict:
    return {
        "workflow_executed": True,
        "project_created": True,
        "imported": True,
        "unparsed_ok": True,
        "task_ok": True,
        "page_text_ok": True,
        "summary_ok": True,
        "vector_ok": True,
        "ready": True,
        "unparsed_status": 409,
    }


def _bundle_report(
    *,
    status: str = "passed",
    checks: list[dict] | None = None,
    workflow: dict | None = None,
    skip_app: bool = False,
    skip_provenance: bool = False,
    include_skip_flags: bool = True,
) -> dict:
    report = {
        "app": "CoScience.app",
        "app_size_bytes": 123,
        "skip_app": skip_app,
        "skip_provenance": skip_provenance,
        "checks": checks if checks is not None else _bundle_checks(),
        "workflow": workflow if workflow is not None else _bundle_workflow(),
        "limitations": [],
        "status": status,
    }
    if not include_skip_flags:
        report.pop("skip_app")
        report.pop("skip_provenance")
    return report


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
    private_name: str = "private.json",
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
        "private": private_name,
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


def test_bundle_workflow_matches_producer() -> None:
    from scripts import verify_bundle

    assert fidelity_acceptance.BUNDLE_WORKFLOW_REQUIRED == verify_bundle.WORKFLOW_REQUIRED


def test_reason_codes_match_pdf_router() -> None:
    from app.parsing import pdf_router

    assert fidelity_acceptance.KNOWN_REASON_CODES == pdf_router.REASON_CODES


def test_success_is_computed_from_complete_sample_sets_and_sanitized(tmp_path, monkeypatch) -> None:
    private_document = _private_document(title="PRIVATE SECRET TITLE")
    private_document["name"] = "PRIVATE NAME"
    private_document["path"] = "/private/PRIVATE PATH"
    private_document["fidelity"]["metrics"][0]["missing_examples"] = ["PRIVATE BODY TEXT"]
    code, report = _run(tmp_path, monkeypatch, private=_private_report(private_document))

    assert code == 0
    assert report is not None
    assert report["status"] == "passed"
    assert report["inputs"]["public_check"]["ok"] is True
    assert report["inputs"]["public_check"]["documents"] == 7
    assert report["inputs"]["public_check"]["expected_documents"] == 7
    assert report["inputs"]["private"]["ok"] is True
    assert [document["sample"] for document in report["inputs"]["private"]["documents"]] == [
        "private_1",
        "private_2",
    ]
    assert report["inputs"]["e2e"]["expected"] == 1
    assert report["inputs"]["e2e"]["required_file_passed"] == 1
    assert report["inputs"]["bundle"]["ok"] is True
    assert report["inputs"]["bundle"]["required_checks"] == len(fidelity_acceptance.BUNDLE_REQUIRED_CHECKS)
    assert report["b_decision"]["data_complete"] is True
    assert report["b_decision"]["standard_fallback_documents"] == 0
    assert report["b_decision"]["recommend_standard_fallback"] is False
    assert report["failures"] == []
    serialized = json.dumps(report, ensure_ascii=False)
    assert "PRIVATE SECRET TITLE" not in serialized
    assert "PRIVATE NAME" not in serialized
    assert "PRIVATE PATH" not in serialized
    assert "PRIVATE BODY TEXT" not in serialized
    assert f"{1:064x}" not in serialized
    assert f"{2:064x}" not in serialized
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
    documents = _public_documents()
    documents[0]["ok"] = False
    documents[0]["failures"] = ["word_boundary 0.5 < 0.98"]
    public = _public_report(documents)
    public["ok"] = False
    code, report = _run(tmp_path, monkeypatch, public=public)

    assert code == 1
    assert report["status"] == "failed"
    assert report["inputs"]["public_check"]["ok"] is False
    assert "P1_delayed_sparse_feedback.pdf" in _failure_reasons(report)


def test_public_check_requires_check_mode(tmp_path, monkeypatch) -> None:
    public = _public_report()
    public["mode"] = "write"
    code, report = _run(tmp_path, monkeypatch, public=public)

    assert code == 1
    assert report["status"] == "failed"
    assert "mode" in _failure_reasons(report)


def test_public_check_requires_all_expected_documents(tmp_path, monkeypatch) -> None:
    documents = _public_documents()
    removed = documents.pop()
    code, report = _run(tmp_path, monkeypatch, public=_public_report(documents))

    assert code == 1
    assert report["status"] == "failed"
    assert f"missing expected document: {removed['file']}" in _failure_reasons(report)
    assert report["b_decision"]["data_complete"] is False
    assert report["b_decision"]["recommend_standard_fallback"] is None


def test_public_check_rejects_sha256_mismatch(tmp_path, monkeypatch) -> None:
    documents = _public_documents()
    documents[0]["sha256"] = "0" * 64
    code, report = _run(tmp_path, monkeypatch, public=_public_report(documents))

    assert code == 1
    assert "sha256 mismatch" in _failure_reasons(report)
    assert report["b_decision"]["data_complete"] is False


def test_public_check_rejects_unexpected_document(tmp_path, monkeypatch) -> None:
    documents = _public_documents()
    documents.append({"file": "unexpected.pdf", "sha256": "1" * 64, "ok": True, "failures": []})
    code, report = _run(tmp_path, monkeypatch, public=_public_report(documents))

    assert code == 1
    assert "unexpected document" in _failure_reasons(report)


def test_public_check_rejects_duplicate_document(tmp_path, monkeypatch) -> None:
    documents = _public_documents()
    documents.append(dict(documents[0]))
    code, report = _run(tmp_path, monkeypatch, public=_public_report(documents))

    assert code == 1
    assert "duplicates document" in _failure_reasons(report)


def test_public_check_requires_document_sha256(tmp_path, monkeypatch) -> None:
    documents = _public_documents()
    documents[0].pop("sha256")
    code, report = _run(tmp_path, monkeypatch, public=_public_report(documents))

    assert code == 1
    assert "sha256 mismatch" in _failure_reasons(report)


def test_missing_public_identity_manifest_fails_closed(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(fidelity_acceptance, "PUBLIC_SOURCES", tmp_path / "missing-sources.json")
    code, report = _run(tmp_path, monkeypatch)

    assert code == 1
    assert "public sample sources not found" in _failure_reasons(report)
    assert report["b_decision"]["data_complete"] is False


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("word_boundary", 2.0),
        ("word_boundary", -0.1),
        ("text_recall", 2.0),
        ("table_recall", 2.0),
    ],
)
def test_private_ratios_outside_unit_domain_fail_full_main(
    tmp_path, monkeypatch, field: str, value: float
) -> None:
    code, report = _run(
        tmp_path,
        monkeypatch,
        private=_private_report(
            _private_document(metrics=[_metric(**{field: value})], sha256="a" * 64),
            _private_document(metrics=[_metric(**{field: value})], sha256="b" * 64),
        ),
    )

    assert code == 1
    assert report["status"] == "failed"
    assert report["inputs"]["private"]["ok"] is False
    assert "outside [0,1]" in _failure_reasons(report)
    assert report["b_decision"]["data_complete"] is False
    assert report["b_decision"]["failed_or_fallback_samples"] is None
    assert report["b_decision"]["recommend_standard_fallback"] is None


def test_public_ratios_outside_unit_domain_fail_full_main(tmp_path, monkeypatch) -> None:
    documents = _public_documents()
    documents[0]["fidelity"] = {
        "status": "passed",
        "metrics": [_metric(word_boundary=2.0)],
    }
    code, report = _run(tmp_path, monkeypatch, public=_public_report(documents))

    assert code == 1
    assert report["status"] == "failed"
    assert report["inputs"]["public_check"]["ok"] is False
    assert "outside [0,1]" in _failure_reasons(report)
    assert report["b_decision"]["data_complete"] is False


def test_private_unknown_metric_reason_fails_and_blocks_b(tmp_path, monkeypatch) -> None:
    code, report = _run(
        tmp_path,
        monkeypatch,
        private=_private_report(
            _private_document(metrics=[_metric(reasons=["PRIVATE REASON"])], sha256="a" * 64),
            _private_document(metrics=[_metric(reasons=["PRIVATE REASON"])], sha256="b" * 64),
        ),
    )

    assert code == 1
    assert "unknown reason code" in _failure_reasons(report)
    assert "PRIVATE REASON" not in json.dumps(report, ensure_ascii=False)
    assert report["b_decision"]["data_complete"] is False
    assert report["b_decision"]["failed_or_fallback_samples"] is None
    assert report["b_decision"]["recommend_standard_fallback"] is None


def test_private_non_string_metric_reason_fails_and_blocks_b(tmp_path, monkeypatch) -> None:
    code, report = _run(
        tmp_path,
        monkeypatch,
        private=_private_report(
            _private_document(
                metrics=[_metric(reasons=[{"unexpected": "PRIVATE REASON"}])],
                sha256="a" * 64,
            ),
            _private_document(
                metrics=[_metric(reasons=[{"unexpected": "PRIVATE REASON"}])],
                sha256="b" * 64,
            ),
        ),
    )

    assert code == 1
    assert "non-string entry" in _failure_reasons(report)
    assert "PRIVATE REASON" not in json.dumps(report, ensure_ascii=False)
    assert report["b_decision"]["data_complete"] is False
    assert report["b_decision"]["failed_or_fallback_samples"] is None
    assert report["b_decision"]["recommend_standard_fallback"] is None


def test_private_missing_metric_reasons_fails_and_blocks_b(tmp_path, monkeypatch) -> None:
    document = _private_document()
    document["fidelity"]["metrics"][0].pop("reasons")
    code, report = _run(tmp_path, monkeypatch, private=_private_report(document))

    assert code == 1
    assert "reasons is missing" in _failure_reasons(report)
    assert report["b_decision"]["data_complete"] is False
    assert report["b_decision"]["recommend_standard_fallback"] is None


def test_private_non_list_metric_reasons_fails_and_blocks_b(tmp_path, monkeypatch) -> None:
    code, report = _run(
        tmp_path,
        monkeypatch,
        private=_private_report(_private_document(metrics=[_metric(reasons="word_glue")])),
    )

    assert code == 1
    assert "reasons is not a list" in _failure_reasons(report)
    assert report["b_decision"]["data_complete"] is False
    assert report["b_decision"]["recommend_standard_fallback"] is None


def test_two_known_metric_reasons_still_drive_b(tmp_path, monkeypatch) -> None:
    code, report = _run(
        tmp_path,
        monkeypatch,
        private=_private_report(
            _private_document(metrics=[_metric(reasons=["word_glue"])], sha256="a" * 64),
            _private_document(metrics=[_metric(reasons=["text_loss"])], sha256="b" * 64),
        ),
    )

    assert code == 1
    assert report["inputs"]["private"]["valid"] is True
    assert report["b_decision"]["data_complete"] is True
    assert report["b_decision"]["failed_or_fallback_samples"] == 2
    assert report["b_decision"]["recommend_standard_fallback"] is True


def test_public_unknown_metric_reason_fails_full_main(tmp_path, monkeypatch) -> None:
    documents = _public_documents()
    documents[0]["fidelity"] = {
        "status": "passed",
        "metrics": [_metric(reasons=["PRIVATE REASON"])],
    }
    code, report = _run(tmp_path, monkeypatch, public=_public_report(documents))

    assert code == 1
    assert report["status"] == "failed"
    assert "unknown reason code" in _failure_reasons(report)
    assert "PRIVATE REASON" not in json.dumps(report, ensure_ascii=False)


def test_private_failed_status_fails_closed(tmp_path, monkeypatch) -> None:
    document = _private_document(status="failed", metrics=[_metric(word_boundary=0.5)])
    code, report = _run(tmp_path, monkeypatch, private=_private_report(document))

    assert code == 1
    assert report["status"] == "failed"
    assert report["inputs"]["private"]["ok"] is False
    assert "private_1" in _failure_reasons(report)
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


def test_private_source_pages_is_required(tmp_path, monkeypatch) -> None:
    document = _private_document()
    document["fidelity"].pop("source_pages")
    code, report = _run(tmp_path, monkeypatch, private=_private_report(document))

    assert code == 1
    assert "source_pages is missing" in _failure_reasons(report)


def test_private_metrics_truncated_is_required(tmp_path, monkeypatch) -> None:
    document = _private_document()
    document["fidelity"].pop("metrics_truncated")
    code, report = _run(tmp_path, monkeypatch, private=_private_report(document))

    assert code == 1
    assert "metrics_truncated is missing" in _failure_reasons(report)


def test_private_truncated_metrics_fail(tmp_path, monkeypatch) -> None:
    document = _private_document(metrics_truncated=True)
    code, report = _run(tmp_path, monkeypatch, private=_private_report(document))

    assert code == 1
    assert "truncated" in _failure_reasons(report)
    assert report["b_decision"]["data_complete"] is False
    assert report["b_decision"]["failed_or_fallback_samples"] is None
    assert report["b_decision"]["recommend_standard_fallback"] is None


def test_two_truncated_documents_do_not_drive_b(tmp_path, monkeypatch) -> None:
    code, report = _run(
        tmp_path,
        monkeypatch,
        private=_private_report(
            _private_document(metrics_truncated=True, sha256="a" * 64),
            _private_document(metrics_truncated=True, sha256="b" * 64),
        ),
    )

    assert code == 1
    assert report["b_decision"]["data_complete"] is False
    assert report["b_decision"]["failed_or_fallback_samples"] is None
    assert report["b_decision"]["recommend_standard_fallback"] is None


@pytest.mark.parametrize("field", ["word_boundary", "text_recall", "table_recall"])
def test_private_metric_keys_are_required(tmp_path, monkeypatch, field: str) -> None:
    document = _private_document()
    document["fidelity"]["metrics"][0].pop(field)
    code, report = _run(tmp_path, monkeypatch, private=_private_report(document))

    assert code == 1
    assert f"{field} is missing" in _failure_reasons(report)


def test_private_metric_with_all_gate_fields_missing_fails(tmp_path, monkeypatch) -> None:
    document = _private_document()
    metric = document["fidelity"]["metrics"][0]
    for field in ("word_boundary", "text_recall", "table_recall"):
        metric.pop(field)
    code, report = _run(tmp_path, monkeypatch, private=_private_report(document))

    assert code == 1
    reasons = _failure_reasons(report)
    assert "word_boundary is missing" in reasons
    assert "text_recall is missing" in reasons
    assert "table_recall is missing" in reasons


def test_private_explicit_null_metric_values_are_accepted(tmp_path, monkeypatch) -> None:
    document = _private_document(
        metrics=[_metric(word_boundary=None, text_recall=None, table_recall=None)]
    )
    code, report = _run(tmp_path, monkeypatch, private=_private_report(document))

    assert code == 0
    assert report["status"] == "passed"


def test_private_source_pages_mismatch_fails(tmp_path, monkeypatch) -> None:
    document = _private_document(source_pages=2)
    code, report = _run(tmp_path, monkeypatch, private=_private_report(document))

    assert code == 1
    assert "source_pages" in _failure_reasons(report)
    assert report["b_decision"]["data_complete"] is False
    assert report["b_decision"]["recommend_standard_fallback"] is None


def test_two_source_pages_mismatches_do_not_drive_b(tmp_path, monkeypatch) -> None:
    code, report = _run(
        tmp_path,
        monkeypatch,
        private=_private_report(
            _private_document(source_pages=2, sha256="a" * 64),
            _private_document(source_pages=2, sha256="b" * 64),
        ),
    )

    assert code == 1
    assert report["b_decision"]["data_complete"] is False
    assert report["b_decision"]["failed_or_fallback_samples"] is None
    assert report["b_decision"]["recommend_standard_fallback"] is None


def test_private_duplicate_page_coverage_fails(tmp_path, monkeypatch) -> None:
    document = _private_document(metrics=[_metric(page_index=0), _metric(page_index=0)])
    code, report = _run(tmp_path, monkeypatch, private=_private_report(document))

    assert code == 1
    assert "duplicate metric coverage" in _failure_reasons(report)


def test_private_page_outside_page_count_fails(tmp_path, monkeypatch) -> None:
    document = _private_document(metrics=[_metric(page_index=1)], page_count=1)
    code, report = _run(tmp_path, monkeypatch, private=_private_report(document))

    assert code == 1
    assert "outside page_count" in _failure_reasons(report)


def test_private_failed_pages_and_reasons_fail(tmp_path, monkeypatch) -> None:
    document = _private_document(failed_pages=[1], reason_counts={"text_loss": 1})
    code, report = _run(tmp_path, monkeypatch, private=_private_report(document))

    assert code == 1
    reasons = _failure_reasons(report)
    assert "failed_pages" in reasons
    assert "reason_counts" in reasons


def test_private_unknown_fallback_fails(tmp_path, monkeypatch) -> None:
    code, report = _run(
        tmp_path,
        monkeypatch,
        private=_private_report(_private_document(fallback="PRIVATE TITLE")),
    )

    assert code == 1
    assert "fallback" in _failure_reasons(report)
    assert "PRIVATE TITLE" not in json.dumps(report, ensure_ascii=False)


def test_private_status_value_is_not_echoed(tmp_path, monkeypatch) -> None:
    code, report = _run(
        tmp_path,
        monkeypatch,
        private=_private_report(_private_document(status="PRIVATE TITLE")),
    )

    assert code == 1
    assert "status" in _failure_reasons(report)
    assert "PRIVATE TITLE" not in json.dumps(report, ensure_ascii=False)
    assert report["b_decision"]["data_complete"] is False
    assert report["b_decision"]["recommend_standard_fallback"] is None


def test_unknown_fidelity_statuses_do_not_drive_b(tmp_path, monkeypatch) -> None:
    code, report = _run(
        tmp_path,
        monkeypatch,
        private=_private_report(
            _private_document(status="mystery", sha256="a" * 64),
            _private_document(status="mystery", sha256="b" * 64),
        ),
    )

    assert code == 1
    assert report["b_decision"]["data_complete"] is False
    assert report["b_decision"]["failed_or_fallback_samples"] is None
    assert report["b_decision"]["recommend_standard_fallback"] is None


def test_private_unknown_reason_code_is_not_echoed(tmp_path, monkeypatch) -> None:
    document = _private_document(reason_counts={"PRIVATE TITLE": 1})
    code, report = _run(tmp_path, monkeypatch, private=_private_report(document))

    assert code == 1
    assert "unknown codes" in _failure_reasons(report)
    assert "PRIVATE TITLE" not in json.dumps(report, ensure_ascii=False)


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


def test_private_requires_at_least_two_distinct_documents(tmp_path, monkeypatch) -> None:
    code, report = _run(tmp_path, monkeypatch, private=_private_report(_private_document(), minimum=1))

    assert code == 1
    assert report["status"] == "failed"
    assert "at least 2 distinct documents" in _failure_reasons(report)
    assert report["b_decision"]["data_complete"] is False
    assert report["b_decision"]["recommend_standard_fallback"] is None


def test_private_duplicate_document_identity_fails(tmp_path, monkeypatch) -> None:
    document = _private_document(sha256="e" * 64)
    code, report = _run(
        tmp_path,
        monkeypatch,
        private=_private_report(document, _private_document(sha256="e" * 64)),
    )

    assert code == 1
    assert "duplicate document identity" in _failure_reasons(report)
    assert report["b_decision"]["data_complete"] is False


def test_private_missing_sha256_fails_and_blocks_b(tmp_path, monkeypatch) -> None:
    private = _private_report(_private_document(), _private_document())
    for document in private["documents"].values():
        document.pop("sha256")
    code, report = _run(tmp_path, monkeypatch, private=private)

    assert code == 1
    assert "sha256 is missing or invalid" in _failure_reasons(report)
    assert report["b_decision"]["data_complete"] is False
    assert report["b_decision"]["failed_or_fallback_samples"] is None
    assert report["b_decision"]["recommend_standard_fallback"] is None


def test_private_missing_sha256_with_fallback_does_not_pick_b(tmp_path, monkeypatch) -> None:
    private = _private_report(
        _private_document(fallback="standard"),
        _private_document(fallback="standard"),
    )
    for document in private["documents"].values():
        document.pop("sha256")
    code, report = _run(tmp_path, monkeypatch, private=private)

    assert code == 1
    assert report["b_decision"]["data_complete"] is False
    assert report["b_decision"]["standard_fallback_documents"] is None
    assert report["b_decision"]["recommend_standard_fallback"] is None


def test_private_invalid_sha256_fails_and_blocks_b(tmp_path, monkeypatch) -> None:
    private = _private_report(_private_document(), _private_document())
    private["documents"]["doc1"]["sha256"] = "not-a-sha"
    private["documents"]["doc2"]["sha256"] = "A" * 64
    code, report = _run(tmp_path, monkeypatch, private=private)

    assert code == 1
    assert "sha256 is missing or invalid" in _failure_reasons(report)
    assert report["b_decision"]["data_complete"] is False
    assert report["b_decision"]["recommend_standard_fallback"] is None


def test_private_duplicate_sha256_with_fallback_does_not_pick_b(tmp_path, monkeypatch) -> None:
    code, report = _run(
        tmp_path,
        monkeypatch,
        private=_private_report(
            _private_document(fallback="standard", sha256="a" * 64),
            _private_document(fallback="standard", sha256="a" * 64),
        ),
    )

    assert code == 1
    assert "duplicate document identity" in _failure_reasons(report)
    assert report["b_decision"]["data_complete"] is False
    assert report["b_decision"]["standard_fallback_documents"] is None
    assert report["b_decision"]["failed_or_fallback_samples"] is None
    assert report["b_decision"]["recommend_standard_fallback"] is None


@pytest.mark.parametrize("mode", ["missing", "null"])
def test_private_missing_page_count_with_out_of_range_page_fails(
    tmp_path, monkeypatch, mode: str
) -> None:
    private = _private_report(_private_document(), _private_document())
    for document in private["documents"].values():
        if mode == "missing":
            document.pop("page_count")
        else:
            document["page_count"] = None
        document["fidelity"]["metrics"] = [_metric(page_index=999)]
        document["fidelity"]["source_pages"] = 1
    code, report = _run(tmp_path, monkeypatch, private=private)

    assert code == 1
    assert "page_count is missing or invalid" in _failure_reasons(report)
    assert report["b_decision"]["data_complete"] is False
    assert report["b_decision"]["recommend_standard_fallback"] is None


def test_two_known_failed_statuses_still_drive_b(tmp_path, monkeypatch) -> None:
    code, report = _run(
        tmp_path,
        monkeypatch,
        private=_private_report(
            _private_document(status="failed", sha256="a" * 64),
            _private_document(status="failed", sha256="b" * 64),
        ),
    )

    assert code == 1
    assert report["b_decision"]["data_complete"] is True
    assert report["b_decision"]["failed_or_fallback_samples"] == 2
    assert report["b_decision"]["recommend_standard_fallback"] is True


def test_two_real_gate_failures_drive_b(tmp_path, monkeypatch) -> None:
    code, report = _run(
        tmp_path,
        monkeypatch,
        private=_private_report(
            _private_document(metrics=[_metric(word_boundary=0.5)], sha256="a" * 64),
            _private_document(metrics=[_metric(word_boundary=0.5)], sha256="b" * 64),
        ),
    )

    assert code == 1
    assert report["b_decision"]["data_complete"] is True
    assert report["b_decision"]["failed_or_fallback_samples"] == 2
    assert report["b_decision"]["recommend_standard_fallback"] is True


def test_private_list_form_uses_positional_labels_without_echoing_identifiers(
    tmp_path, monkeypatch
) -> None:
    failed = _private_document(status="failed", sha256="e" * 64)
    failed.update(
        {
            "file": "PRIVATE TITLE.pdf",
            "name": "PRIVATE NAME",
            "path": "/private/PRIVATE PATH",
            "title": "PRIVATE TITLE",
        }
    )
    private = {
        "private": True,
        "ok": True,
        "documents": [failed, _private_document(sha256="f" * 64)],
    }
    code, report = _run(tmp_path, monkeypatch, private=private)

    assert code == 1
    serialized = json.dumps(report, ensure_ascii=False)
    assert "PRIVATE TITLE" not in serialized
    assert "PRIVATE NAME" not in serialized
    assert "PRIVATE PATH" not in serialized
    assert report["inputs"]["private"]["documents"][0]["sample"] == "private_1"
    assert report["inputs"]["private"]["failed_documents"] == ["private_1"]
    assert "private_1" in _failure_reasons(report)


def test_private_input_filename_is_not_echoed(tmp_path, monkeypatch) -> None:
    code, report = _run(
        tmp_path,
        monkeypatch,
        private_name="PRIVATE TITLE.pdf",
        missing=("private",),
    )

    assert code == 1
    assert report["inputs"]["private"]["path"] == "private report"
    assert "PRIVATE TITLE" not in json.dumps(report, ensure_ascii=False)


def test_private_report_without_global_ok_is_computed_from_documents(tmp_path, monkeypatch) -> None:
    private = _private_report()
    private.pop("ok")
    code, report = _run(tmp_path, monkeypatch, private=private)

    assert code == 0
    assert report["status"] == "passed"
    assert report["inputs"]["private"]["ok"] is True
    assert report["b_decision"]["data_complete"] is True


def test_private_report_ok_false_without_failed_document_fails_closed(tmp_path, monkeypatch) -> None:
    private = _private_report()
    private["ok"] = False
    code, report = _run(tmp_path, monkeypatch, private=private)

    assert code == 1
    assert report["status"] == "failed"
    assert "every document passed" in _failure_reasons(report)
    assert report["b_decision"]["data_complete"] is False
    assert report["b_decision"]["recommend_standard_fallback"] is None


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


def test_e2e_spec_ok_false_fails_even_when_tests_passed(tmp_path, monkeypatch) -> None:
    e2e = _e2e_report([(READER_FILE, "expected", "passed")], spec_ok=False)
    code, report = _run(tmp_path, monkeypatch, e2e=e2e)

    assert code == 1
    assert "spec explicitly failed" in _failure_reasons(report)


def test_e2e_spec_ok_is_required(tmp_path, monkeypatch) -> None:
    e2e = _e2e_report([(READER_FILE, "expected", "passed")], omit_spec_ok=True)
    code, report = _run(tmp_path, monkeypatch, e2e=e2e)

    assert code == 1
    assert "ok is not a boolean" in _failure_reasons(report)


def test_e2e_spec_ok_true_must_not_disagree_with_failed_test(tmp_path, monkeypatch) -> None:
    e2e = _e2e_report(
        [(READER_FILE, "expected", "passed"), (FLOW_FILE, "unexpected", "failed")],
        spec_ok=True,
    )
    code, report = _run(tmp_path, monkeypatch, e2e=e2e)

    assert code == 1
    assert "spec ok disagrees" in _failure_reasons(report)


def test_e2e_early_failed_attempt_cannot_be_erased_by_late_pass(tmp_path, monkeypatch) -> None:
    e2e = _e2e_attempt_report(
        [
            ("failed", [{"message": "M42_EXPLICIT_E2E_FAILURE"}]),
            ("passed", []),
        ]
    )
    code, report = _run(tmp_path, monkeypatch, e2e=e2e)

    assert code == 1
    assert report["status"] == "failed"
    assert report["inputs"]["e2e"]["ok"] is False
    assert report["inputs"]["e2e"]["valid"] is False
    assert report["inputs"]["e2e"]["required_file_passed"] == 0
    reasons = _failure_reasons(report)
    assert "non-passing attempt" in reasons
    assert "errors in an attempt" in reasons
    assert "M42_EXPLICIT_E2E_FAILURE" not in json.dumps(report, ensure_ascii=False)


def test_e2e_early_attempt_errors_cannot_be_erased_by_late_pass(tmp_path, monkeypatch) -> None:
    e2e = _e2e_attempt_report(
        [
            ("passed", [{"message": "M42_EXPLICIT_E2E_FAILURE"}]),
            ("passed", []),
        ]
    )
    code, report = _run(tmp_path, monkeypatch, e2e=e2e)

    assert code == 1
    assert "errors in an attempt" in _failure_reasons(report)
    assert report["inputs"]["e2e"]["required_file_passed"] == 0
    assert "M42_EXPLICIT_E2E_FAILURE" not in json.dumps(report, ensure_ascii=False)


def test_e2e_expected_test_with_early_skipped_attempt_fails(tmp_path, monkeypatch) -> None:
    e2e = _e2e_attempt_report([("skipped", []), ("passed", [])])
    code, report = _run(tmp_path, monkeypatch, e2e=e2e)

    assert code == 1
    assert "non-passing attempts" in _failure_reasons(report)
    assert report["inputs"]["e2e"]["required_file_passed"] == 0


def test_e2e_flaky_retry_fails_acceptance(tmp_path, monkeypatch) -> None:
    e2e = _e2e_attempt_report(
        [("failed", []), ("passed", [])],
        test_status="flaky",
    )
    code, report = _run(tmp_path, monkeypatch, e2e=e2e)

    assert code == 1
    reasons = _failure_reasons(report)
    assert "stats.flaky" in reasons
    assert "non-passing attempt" in reasons
    assert report["inputs"]["e2e"]["required_file_passed"] == 0


def test_e2e_invalid_attempt_status_fails_acceptance(tmp_path, monkeypatch) -> None:
    e2e = _e2e_attempt_report([("mystery", [])])
    code, report = _run(tmp_path, monkeypatch, e2e=e2e)

    assert code == 1
    assert "attempt status is invalid" in _failure_reasons(report)
    assert report["inputs"]["e2e"]["valid"] is False


def test_e2e_32_single_attempt_passes_remain_compatible(tmp_path, monkeypatch) -> None:
    tests = [(READER_FILE, "expected", "passed")] + [
        (FLOW_FILE, "expected", "passed") for _ in range(31)
    ]
    code, report = _run(tmp_path, monkeypatch, e2e=_e2e_report(tests))

    assert code == 0
    assert report["status"] == "passed"
    assert report["inputs"]["e2e"]["expected"] == 32
    assert report["inputs"]["e2e"]["tests"] == 32
    assert report["inputs"]["e2e"]["required_file_passed"] == 1


def test_bundle_optional_failed_check_is_recorded_without_override(tmp_path, monkeypatch) -> None:
    bundle = _bundle_report()
    code, report = _run(tmp_path, monkeypatch, bundle=bundle)

    assert code == 0
    assert report["status"] == "passed"
    assert report["inputs"]["bundle"]["failed_checks"] == ["signed"]


def test_bundle_required_check_failure_fails(tmp_path, monkeypatch) -> None:
    checks = _bundle_checks()
    for check in checks:
        if check["check"] == "app_exists":
            check["ok"] = False
    code, report = _run(tmp_path, monkeypatch, bundle=_bundle_report(checks=checks))

    assert code == 1
    assert report["status"] == "failed"
    assert "app_exists" in _failure_reasons(report)


def test_bundle_unexpected_failed_check_is_not_ignored(tmp_path, monkeypatch) -> None:
    checks = _bundle_checks()
    checks.append({"check": "unexpected_extra", "ok": False})
    code, report = _run(tmp_path, monkeypatch, bundle=_bundle_report(checks=checks))

    assert code == 1
    assert "unexpected_extra" in _failure_reasons(report)


def test_bundle_rejects_skip_app(tmp_path, monkeypatch) -> None:
    code, report = _run(tmp_path, monkeypatch, bundle=_bundle_report(skip_app=True))

    assert code == 1
    assert "skip_app" in _failure_reasons(report)


def test_bundle_rejects_skip_provenance(tmp_path, monkeypatch) -> None:
    checks = _bundle_checks(source_mode="skipped")
    for check in checks:
        if check["check"] == "source_fingerprint":
            check["skipped"] = True
    code, report = _run(
        tmp_path,
        monkeypatch,
        bundle=_bundle_report(checks=checks, skip_provenance=True),
    )

    assert code == 1
    reasons = _failure_reasons(report)
    assert "skip_provenance" in reasons
    assert "was skipped" in reasons


def test_bundle_rejects_skipped_required_check(tmp_path, monkeypatch) -> None:
    checks = _bundle_checks()
    for check in checks:
        if check["check"] == "app_exists":
            check["skipped"] = True
    code, report = _run(tmp_path, monkeypatch, bundle=_bundle_report(checks=checks))

    assert code == 1
    assert "app_exists was skipped" in _failure_reasons(report)


def test_bundle_requires_every_known_check(tmp_path, monkeypatch) -> None:
    checks = [check for check in _bundle_checks() if check["check"] != "ai_runtime_identity"]
    code, report = _run(tmp_path, monkeypatch, bundle=_bundle_report(checks=checks))

    assert code == 1
    assert "missing required checks" in _failure_reasons(report)
    assert "ai_runtime_identity" in _failure_reasons(report)


def test_bundle_requires_full_source_fingerprint_mode(tmp_path, monkeypatch) -> None:
    code, report = _run(
        tmp_path,
        monkeypatch,
        bundle=_bundle_report(checks=_bundle_checks(source_mode="skipped")),
    )

    assert code == 1
    assert "source_fingerprint mode" in _failure_reasons(report)


def test_bundle_requires_workflow_values(tmp_path, monkeypatch) -> None:
    workflow = _bundle_workflow()
    workflow.pop("vector_ok")
    code, report = _run(tmp_path, monkeypatch, bundle=_bundle_report(workflow=workflow))

    assert code == 1
    assert "vector_ok" in _failure_reasons(report)


def test_bundle_rejects_workflow_error_without_echoing_it(tmp_path, monkeypatch) -> None:
    workflow = _bundle_workflow()
    workflow["error"] = "PRIVATE WORKFLOW ERROR"
    code, report = _run(tmp_path, monkeypatch, bundle=_bundle_report(workflow=workflow))

    assert code == 1
    assert "workflow recorded an error" in _failure_reasons(report)
    assert "PRIVATE WORKFLOW ERROR" not in json.dumps(report, ensure_ascii=False)


def test_bundle_status_must_agree_with_required_checks(tmp_path, monkeypatch) -> None:
    code, report = _run(tmp_path, monkeypatch, bundle=_bundle_report(status="failed"))

    assert code == 1
    assert "disagrees" in _failure_reasons(report)


def test_bundle_requires_skip_flags(tmp_path, monkeypatch) -> None:
    code, report = _run(
        tmp_path,
        monkeypatch,
        bundle=_bundle_report(include_skip_flags=False),
    )

    assert code == 1
    reasons = _failure_reasons(report)
    assert "skip_app" in reasons
    assert "skip_provenance" in reasons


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
    assert report["b_decision"]["data_complete"] is expected_complete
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


def test_predictable_temp_symlink_cannot_escape_artifacts(tmp_path, monkeypatch) -> None:
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    outside = tmp_path / "outside.json"
    outside.write_text("SAFE", encoding="utf-8")
    predictable = artifacts / ".original-fidelity-acceptance.json.tmp"
    predictable.symlink_to(outside)

    code, report = _run(tmp_path, monkeypatch)

    assert code == 0
    assert report["status"] == "passed"
    assert outside.read_text(encoding="utf-8") == "SAFE"
    assert (artifacts / "original-fidelity-acceptance.json").is_file()


def test_output_target_symlink_escape_is_rejected(tmp_path, monkeypatch) -> None:
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    outside = tmp_path / "outside.json"
    outside.write_text("SAFE", encoding="utf-8")
    target = artifacts / "report.json"
    target.symlink_to(outside)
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
            str(target),
        ]
    )

    assert code == 2
    assert outside.read_text(encoding="utf-8") == "SAFE"


def test_write_failure_cleans_temporary_file(tmp_path, monkeypatch) -> None:
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    target = artifacts / "report.json"

    def fail_replace(_source: pathlib.Path, _target: pathlib.Path) -> None:
        raise OSError("replace failed")

    monkeypatch.setattr(fidelity_acceptance.os, "replace", fail_replace)

    with pytest.raises(OSError):
        fidelity_acceptance._write_report(target, {"status": "failed"})

    assert not target.exists()
    assert not [path for path in artifacts.iterdir() if path.name.endswith(".tmp")]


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
