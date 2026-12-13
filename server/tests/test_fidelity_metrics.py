from __future__ import annotations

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
    image = "label one label two label three label four label five"
    source = "Figure 1 shows the maze. Participants completed the task."
    report = evaluate_fidelity(
        [_page(source, _body(source))],
        [_probe(source)],
        {0: _raw_image(image, "Figure 1. Maze.")},
        ["native"],
    )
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
                "content": [
                    {
                        "type": "table_body",
                        "content": "<table><tr><td>Model</td><td>k</td></tr><tr><td>Spiking</td><td>1</td></tr></table>",
                    }
                ],
            }
        ]
    }
    flattened = _page("Model k Spiking 1", [{"block_type": "table", "kind": "table", "text": "Model k Spiking 1"}])
    report = evaluate_fidelity([flattened], [_probe("Model k Spiking 1")], {0: raw}, ["native"])
    assert "table_structure" in report.pages[0].reasons

    tabbed = _page("Model\tk\nSpiking\t1", [{"block_type": "table", "kind": "table", "text": "Model\tk\nSpiking\t1"}])
    passed = evaluate_fidelity([tabbed], [_probe("Model k Spiking 1")], {0: raw}, ["native"])
    assert passed.status == "passed"


def test_table_text_without_kind_table_does_not_count_as_structure() -> None:
    raw = {
        "blocks": [
            {
                "type": "table",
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
    raw = {"blocks": [{"type": "table", "content": "<table><tr><td>Model</td><td>k</td></tr><tr><td>Spiking</td><td>1</td></tr></table>"}]}
    page = _page("Model\tk\nSpiking\t1", [{"block_type": "table", "kind": "table", "text": "Model\tk\nSpiking\t1"}])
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
