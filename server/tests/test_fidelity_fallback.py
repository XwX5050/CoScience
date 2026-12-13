from app.parsing.fidelity import choose_fidelity_candidate


def _report(status: str, failed: list[int], score: float) -> dict:
    return {"status": status, "failed_pages": failed, "score": score}


def test_standard_is_chosen_only_when_better() -> None:
    assert choose_fidelity_candidate(_report("failed", [5], 0.9), _report("passed", [], 1.0)) == "standard"
    assert choose_fidelity_candidate(_report("passed", [], 1.0), _report("passed", [], 1.0)) == "fast"
    assert choose_fidelity_candidate(_report("failed", [3, 5], 0.6), _report("failed", [5], 0.9)) == "standard"


def test_standard_is_not_chosen_when_it_is_still_worse() -> None:
    assert choose_fidelity_candidate(_report("failed", [3, 5], 0.6), _report("failed", [1, 3, 5], 0.5)) == "fast"
    assert choose_fidelity_candidate(_report("not_applicable", [], 1.0), _report("passed", [], 1.0)) == "standard"


def test_unverified_is_ranked_between_not_applicable_and_failed() -> None:
    assert choose_fidelity_candidate(_report("unverified", [5], 0.9), _report("passed", [], 1.0)) == "standard"
    assert choose_fidelity_candidate(_report("failed", [5], 0.9), _report("unverified", [5], 0.9)) == "standard"
    assert choose_fidelity_candidate(_report("passed", [], 1.0), _report("unverified", [5], 0.9)) == "fast"


def test_missing_status_never_wins_over_a_failed_candidate() -> None:
    assert choose_fidelity_candidate(_report("failed", [5], 0.9), {}) == "fast"


def test_zero_page_not_applicable_never_beats_failed_fast() -> None:
    fast = {"status": "failed", "failed_pages": [0], "score": 0.0, "source_pages": 1}
    standard = {"status": "not_applicable", "failed_pages": [], "score": 1.0, "source_pages": 0}
    assert choose_fidelity_candidate(fast, standard) == "fast"
