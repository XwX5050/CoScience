from __future__ import annotations

import pytest

from app.parsing.fidelity import evaluate_fidelity
from app.parsing.pdf_probe import PageProbe


def _probe(text: str, page_index: int = 0) -> PageProbe:
    return PageProbe(
        page_index=page_index,
        width=600.0,
        height=800.0,
        rotation=0,
        char_count=sum(1 for char in text if char.isalnum()),
        max_image_area=0.0,
        image_count=0,
        text=text,
    )


def _page(text: str, blocks: list[dict] | None = None) -> dict:
    return {"page_index": 0, "text": text, "blocks": blocks or []}


def _raw_image(body: str, caption: str) -> dict:
    return {
        "blocks": [
            {
                "type": "image",
                "content": [
                    {"type": "image_caption", "content": [{"type": "text", "content": caption}]},
                    {"type": "image_body", "content": body},
                ],
            }
        ]
    }


def _body(text: str) -> list[dict]:
    return [{"block_type": "body", "kind": "text", "text": text}]


_TABLE_BBOX = [0.05, 0.1, 0.95, 0.3]


def test_word_glue_fails_but_spacing_passes() -> None:
    source = (
        "datasets with up to 10,000 samples and 500 features were used in the experiment "
        "and the results were compared across both conditions for all participants in the study"
    )
    glued = (
        "datasetswithupto10,000samplesand500featureswereusedintheexperiment"
        "andtheresultswerecomparedacrossbothconditionsforallparticipantsinthestudy"
    )
    glued_report = evaluate_fidelity([_page(glued, _body(glued))], [_probe(source)], {0: {"blocks": []}}, ["native"])
    assert glued_report.status == "failed"
    assert "word_glue" in glued_report.pages[0].reasons

    spaced_report = evaluate_fidelity(
        [_page(source, _body(source))], [_probe(source)], {0: {"blocks": []}}, ["native"]
    )
    assert spaced_report.status == "passed"


def test_partially_missing_line_with_high_block_overlap_is_not_text_loss() -> None:
    source = "alpha bravo charlie delta echo foxtrot golf hotel india juliet"
    parsed = "alpha bravo charlie delta echo foxtrot"
    report = evaluate_fidelity(
        [_page(parsed, [{"block_type": "body", "kind": "text", "text": parsed}])],
        [_probe(source)],
        {0: {"blocks": []}},
        ["native"],
    )
    assert "text_loss" not in [reason for item in report.pages for reason in item.reasons]


def test_full_sentence_loss_over_noise_budget_fails() -> None:
    source = "alpha bravo charlie delta echo foxtrot golf hotel\nindia juliet kilo lima mike november oscar papa"
    parsed = "alpha bravo charlie delta echo foxtrot golf hotel"
    report = evaluate_fidelity(
        [_page(parsed, [{"block_type": "body", "kind": "text", "text": parsed}])],
        [_probe(source)],
        {0: {"blocks": []}},
        ["native"],
    )
    assert "text_loss" in report.pages[0].reasons
    assert report.pages[0].missing_examples


def test_non_table_image_body_is_not_a_body_recall_gate() -> None:
    inside = "figure label alpha beta"
    outside = "participants completed the task"
    probe = _probe_lines([(inside, 0.15), (outside, 0.6)])
    raw = _raw_figure([0.0, 0.1, 1.0, 0.2], body=inside, caption="Figure 1. Maze.")
    report = evaluate_fidelity([_page(outside, _body(outside))], [probe], {0: raw}, ["native"])
    assert report.status in {"passed", "not_applicable"}
    assert all("table_loss" not in page.reasons for page in report.pages)


def test_page_text_without_blocks_is_a_block_loss() -> None:
    # Page.text alone must never excuse missing Blocks: evidence and retrieval
    # are built from Blocks, so a block-less page hides lost content.
    source = "alpha bravo charlie delta echo foxtrot golf hotel india juliet kilo lima mike november"
    report = evaluate_fidelity([_page(source)], [_probe(source)], {0: {"blocks": []}}, ["native"])
    assert "text_loss" in report.pages[0].reasons
    assert report.pages[0].missing_examples


def test_table_caption_image_body_loss_fails() -> None:
    body = "Model\nSpiking Neuron Network 1 4319.86 4666.63\nBayes 0 6449.06 7052.62"
    report = evaluate_fidelity(
        [_page("Table 1. Model Fit Summaries.\nFor the main experiment participants improved.")],
        [_probe("Model Spiking Neuron Network 4319.86 Bayes 6449.06")],
        {0: _raw_image(body, "Table 1. Model Fit Summaries.")},
        ["native"],
    )
    assert report.status == "failed"
    assert "table_loss" in report.pages[0].reasons


def test_table_shape_requires_kind_table_and_real_columns() -> None:
    raw = {
        "blocks": [
            {
                "type": "table",
                "bbox": _TABLE_BBOX,
                "content": [
                    {
                        "type": "table_body",
                        "content": "<table><tr><td>Model</td><td>k</td></tr><tr><td>Spiking</td><td>1</td></tr></table>",
                    }
                ],
            }
        ]
    }
    flattened = _page("Model k Spiking 1", [{"block_type": "table", "kind": "table", "bbox": _TABLE_BBOX, "text": "Model k Spiking 1"}])
    report = evaluate_fidelity([flattened], [_probe("Model k Spiking 1")], {0: raw}, ["native"])
    assert "table_structure" in report.pages[0].reasons

    tabbed = _page("Model\tk\nSpiking\t1", [{"block_type": "table", "kind": "table", "bbox": _TABLE_BBOX, "text": "Model\tk\nSpiking\t1"}])
    passed = evaluate_fidelity([tabbed], [_probe("Model k Spiking 1")], {0: raw}, ["native"])
    assert passed.status == "passed"


def test_table_text_without_kind_table_does_not_count_as_structure() -> None:
    raw = {
        "blocks": [
            {
                "type": "table",
                "bbox": _TABLE_BBOX,
                "content": [
                    {
                        "type": "table_body",
                        "content": "<table><tr><td>Model</td><td>k</td></tr><tr><td>Spiking</td><td>1</td></tr></table>",
                    }
                ],
            }
        ]
    }
    page = _page("Model\tk\nSpiking\t1", [{"block_type": "table", "kind": "text", "text": "Model\tk\nSpiking\t1"}])
    report = evaluate_fidelity([page], [_probe("Model k Spiking 1")], {0: raw}, ["native"])
    assert "table_structure" in report.pages[0].reasons


def test_table_caption_does_not_inflate_table_shape() -> None:
    raw = {"blocks": [{"type": "table", "content": [{"type": "table_body", "content": "<table><tr><td>Model</td><td>k</td></tr><tr><td>Spiking</td><td>1</td></tr></table>"}]}]}
    page = _page("Model\tk\nSpiking\t1", [{"block_type": "table_caption", "kind": "table", "text": "Model\tk\nSpiking\t1"}])
    report = evaluate_fidelity([page], [_probe("Model k Spiking 1")], {0: raw}, ["native"])
    assert "table_structure" in report.pages[0].reasons


def test_table_parent_html_content_is_expected_table() -> None:
    raw = {"blocks": [{"type": "table", "bbox": _TABLE_BBOX, "content": "<table><tr><td>Model</td><td>k</td></tr><tr><td>Spiking</td><td>1</td></tr></table>"}]}
    page = _page("Model\tk\nSpiking\t1", [{"block_type": "table", "kind": "table", "bbox": _TABLE_BBOX, "text": "Model\tk\nSpiking\t1"}])
    report = evaluate_fidelity([page], [_probe("Model k Spiking 1")], {0: raw}, ["native"])
    assert report.status == "passed"


def test_formula_block_does_not_hide_missing_body_sentence() -> None:
    source = (
        "Equation E = mc2 describes mass energy. Participants were 96 children in the main experiment "
        "and completed all trials."
    )
    page = _page(
        "Equation E = mc2 describes mass energy.",
        [{"block_type": "equation", "kind": "text", "text": "E = mc2"}],
    )
    report = evaluate_fidelity([page], [_probe(source)], {0: {"blocks": []}}, ["native"])
    assert "text_loss" in report.pages[0].reasons
    assert report.pages[0].missing_examples


def test_equation_only_page_is_not_a_body_loss() -> None:
    source = "E = mc2"
    page = _page(source, [{"block_type": "equation", "kind": "text", "text": "E = mc2"}])
    report = evaluate_fidelity([page], [_probe(source)], {0: {"blocks": []}}, ["native"])
    assert "text_loss" not in [reason for item in report.pages for reason in item.reasons]


def _probe_lines(lines: list[tuple[str, float]], page_index: int = 0) -> PageProbe:
    text_parts: list[str] = []
    boxes: list[tuple[float, float, float, float]] = []
    for line_index, (line, y) in enumerate(lines):
        for offset, char in enumerate(line):
            x0 = 0.05 + offset * 0.006
            text_parts.append(char)
            boxes.append((x0, y, x0 + 0.005, y + 0.01))
        if line_index < len(lines) - 1:
            text_parts.append("\n")
            boxes.append((0.0, 0.0, 0.0, 0.0))
    text = "".join(text_parts)
    return PageProbe(
        page_index=page_index,
        width=600.0,
        height=800.0,
        rotation=0,
        char_count=sum(1 for char in text if char.isalnum()),
        max_image_area=0.0,
        image_count=0,
        text=text,
        char_boxes=tuple(boxes),
    )


def _raw_figure(
    bbox: list[float],
    *,
    body: str,
    caption: str,
) -> dict:
    return {
        "blocks": [
            {
                "type": "image",
                "bbox": bbox,
                "content": [
                    {"type": "image_body", "bbox": bbox, "content": body},
                    {
                        "type": "image_caption",
                        "bbox": [bbox[0], bbox[3], bbox[2], min(1.0, bbox[3] + 0.05)],
                        "content": [{"type": "text", "content": caption}],
                    },
                ],
            }
        ]
    }


def _raw_equation(bbox: list[float]) -> dict:
    return {"blocks": [{"type": "equation", "bbox": bbox, "content": ""}]}


def test_low_text_recall_is_text_loss_even_without_a_whole_line_loss() -> None:
    words = "alpha bravo charlie delta echo foxtrot golf hotel india juliet"
    numbers = " ".join(str(index) for index in range(1, 31))
    source = f"{words} {numbers}"
    parsed = f"{words} " + " ".join(str(index) for index in range(1, 28))
    report = evaluate_fidelity(
        [_page(parsed, _body(parsed))],
        [_probe(source)],
        {0: {"blocks": []}},
        ["native"],
    )
    assert report.pages[0].text_recall is not None
    assert report.pages[0].text_recall < 0.97
    assert "text_loss" in report.pages[0].reasons


def test_missing_numeric_lines_are_not_skipped_as_noise() -> None:
    words = "alpha bravo charlie delta echo foxtrot golf hotel india juliet kilo lima mike november oscar papa"
    source = f"{words}\n10 20\n30 40"
    report = evaluate_fidelity(
        [_page(words, _body(words))],
        [_probe(source)],
        {0: {"blocks": []}},
        ["native"],
    )
    assert "text_loss" in report.pages[0].reasons
    assert report.pages[0].missing_examples


def test_author_affiliation_superscript_boundary_is_not_text_loss() -> None:
    # Synthetic names keep the real name+superscript token boundary private.
    authors = (
        "Alpha Bravo1\n, Charlie Delta2\n, Echo Foxtrot3\n, Golf Hotel4\n"
        ", India Juliet5\n, Kilo Lima6\n, Mike November1\n, Oscar Papa7\n, and Quebec Romeo8"
    )
    parsed_authors = (
        "Alpha Bravo 1 , Charlie Delta 2 , Echo Foxtrot 3 , Golf Hotel 4 , "
        "India Juliet 5 , Kilo Lima 6 , Mike November 1 , Oscar Papa 7 , and Quebec Romeo 8"
    )
    body = (
        "participants completed the main experiment and the results were compared "
        "across all conditions for every participant within the research study"
    )
    parsed = f"{parsed_authors}\n{body}"
    report = evaluate_fidelity(
        [_page(parsed, _body(parsed))],
        [_probe(f"{authors}\n{body}")],
        {0: {"blocks": []}},
        ["native"],
    )
    assert report.status == "passed"
    assert all("text_loss" not in page.reasons for page in report.pages)


def test_same_line_author_superscript_token_boundary_is_covered() -> None:
    from app.parsing.fidelity import _missing_examples

    assert _missing_examples("Alpha Bravo1", ["Alpha Bravo 1"], "") == ([], 0)


@pytest.mark.parametrize(
    "parsed",
    [
        "Alpha 1",
        "Alpha Bravo 2",
        "Alpha Bravo 21",
        "Alpha 1 Bravo",
        "Alpha Brav o 1",
    ],
)
def test_author_superscript_negative_cases_still_missing(parsed: str) -> None:
    from app.parsing.fidelity import _missing_examples

    assert _missing_examples("Alpha Bravo1", [parsed], "") == (["bravo1"], 1)


def test_author_superscript_tokens_are_not_assembled_across_blocks() -> None:
    from app.parsing.fidelity import _missing_examples

    assert _missing_examples("Alpha Bravo1", ["Alpha Bravo", "1"], "") == (["bravo1"], 1)


def test_lost_author_lines_still_missing_with_superscript_boundary_rule() -> None:
    from app.parsing.fidelity import _missing_examples

    source = "Alpha Bravo1\nCharlie Delta2\nEcho Foxtrot3\nGolf Hotel4\nIndia Juliet5"
    examples, total = _missing_examples(source, ["Alpha Bravo 1\nCharlie Delta 2"], "")
    assert total == 6
    assert examples


@pytest.mark.parametrize("hyphen", ["\u2010", "\u2011", "\u2012", "\u2013", "\u2043"])
def test_unicode_line_end_hyphens_are_joined(hyphen: str) -> None:
    from app.parsing.fidelity import _normalise

    assert _normalise(f"In{hyphen}\nformation") == "Information"
    assert _normalise(f"Satel{hyphen}\r\nlite") == "Satellite"


def test_ordinary_hyphenated_words_are_not_glued() -> None:
    from app.parsing.fidelity import _normalise

    assert _normalise("state-of-the-art") == "state-of-the-art"
    assert _normalise("In\u2043formation") == "In\u2043formation"


def test_normal_figure_labels_inside_the_image_bbox_are_not_body_loss() -> None:
    inside = "figure label alpha beta gamma"
    outside = (
        "participants completed the main experiment and the results were compared "
        "across all conditions for every participant within the research study"
    )
    probe = _probe_lines([(inside, 0.15), (outside, 0.6)])
    raw = _raw_figure([0.0, 0.1, 1.0, 0.2], body=inside, caption="Figure 1. Maze.")
    report = evaluate_fidelity([_page(outside, _body(outside))], [probe], {0: raw}, ["native"])
    assert report.status == "passed"


def test_figure_labels_without_reliable_geometry_report_unverified() -> None:
    inside = "figure label alpha beta gamma"
    outside = (
        "participants completed the main experiment and the results were compared "
        "across all conditions for every participant within the research study"
    )
    source = f"{inside}\n{outside}"
    raw = _raw_figure([0.0, 0.1, 1.0, 0.2], body=inside, caption="Figure 1. Maze.")
    report = evaluate_fidelity([_page(outside, _body(outside))], [_probe(source)], {0: raw}, ["native"])
    assert report.status == "unverified"
    assert "geometry_unverified" in report.pages[0].reasons


def test_body_loss_outside_a_figure_region_still_fails() -> None:
    inside = "figure label alpha beta gamma"
    outside = (
        "participants completed the main experiment and the results were compared "
        "across all conditions for every participant within the research study"
    )
    probe = _probe_lines([(inside, 0.15), (outside, 0.6)])
    raw = _raw_figure([0.0, 0.1, 1.0, 0.2], body=inside, caption="Figure 1. Maze.")
    parsed = "participants completed the main experiment"
    report = evaluate_fidelity([_page(parsed, _body(parsed))], [probe], {0: raw}, ["native"])
    assert "text_loss" in report.pages[0].reasons


def test_partial_figure_overlap_only_masks_the_overlapping_characters() -> None:
    line = "alpha bravo charlie delta echo foxtrot golf hotel india juliet"
    probe = _probe_lines([(line, 0.15)])
    raw = _raw_figure([0.0, 0.1, 0.12, 0.2], body="alpha bravo", caption="Figure 2. Label.")
    kept = "charlie delta echo foxtrot golf hotel india juliet"
    passed = evaluate_fidelity([_page(kept, _body(kept))], [probe], {0: raw}, ["native"])
    assert all("text_loss" not in page.reasons for page in passed.pages)

    dropped = "charlie delta echo"
    failed = evaluate_fidelity([_page(dropped, _body(dropped))], [probe], {0: raw}, ["native"])
    assert "text_loss" in failed.pages[0].reasons


def test_formula_region_is_masked_but_body_outside_still_checked() -> None:
    formula = "P = \\mathcal { I } + \\theta + \\alpha"
    body = (
        "participants completed the main experiment and the results were compared "
        "across all conditions for every participant within the research study"
    )
    probe = _probe_lines([(formula, 0.2), (body, 0.6)])
    raw = _raw_equation([0.0, 0.1, 1.0, 0.25])
    passed = evaluate_fidelity([_page(body, _body(body))], [probe], {0: raw}, ["native"])
    assert all("text_loss" not in page.reasons for page in passed.pages)

    dropped = "participants completed the main experiment"
    failed = evaluate_fidelity([_page(dropped, _body(dropped))], [probe], {0: raw}, ["native"])
    assert "text_loss" in failed.pages[0].reasons


def test_source_mask_regions_skip_table_figures() -> None:
    from app.parsing.fidelity import source_mask_regions

    figure = _raw_figure([0.0, 0.1, 1.0, 0.2], body="label", caption="Figure 1. Maze.")
    assert source_mask_regions(figure)
    table = _raw_figure([0.0, 0.1, 1.0, 0.2], body="Model\nSpiking 1 4319.86", caption="Table 1. Fit.")
    assert source_mask_regions(table) == ()


def test_formula_line_without_a_raw_equation_bbox_is_masked() -> None:
    formula = "\\mathcal { L } ( \\theta ) = - \\sum _ { i = 1 } ^ { T } \\log p"
    body = (
        "participants completed the main experiment and the results were compared "
        "across all conditions for every participant within the research study"
    )
    probe = _probe(f"{formula}\n{body}")
    report = evaluate_fidelity([_page(body, _body(body))], [probe], {0: {"blocks": []}}, ["native"])
    assert "text_loss" not in report.pages[0].reasons


def test_formula_line_heuristic_does_not_mask_prose_with_inline_math() -> None:
    from app.parsing.fidelity import _looks_like_formula_line

    prose = "where \\lambda balances description faithfulness against spatial consistency with the current image"
    formula = "\\mathcal { L } ( \\theta ) = - \\sum _ { i = 1 } ^ { T } \\log p"
    tagged = "r_{\\mathrm {TFSF}} = s_{\\mathrm {it}} + \\lambda s_{\\mathrm {ir}},\\tag{9}"
    assert not _looks_like_formula_line(prose)
    assert _looks_like_formula_line(formula)
    assert _looks_like_formula_line(tagged)


def test_inline_formula_spans_are_masked_without_dropping_the_prose_line() -> None:
    from app.parsing.fidelity import _mask_formula_lines

    line = "the current image I_{\\mathrm{cur}} remains while participants completed the task"
    masked = _mask_formula_lines(line)
    assert "current image" in masked
    assert "participants completed the task" in masked
    assert "mathrm" not in masked

    prose = "where \\lambda balances description faithfulness against spatial consistency with the current image"
    assert "balances description faithfulness" in _mask_formula_lines(prose)


def test_single_invalid_image_bbox_is_unverified_without_regions() -> None:
    body = (
        "participants completed the main experiment and the results were compared "
        "across all conditions for every participant within the research study"
    )
    raw = {
        "blocks": [
            {
                "type": "image",
                "bbox": [0.2, 0.2, 0.2, 0.3],
                "content": [{"type": "image_body", "bbox": [0.2, 0.2, 0.2, 0.3], "content": "label"}],
            }
        ]
    }
    report = evaluate_fidelity([_page(body, _body(body))], [_probe(body)], {0: raw}, ["native"])
    assert report.status == "unverified"
    assert "geometry_unverified" in report.pages[0].reasons


def test_single_equation_without_a_bbox_is_unverified() -> None:
    body = (
        "participants completed the main experiment and the results were compared "
        "across all conditions for every participant within the research study"
    )
    raw = {"blocks": [{"type": "equation", "content": ""}]}
    report = evaluate_fidelity([_page(body, _body(body))], [_probe(body)], {0: raw}, ["native"])
    assert report.status == "unverified"
    assert "geometry_unverified" in report.pages[0].reasons


@pytest.mark.parametrize(("expected_rows", "found_rows"), [(2, 1), (3, 2), (4, 3)])
def test_table_row_threshold_is_not_floored(expected_rows: int, found_rows: int) -> None:
    html = "".join(f"<tr><td>r{index}</td><td>{index}</td></tr>" for index in range(expected_rows))
    raw = {
        "blocks": [
            {"type": "table", "bbox": _TABLE_BBOX, "content": [{"type": "table_body", "content": f"<table>{html}</table>"}]}
        ]
    }
    found_text = "\n".join(f"r{index}\t{index}" for index in range(found_rows))
    page = _page(found_text, [{"block_type": "table", "kind": "table", "bbox": _TABLE_BBOX, "text": found_text}])
    report = evaluate_fidelity([page], [_probe("r 0 r 1 r 2 r 3")], {0: raw}, ["native"])
    assert "table_structure" in report.pages[0].reasons


def test_two_row_table_with_one_row_fails_even_when_token_recall_is_none() -> None:
    raw = {
        "blocks": [
            {
                "type": "table",
                "bbox": _TABLE_BBOX,
                "content": [
                    {"type": "table_body", "content": "<table><tr><td>A</td><td>1</td></tr><tr><td>B</td><td>2</td></tr></table>"}
                ],
            }
        ]
    }
    page = _page("A\t1", [{"block_type": "table", "kind": "table", "bbox": _TABLE_BBOX, "text": "A\t1"}])
    report = evaluate_fidelity([page], [_probe("A 1 B 2")], {0: raw}, ["native"])
    assert report.pages[0].table_recall is None
    assert "table_structure" in report.pages[0].reasons


def test_natural_language_line_with_two_commands_is_not_whole_line_masked() -> None:
    from app.parsing.fidelity import _looks_like_formula_line, _mask_formula_lines

    line = "where \\alpha and \\beta control learning rates"
    assert not _looks_like_formula_line(line)
    masked = _mask_formula_lines(line)
    assert "where" in masked
    assert "control learning rates" in masked
    assert "alpha" not in masked


def test_loss_of_a_natural_line_with_two_commands_still_fails() -> None:
    body = (
        "participants completed the main experiment and the results were compared "
        "across all conditions for every participant within the research study"
    )
    lost = "where \\alpha and \\beta control learning rates"
    report = evaluate_fidelity(
        [_page(body, _body(body))],
        [_probe(f"{body}\n{lost}")],
        {0: {"blocks": []}},
        ["native"],
    )
    assert "text_loss" in report.pages[0].reasons


def test_one_flattened_row_in_a_table_fails_structure() -> None:
    raw = {
        "blocks": [
            {
                "type": "table",
                "bbox": _TABLE_BBOX,
                "content": [
                    {"type": "table_body", "content": "<table><tr><td>A</td><td>1</td></tr><tr><td>B</td><td>2</td></tr></table>"}
                ],
            }
        ]
    }
    page = _page(
        "A\t1\nB 2",
        [{"block_type": "table", "kind": "table", "bbox": _TABLE_BBOX, "text": "A\t1\nB 2"}],
    )
    report = evaluate_fidelity([page], [_probe("A 1 B 2")], {0: raw}, ["native"])
    assert report.pages[0].table_recall is None
    assert "table_structure" in report.pages[0].reasons


def test_a_flattened_second_table_is_not_compensated_by_the_first() -> None:
    first = [0.05, 0.1, 0.45, 0.3]
    second = [0.55, 0.1, 0.95, 0.3]
    raw = {
        "blocks": [
            {
                "type": "table",
                "bbox": first,
                "content": [{"type": "table_body", "content": "<table><tr><td>A</td><td>1</td></tr><tr><td>B</td><td>2</td></tr></table>"}],
            },
            {
                "type": "table",
                "bbox": second,
                "content": [{"type": "table_body", "content": "<table><tr><td>C</td><td>3</td></tr><tr><td>D</td><td>4</td></tr></table>"}],
            },
        ]
    }
    page = _page(
        "A\t1\nB\t2\nC 3\nD 4",
        [
            {"block_type": "table", "kind": "table", "bbox": first, "text": "A\t1\nB\t2"},
            {"block_type": "table", "kind": "table", "bbox": second, "text": "C 3\nD 4"},
        ],
    )
    report = evaluate_fidelity([page], [_probe("A 1 B 2 C 3 D 4")], {0: raw}, ["native"])
    assert "table_structure" in report.pages[0].reasons


def test_table_mapping_without_reliable_geometry_is_unverified() -> None:
    raw = {
        "blocks": [
            {
                "type": "table",
                "bbox": [0.05, 0.1, 0.45, 0.3],
                "content": [{"type": "table_body", "content": "<table><tr><td>A</td><td>1</td></tr><tr><td>B</td><td>2</td></tr></table>"}],
            }
        ]
    }
    page = _page(
        "A\t1\nB\t2",
        [{"block_type": "table", "kind": "table", "bbox": [0.55, 0.5, 0.95, 0.9], "text": "A\t1\nB\t2"}],
    )
    report = evaluate_fidelity([page], [_probe("A 1 B 2")], {0: raw}, ["native"])
    assert report.status == "unverified"
    assert "geometry_unverified" in report.pages[0].reasons


def test_plain_table_body_row_count_does_not_guess_columns() -> None:
    raw = {
        "blocks": [
            {
                "type": "image",
                "bbox": [0.05, 0.1, 0.95, 0.3],
                "content": [
                    {"type": "image_caption", "content": [{"type": "text", "content": "Table 1. Fit."}]},
                    {"type": "image_body", "bbox": [0.05, 0.1, 0.95, 0.3], "content": "Model\nSpiking 1 4319.86"},
                ],
            }
        ]
    }
    page = _page(
        "Model\nSpiking 1 4319.86",
        [{"block_type": "table", "kind": "table", "bbox": [0.05, 0.1, 0.95, 0.3], "text": "Model\nSpiking 1 4319.86"}],
    )
    report = evaluate_fidelity([page], [_probe("Model Spiking 1 4319.86")], {0: raw}, ["native"])
    assert report.status == "passed"


def test_chinese_natural_line_with_two_commands_is_not_whole_line_masked() -> None:
    from app.parsing.fidelity import _looks_like_formula_line, _mask_formula_lines

    line = "其中 \\alpha 和 \\beta 控制"
    assert not _looks_like_formula_line(line)
    masked = _mask_formula_lines(line)
    assert "其中" in masked
    assert "控制" in masked
    assert "alpha" not in masked


def test_loss_of_chinese_natural_line_with_two_commands_fails() -> None:
    body = (
        "participants completed the main experiment and the results were compared "
        "across all conditions for every participant within the research study"
    )
    lost = "其中 \\alpha 和 \\beta 控制"
    report = evaluate_fidelity(
        [_page(body, _body(body))],
        [_probe(f"{body}\n{lost}")],
        {0: {"blocks": []}},
        ["native"],
    )
    assert "text_loss" in report.pages[0].reasons


def test_present_chinese_natural_line_with_two_commands_passes() -> None:
    body = (
        "participants completed the main experiment and the results were compared "
        "across all conditions for every participant within the research study"
    )
    line = "其中 \\alpha 和 \\beta 控制"
    source = f"{body}\n{line}"
    report = evaluate_fidelity([_page(source, _body(source))], [_probe(source)], {0: {"blocks": []}}, ["native"])
    assert report.status == "passed"
    assert "text_loss" not in report.pages[0].reasons


def test_short_english_function_words_outside_spans_count_as_prose() -> None:
    from app.parsing.fidelity import _looks_like_formula_line, _mask_formula_lines

    line = "a \\alpha an \\beta is"
    assert not _looks_like_formula_line(line)
    masked = _mask_formula_lines(line)
    assert "a" in masked and "an" in masked and "is" in masked
