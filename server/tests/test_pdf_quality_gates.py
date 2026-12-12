"""G1-G7 gates, arbitration and quality rules (design §7)."""

from __future__ import annotations

from app.parsing.pdf_router import (
    GateBlock,
    PageContext,
    arbitrate,
    arbitrate_unreadable,
    count_order_violations,
    evaluate_page,
    quality_for,
    readable_page,
    reference_leaks,
    score_page,
    visual_sample_confirms_tables,
    visual_sample_plan,
)

LONG_SOURCE = (
    "alpha bravo charlie delta echo foxtrot golf hotel india juliet kilo lima mike "
    "november oscar papa quebec romeo sierra tango uniform victor whiskey xray yankee zulu"
)


def block(native_type: str, text: str, bbox: tuple[float, float, float, float] = (0.1, 0.1, 0.9, 0.5)) -> GateBlock:
    return GateBlock(native_type, text, bbox)


def context(**overrides) -> PageContext:
    values = {"page_index": 0, "source_text": LONG_SOURCE}
    values.update(overrides)
    return PageContext(**values)


def test_g1_low_recall_triggers_structured_escalation() -> None:
    evaluation = evaluate_page([block("text", "alpha bravo charlie")], context())

    assert evaluation.recall is not None and evaluation.recall < 0.9
    assert "low_text_recall" in evaluation.reasons
    assert evaluation.next_route == "structured"


def test_g1_warn_band_does_not_escalate() -> None:
    page_text = LONG_SOURCE.replace(" yankee", "").replace(" zulu", "")

    evaluation = evaluate_page([block("text", page_text)], context())

    assert evaluation.recall is not None
    assert 0.9 <= evaluation.recall < 0.95
    assert "recall_warn" in evaluation.reasons
    assert "low_text_recall" not in evaluation.reasons
    assert evaluation.next_route is None


def test_g1_is_skipped_for_references_tables_equations_and_scans() -> None:
    assert evaluate_page([block("text", "alpha")], context(section="references")).recall is None
    assert evaluate_page([block("text", "alpha")], context(scan_like=True)).recall is None
    assert evaluate_page([block("equation", "x = 1")], context()).recall is None
    assert evaluate_page([block("table_body", "A B")], context()).recall is None


def test_g2_empty_equation_requests_basic() -> None:
    evaluation = evaluate_page(
        [block("text", "Body text that is long enough."), block("equation", "")],
        context(),
    )

    assert "empty_equation" in evaluation.reasons
    assert evaluation.next_route == "structured"


def test_g3_caption_without_table_and_empty_table() -> None:
    no_table = evaluate_page([block("table_caption", "Table 1: Counts")], context())
    assert "table_caption_without_table" in no_table.reasons

    empty = evaluate_page(
        [block("table_body", "", (0.1, 0.3, 0.5, 0.4))],
        context(),
    )
    assert "empty_table" in empty.reasons

    separated = evaluate_page(
        [
            block("table_caption", "Table 2: Results", (0.1, 0.1, 0.5, 0.12)),
            block("table_body", "A B", (0.1, 0.8, 0.5, 0.9)),
        ],
        context(),
    )
    assert "table_caption_without_table" in separated.reasons

    closed = evaluate_page(
        [
            block("table_body", "A B", (0.1, 0.3, 0.5, 0.5)),
            block("table_caption", "Table 1: Counts", (0.1, 0.5, 0.5, 0.52)),
        ],
        context(),
    )
    assert closed.next_route is None


def test_g4_uncaptioned_visual_but_not_scan_pages() -> None:
    visual = evaluate_page([block("text", "Body")], context(large_visual=True))
    assert "uncaptioned_visual" in visual.reasons

    captioned = evaluate_page(
        [block("image_caption", "Figure 1: Setup"), block("text", "Body")],
        context(large_visual=True),
    )
    assert "uncaptioned_visual" not in captioned.reasons

    scanned = evaluate_page([block("text", "Body")], context(large_visual=True, scan_like=True))
    assert "uncaptioned_visual" not in scanned.reasons


def test_g6_detects_reversed_columns_without_reordering() -> None:
    correct = [
        block("text", "L1", (0.1, 0.1, 0.45, 0.2)),
        block("text", "L2", (0.1, 0.3, 0.45, 0.4)),
        block("text", "R1", (0.55, 0.1, 0.9, 0.2)),
        block("text", "R2", (0.55, 0.3, 0.9, 0.4)),
    ]
    reversed_columns = [
        block("text", "R1", (0.55, 0.1, 0.9, 0.2)),
        block("text", "R2", (0.55, 0.3, 0.9, 0.4)),
        block("text", "L1", (0.1, 0.1, 0.45, 0.2)),
        block("text", "L2", (0.1, 0.3, 0.45, 0.4)),
    ]

    assert count_order_violations(correct) == 0
    assert count_order_violations(reversed_columns) > 0
    assert [item.text for item in reversed_columns] == ["R1", "R2", "L1", "L2"]

    evaluation = evaluate_page(reversed_columns, context())
    assert "order_violation" in evaluation.reasons


def test_g7_invalid_bbox_is_reported() -> None:
    evaluation = evaluate_page(
        [block("text", "Body", (0.0, 0.0, 0.0, 0.0))],
        context(),
    )
    assert "bbox_invalid" in evaluation.reasons


def _scores(blocks: list[GateBlock]):
    ctx = context()
    return score_page(blocks, ctx)


def test_arbitration_accepts_equation_recovery() -> None:
    original = _scores([block("text", "Body text " * 20), block("equation", "")])
    upgraded = _scores([block("text", "Body text " * 20), block("equation", "x = 1")])

    decision = arbitrate(original, upgraded, ["empty_equation"])

    assert decision.accepted is True
    assert decision.outcome == "kept_higher"


def test_arbitration_rejects_content_loss_and_unmet_triggers() -> None:
    original = _scores([block("text", "Body text " * 100)])
    lossy = _scores([block("text", "short")])
    assert arbitrate(original, lossy, ["table_caption_without_table"]).accepted is False
    assert arbitrate(original, lossy, ["table_caption_without_table"]).outcome == "escalation_failed"

    still_empty = _scores([block("text", "Body text " * 100), block("equation", "")])
    original_empty = _scores([block("text", "Body text " * 100), block("equation", "")])
    assert arbitrate(original_empty, still_empty, ["empty_equation"]).accepted is False


def test_arbitration_recall_rule_and_ties() -> None:
    original = _scores([block("text", "alpha bravo charlie delta echo")])
    improved_text = "alpha bravo charlie delta echo foxtrot golf hotel india juliet kilo lima mike november oscar papa quebec romeo sierra tango uniform victor whiskey xray yankee zulu"
    improved = _scores([block("text", improved_text)])

    assert arbitrate(original, original, ["low_text_recall"]).outcome == "kept_lower"
    assert arbitrate(original, improved, ["low_text_recall"]).accepted is True


def test_ocr_unreadable_replacement_requires_the_readable_floor() -> None:
    original = _scores([block("text", "tiny")])
    readable = _scores([block("text", "A readable OCR page with plenty of recovered body text. " * 3)])
    still_short = _scores([block("text", "tiny text")])

    assert arbitrate_unreadable(original, readable).accepted is True
    assert arbitrate_unreadable(original, still_short).accepted is False


def test_visual_sample_plan_and_confirmation() -> None:
    assert visual_sample_plan(
        large_visual_areas={2: 0.2, 5: 0.4},
        flash_table_count=0,
        g3_trigger_pages=[],
    ) == (2, 5)
    assert visual_sample_plan(
        large_visual_areas={2: 0.2, 5: 0.4},
        flash_table_count=1,
        g3_trigger_pages=[],
    ) == ()
    assert visual_sample_plan(
        large_visual_areas={2: 0.2, 5: 0.4},
        flash_table_count=0,
        g3_trigger_pages=[3],
    ) == ()

    assert visual_sample_confirms_tables({2: 800}, {2: 0}) is True
    assert visual_sample_confirms_tables({2: 120}, {2: 0}) is False
    assert visual_sample_confirms_tables({2: 800}, {2: 1}) is False


def test_quality_mapping_and_reference_leaks() -> None:
    assert quality_for(1.0, set()) == "good"
    assert quality_for(1.0, {"reference_leak"}) == "partial"
    assert quality_for(0.7, set()) == "partial"
    assert quality_for(0.2, set()) == "low"
    assert quality_for(0.0, set()) == "no_text_layer"

    blocks = [
        {"section": "references", "indexed": True, "text": "leaked"},
        {"section": "references", "indexed": False, "text": "ok"},
        {"section": None, "indexed": True, "text": "body"},
    ]
    assert reference_leaks(blocks) == 1


def test_readable_page_uses_alnum_floor() -> None:
    assert readable_page("mineru_native", [{"text": "x" * 50}]) is True
    assert readable_page("mineru_native", [{"text": "x" * 49}]) is False
    assert readable_page("unavailable", [{"text": "x" * 500}]) is False
