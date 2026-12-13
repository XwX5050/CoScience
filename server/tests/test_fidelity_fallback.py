from app.parsing.fidelity import choose_fidelity_candidate


def _report(status: str, failed: list[int], score: float, metrics: list[dict] | None = None) -> dict:
    return {"status": status, "failed_pages": failed, "score": score, "metrics": metrics or []}


def _metric(page_index: int, reasons: list[str] | None = None) -> dict:
    return {"page_index": page_index, "reasons": reasons or []}


def test_standard_is_chosen_only_when_better() -> None:
    fast = _report("failed", [5], 0.9)
    standard = _report("passed", [], 1.0, [_metric(5)])
    assert choose_fidelity_candidate(fast, standard) == "standard"
    assert choose_fidelity_candidate(_report("passed", [], 1.0), _report("passed", [], 1.0)) == "fast"
    # The standard result still fails page 3, so it cannot be called an improvement.
    assert choose_fidelity_candidate(_report("failed", [3, 5], 0.6), _report("failed", [5], 0.9)) == "fast"


def test_standard_is_not_chosen_when_it_is_still_worse() -> None:
    assert choose_fidelity_candidate(_report("failed", [3, 5], 0.6), _report("failed", [1, 3, 5], 0.5)) == "fast"
    assert choose_fidelity_candidate(_report("not_applicable", [], 1.0), _report("passed", [], 1.0)) == "standard"


def test_unverified_is_ranked_between_not_applicable_and_failed() -> None:
    assert choose_fidelity_candidate(_report("unverified", [5], 0.9), _report("passed", [], 1.0, [_metric(5)])) == "standard"
    # An unverified standard page did not prove the fast failed page passed.
    assert choose_fidelity_candidate(_report("failed", [5], 0.9), _report("unverified", [5], 0.9)) == "fast"
    assert choose_fidelity_candidate(_report("passed", [], 1.0), _report("unverified", [5], 0.9)) == "fast"


def test_missing_status_never_wins_over_a_failed_candidate() -> None:
    assert choose_fidelity_candidate(_report("failed", [5], 0.9), {}) == "fast"


def test_zero_page_not_applicable_never_beats_failed_fast() -> None:
    fast = {"status": "failed", "failed_pages": [0], "score": 0.0, "source_pages": 1}
    standard = {"status": "not_applicable", "failed_pages": [], "score": 1.0, "source_pages": 0}
    assert choose_fidelity_candidate(fast, standard) == "fast"


def test_standard_must_evaluate_every_fast_failed_page() -> None:
    fast = _report("failed", [1], 0.2)
    skipped = _report("passed", [], 1.0, [_metric(0)])
    assert choose_fidelity_candidate(fast, skipped) == "fast"

    still_failed = _report("failed", [1], 0.9, [_metric(0), _metric(1, ["text_loss"])])
    assert choose_fidelity_candidate(fast, still_failed) == "fast"

    covered = _report("passed", [], 1.0, [_metric(0), _metric(1)])
    assert choose_fidelity_candidate(fast, covered) == "standard"


def test_scan_not_applicable_is_still_persistable() -> None:
    from app.services.documents_persist import _fidelity_failure

    parsed = {"routing": {"fidelity": {"status": "not_applicable", "source_pages": 0, "metrics": []}}}
    assert _fidelity_failure(parsed, "doc_scan") is None
