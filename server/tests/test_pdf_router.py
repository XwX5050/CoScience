"""Pure initial routing tests (design §5-6)."""

from __future__ import annotations

from app.parsing.pdf_probe import PageProbe
from app.parsing.pdf_router import (
    MAX_CHUNKS_PER_DOC,
    GateBlock,
    PageScore,
    _table_gate_reason,
    arbitrate,
    arbitrate_visual_sample,
    classify_probe,
    initial_plan,
    page_range_for,
)


def probe(alnum: int, image_area: float, *, page_index: int = 0, rotation: int = 0) -> PageProbe:
    return PageProbe(
        page_index=page_index,
        width=612.0,
        height=792.0,
        rotation=rotation,
        char_count=alnum,
        max_image_area=image_area,
        image_count=1 if image_area else 0,
    )


def test_router_never_uses_document_average_for_mixed_scan() -> None:
    plan = initial_plan([probe(120, 0.0), probe(80, 0.0), probe(0, 0.92)])

    assert plan.page_routes == ("native", "native", "ocr")
    assert plan.document_route == "tiered"
    assert [(group.pages, group.tier, group.parse_mode) for group in plan.groups] == [
        ((0, 1), "flash", "txt"),
        ((2,), "basic", "auto"),
    ]


def test_any_rotated_page_routes_the_whole_document_to_rotated() -> None:
    plan = initial_plan([probe(120, 0.0), probe(120, 0.0, page_index=1, rotation=90)])

    assert plan.document_route == "rotated"
    assert plan.page_routes == ("rotated", "rotated")
    assert plan.reasons[0] == ("rotated_document",)
    assert len(plan.groups) == 1
    assert plan.groups[0].tier == "standard"
    assert plan.groups[0].parse_mode == "ocr"


def test_scan_dominant_document_routes_whole_document_to_ocr() -> None:
    plan = initial_plan([probe(0, 0.9), probe(0, 0.8, page_index=1), probe(120, 0.0, page_index=2)])

    assert plan.document_route == "scan"
    assert plan.page_routes == ("ocr", "ocr", "ocr")
    assert plan.scan_dominant is True
    assert [(group.pages, group.tier, group.parse_mode) for group in plan.groups] == [((0, 1, 2), "basic", "auto")]


def test_sparse_and_blank_pages_do_not_become_native() -> None:
    sparse = classify_probe(probe(10, 0.3))
    blank = classify_probe(probe(0, 0.0))
    scan = classify_probe(probe(0, 0.3))

    assert sparse.kind == "sparse"
    assert blank.kind == "blank"
    assert scan.kind == "scan"

    plan = initial_plan([probe(10, 0.3), probe(0, 0.0, page_index=1), probe(0, 0.3, page_index=2)])
    assert plan.page_routes == ("ocr", "unavailable", "ocr")
    assert plan.reasons[0] == ("sparse_text",)
    assert plan.reasons[1] == ("blank_page",)
    assert plan.reasons[2] == ("scan_page",)


def test_too_many_groups_merge_into_one_basic_group() -> None:
    probes = []
    for index in range(MAX_CHUNKS_PER_DOC + 1):
        probes.append(probe(120 if index % 2 == 0 else 0, 0.0 if index % 2 == 0 else 0.9, page_index=index))

    plan = initial_plan(probes)

    assert len(plan.groups) == 1
    assert plan.groups[0].tier == "basic"
    assert plan.groups[0].parse_mode == "auto"
    assert len(plan.groups[0].pages) == MAX_CHUNKS_PER_DOC + 1


def test_all_unavailable_pages_produce_a_degraded_plan() -> None:
    plan = initial_plan([probe(0, 0.0), probe(0, 0.1, page_index=1)])

    assert plan.document_route == "degraded"
    assert plan.page_routes == ("unavailable", "unavailable")
    assert plan.groups == ()


def test_page_range_helper_is_one_based() -> None:
    from docvortex.document.page_range import parse_page_range

    assert parse_page_range("2-3", 3) == [1, 2]
    assert page_range_for([1, 2]) == "2-3"
    assert page_range_for([0, 2]) == "1,3"


def _score(**overrides: object) -> PageScore:
    values: dict[str, object] = {
        "recall": None,
        "body_chars": 100,
        "table_chars": 0,
        "equation_chars": 0,
        "caption_chars": 0,
        "content_chars": 100,
        "order_violations": 0,
        "bbox_invalid": 0,
        "tables": 0,
        "nonempty_tables": 0,
        "equations": 0,
        "nonempty_equations": 0,
        "alnum_chars": 100,
    }
    values.update(overrides)
    return PageScore(**values)  # type: ignore[arg-type]


def test_empty_equation_resolved_by_reclassification_wins_arbitration() -> None:
    # flash swallowed a prose line into an empty equation; basic returned it as
    # body text, so no equation remains and the page gained content.
    original = _score(equations=1, content_chars=100)
    upgraded = _score(equations=0, content_chars=140)

    decision = arbitrate(original, upgraded, ["empty_equation"])

    assert decision.accepted is True
    assert decision.outcome == "kept_higher"


def test_empty_equation_filled_by_basic_wins_arbitration() -> None:
    original = _score(equations=1, content_chars=100)
    upgraded = _score(equations=1, nonempty_equations=1, equation_chars=40, content_chars=140)

    decision = arbitrate(original, upgraded, ["empty_equation"])

    assert decision.accepted is True
    assert decision.outcome == "kept_higher"


def test_empty_equation_placeholder_is_kept_when_upgrade_recovers_nothing() -> None:
    original = _score(equations=1, content_chars=100)
    upgraded = _score(equations=1, content_chars=100)
    dropped = _score(equations=0, content_chars=100)

    assert arbitrate(original, upgraded, ["empty_equation"]).outcome == "escalation_failed"
    assert arbitrate(original, dropped, ["empty_equation"]).outcome == "escalation_failed"


def test_visual_sample_page_without_a_table_gain_keeps_the_lower_result() -> None:
    # A page basic parsed only because the document-level sample confirmed image
    # tables carries no page gate of its own. Without a table gain it must be a
    # plain kept_lower tie, not escalation_failed (which used to pay for an
    # unnecessary standard retry).
    original = _score(content_chars=100)
    upgraded = _score(content_chars=100)

    decision = arbitrate_visual_sample(original, upgraded, [])

    assert decision.accepted is False
    assert decision.outcome == "kept_lower"


def test_visual_sample_page_with_a_table_gain_is_accepted() -> None:
    original = _score(content_chars=100)
    upgraded = _score(nonempty_tables=1, table_chars=800, content_chars=900)

    decision = arbitrate_visual_sample(original, upgraded, [])

    assert decision.accepted is True
    assert decision.outcome == "kept_higher"


def test_visual_sample_page_keeps_its_page_gate_arbitration() -> None:
    # A real page gate still drives the decision even when the page was only
    # escalated by the sample batch and gained no table.
    original = _score(equations=1, content_chars=100)
    upgraded = _score(equations=0, content_chars=140)

    decision = arbitrate_visual_sample(original, upgraded, ["empty_equation"])

    assert decision.accepted is True
    assert decision.outcome == "kept_higher"
    unresolved = arbitrate_visual_sample(original, _score(equations=1, content_chars=100), ["empty_equation"])
    assert unresolved.outcome == "escalation_failed"


def _table_score(**overrides: object) -> PageScore:
    values: dict[str, object] = {
        "recall": 0.9,
        "body_chars": 2000,
        "table_chars": 0,
        "equation_chars": 0,
        "caption_chars": 100,
        "content_chars": 2100,
        "order_violations": 0,
        "bbox_invalid": 0,
        "tables": 0,
        "nonempty_tables": 0,
        "equations": 0,
        "nonempty_equations": 0,
        "alnum_chars": 1800,
    }
    values.update(overrides)
    return PageScore(**values)  # type: ignore[arg-type]


def test_table_gain_with_none_recall_is_accepted() -> None:
    original = _table_score(recall=0.8373, content_chars=2948)
    upgraded = _table_score(recall=None, content_chars=3200, tables=1, nonempty_tables=1, table_chars=300)
    decision = arbitrate(original, upgraded, ["low_text_recall"])
    assert decision.accepted
    assert decision.outcome == "kept_higher"


def test_table_gain_with_content_loss_is_rejected() -> None:
    original = _table_score(recall=0.8373, content_chars=3000)
    upgraded = _table_score(recall=None, content_chars=2500, tables=1, nonempty_tables=1, table_chars=300)
    assert not arbitrate(original, upgraded, ["low_text_recall"]).accepted


def test_image_caption_with_table_label_is_a_table_caption() -> None:
    caption = GateBlock(native_type="image_caption", text="Table 1. Model Fit Summaries.", bbox=(0.1, 0.1, 0.9, 0.12))
    assert _table_gate_reason([caption]) == "table_caption_without_table"


def test_figure_caption_is_not_a_table_caption() -> None:
    caption = GateBlock(native_type="image_caption", text="Figure 2. Learning curves.", bbox=(0.1, 0.1, 0.9, 0.12))
    assert _table_gate_reason([caption]) is None
