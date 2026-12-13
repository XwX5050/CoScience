"""Real P1-P6 and mixed-scan acceptance for the tiered parser core."""

from __future__ import annotations

import json
import pathlib

import pdfplumber
import pytest

from app.parsing.mineru_adapter import parse_pdf_file
from app.parsing.pdf_probe import probe_pdf
from app.parsing.pdf_router import (
    ROUTE_VALUES,
    GateBlock,
    _recall_haystack,
    _recall_tokens,
    count_order_violations,
    reference_leaks,
)
from tests.fixtures_pdf import build_mixed_scan_pdf

ROOT = pathlib.Path(__file__).resolve().parents[2]
OPEN_PAPERS = ROOT / "fixtures" / "open-papers"
SOURCES = json.loads((OPEN_PAPERS / "sources.json").read_text(encoding="utf-8"))["papers"]


def _gate_blocks(page: dict) -> list[GateBlock]:
    mapping = {
        "body": "text",
        "heading": "paragraph_title",
        "figure_caption": "image_caption",
        "figure_footnote": "image_footnote",
    }
    return [
        GateBlock(
            native_type=mapping.get(block["block_type"], block["block_type"]),
            text=block["text"],
            bbox=tuple(block["bbox"]),
        )
        for block in page["blocks"]
    ]


def _nonempty_tables(page: dict) -> list[dict]:
    return [
        block
        for block in page["blocks"]
        if block["block_type"] in {"table", "table_body"} and block["text"].strip()
    ]


@pytest.fixture(scope="module")
def papers() -> dict[str, dict]:
    return {
        entry["paper_no"]: parse_pdf_file(str(OPEN_PAPERS / entry["file"]))
        for entry in SOURCES
    }


@pytest.fixture(scope="module")
def mixed_scan(tmp_path_factory: pytest.TempPathFactory) -> dict:
    directory = tmp_path_factory.mktemp("mixed-scan")
    return parse_pdf_file(str(build_mixed_scan_pdf(directory)))


def test_real_titles_authors_dois_and_years_match_sources(papers: dict[str, dict]) -> None:
    for entry in SOURCES:
        parsed = papers[entry["paper_no"]]
        assert parsed["title"] == entry["title"], entry["paper_no"]
        # Author initials may be printed with or without a space ("J.Wills");
        # the frozen legacy golden pins the printed form, so compare compacted.
        assert [author.replace(" ", "") for author in parsed["authors"]] == [
            author.replace(" ", "") for author in entry["authors"]
        ], entry["paper_no"]
        assert parsed["doi"] == entry["doi"], entry["paper_no"]
        assert parsed["year"] == entry["year"], entry["paper_no"]
        assert parsed["page_count"] == entry["page_count"], entry["paper_no"]


def test_p2_two_column_pages_have_no_order_violations(papers: dict[str, dict]) -> None:
    p2 = papers["P2"]
    for page_index in (0, 1):
        page = p2["pages"][page_index]
        assert count_order_violations(_gate_blocks(page)) == 0, page_index

    page_one = p2["pages"][1]
    compact = "".join(page_one["text"].split()).lower()
    left_marker = "thoseparticipantswhoperformedthetask"
    right_marker = "pelotasapprovedallprocedures"
    left = next(block for block in page_one["blocks"] if left_marker in "".join(block["text"].split()).lower())
    right = next(block for block in page_one["blocks"] if right_marker in "".join(block["text"].split()).lower())
    assert page_one["blocks"].index(left) < page_one["blocks"].index(right)
    assert left["bbox"][2] < 0.52
    assert right["bbox"][0] > 0.48
    assert left_marker in compact and right_marker in compact


def test_p3_flash_equation_false_positive_recovers_the_participant_sentence(papers: dict[str, dict]) -> None:
    p3 = papers["P3"]
    page = p3["pages"][4]
    expected = (
        "Participants were randomly assigned to each of the four conditions: "
        "UD-immediate (N = 20), UD-deferred (N = 21), II-immediate (N = 20), "
        "and II-deferred (N = 24)."
    )
    compact = "".join(expected.split()).lower()
    hits = [
        block
        for block in page["blocks"]
        if block["indexed"] and compact in "".join(block["text"].split()).lower()
    ]
    assert hits, [(block["block_type"], block["text"][:90]) for block in page["blocks"]]
    assert not [block for block in page["blocks"] if block["block_type"] == "equation"]

    routes = {entry["page_index"]: entry for entry in p3["routing"]["pages"]}
    assert routes[4]["route"] == "structured"
    assert routes[4]["arbitration"] == "kept_higher"
    assert "empty_equation" in routes[4]["reasons"]


def test_p1_restores_table_two_equation_and_references(papers: dict[str, dict]) -> None:
    p1 = papers["P1"]
    page_nine = p1["pages"][9]
    assert _nonempty_tables(page_nine), "P1 page 10 table must be recovered"
    assert any("Table 2" in block["text"] for block in page_nine["blocks"])
    table_text = "\n".join(block["text"] for block in _nonempty_tables(page_nine))
    assert "\n" in table_text

    routes = {entry["page_index"]: entry for entry in p1["routing"]["pages"]}
    # The numeric image body is a table body already in flash, so page 10 no
    # longer needs a basic escalation; it keeps the native route.
    assert page_nine["text_source"] == "mineru_native"
    assert routes.get(9, {}).get("route", "native") == "native"
    assert routes[10]["route"] == "structured"
    assert "empty_equation" in routes[10]["reasons"]

    reference_blocks = [
        block
        for page in p1["pages"]
        for block in page["blocks"]
        if block["block_type"] == "reference"
    ]
    assert reference_blocks
    for page in p1["pages"]:
        assert reference_leaks(page["blocks"]) == 0
        for block in page["blocks"]:
            if block["section"] == "references":
                assert block["indexed"] is False


def test_p5_empty_equations_are_filled_by_basic(papers: dict[str, dict]) -> None:
    p5 = papers["P5"]
    routes = {entry["page_index"]: entry for entry in p5["routing"]["pages"]}
    assert "empty_equation" in routes[9]["reasons"]
    assert routes[9]["route"] == "structured"

    page_nine = p5["pages"][9]
    equations = [block for block in page_nine["blocks"] if block["block_type"] == "equation"]
    assert len([block for block in equations if block["text"].strip()]) >= 4
    assert page_nine["text_source"] == "mineru_basic"


def test_p6_image_tables_are_recovered_by_visual_samples(papers: dict[str, dict]) -> None:
    p6 = papers["P6"]
    for page_index in (3, 7, 8, 10):
        assert _nonempty_tables(p6["pages"][page_index]), page_index
    total_tables = sum(len(_nonempty_tables(page)) for page in p6["pages"])
    assert total_tables >= 4
    routes = {entry["page_index"]: entry for entry in p6["routing"]["pages"]}
    assert "visual_sample_table" in routes[3]["reasons"]
    assert routes[3]["route"] == "structured"
    for page in p6["pages"]:
        for block in page["blocks"]:
            if block["section"] == "references":
                assert block["indexed"] is False

    # All seven large-visual pages stay in the basic escalation (page 5 does
    # not become a table but must not be dropped), each page is parsed by basic
    # at most once, and a page without a table gain no longer pays for an
    # unnecessary standard retry.
    chunks = p6["routing"]["chunks"]
    basic_pages = [page for chunk in chunks if chunk["tier"] == "basic" for page in chunk["pages"]]
    assert sorted(basic_pages) == [3, 4, 5, 6, 7, 8, 10]
    assert len(basic_pages) == len(set(basic_pages))
    assert not any(chunk["tier"] == "standard" for chunk in chunks)


def test_mixed_scan_page_uses_ocr_and_recovers_the_text(mixed_scan: dict) -> None:
    assert [page["text_source"] for page in mixed_scan["pages"]] == [
        "mineru_native",
        "mineru_native",
        "mineru_ocr",
    ]
    assert mixed_scan["routing"]["page_routes"] == ["native", "native", "ocr"]
    assert mixed_scan["quality"] == "good"

    scan_page = mixed_scan["pages"][2]
    alnum = sum(1 for char in scan_page["text"] if char.isalnum())
    assert alnum >= 50
    ground_truth = probe_pdf(OPEN_PAPERS / "P2_generic_feedback_children.pdf")[2].text
    tokens = _recall_tokens(ground_truth)
    haystack = _recall_haystack(scan_page["text"])
    assert sum(1 for token in tokens if token in haystack) / len(tokens) >= 0.99


def test_offsets_bbox_and_routing_invariants(papers: dict[str, dict], mixed_scan: dict) -> None:
    for parsed in [*papers.values(), mixed_scan]:
        routing = parsed["routing"]
        page_count = parsed["page_count"]
        assert len(routing["page_routes"]) == page_count
        assert set(routing["page_routes"]) <= set(ROUTE_VALUES)
        assert sum(routing["counts"].values()) == page_count
        assert routing["version"] == "tiered-1"
        assert routing["probe_version"] == "probe-1"
        assert routing["adapter_version"] == "4.2.3-adapter-6"
        assert routing["mineru_version"]
        assert len(routing["chunks"]) <= 32
        assert len(routing["pages"]) <= 200
        for entry in routing["pages"]:
            assert "text" not in entry and "bbox" not in entry

        assert [page["page_index"] for page in parsed["pages"]] == list(range(page_count))
        for page in parsed["pages"]:
            assert page["text_source"] in {
                "mineru_native",
                "mineru_basic",
                "mineru_ocr",
                "mineru_standard",
                "mineru_rotation",
                "unavailable",
            }
            assert len(page["text_source"]) <= 20
            assert [block["block_no"] for block in page["blocks"]] == list(range(len(page["blocks"])))
            for block in page["blocks"]:
                assert page["text"][block["char_start"] : block["char_end"]] == block["text"]
                x0, y0, x1, y1 = block["bbox"]
                assert 0.0 <= x0 < x1 <= 1.0
                assert 0.0 <= y0 < y1 <= 1.0


@pytest.mark.parametrize(
    ("paper_no", "page_index"),
    [("P2", 1), ("P6", 3)],
)
def test_word_centres_fall_inside_block_bboxes(papers: dict[str, dict], paper_no: str, page_index: int) -> None:
    entry = next(item for item in SOURCES if item["paper_no"] == paper_no)
    pdf_path = OPEN_PAPERS / entry["file"]
    blocks = papers[paper_no]["pages"][page_index]["blocks"]
    with pdfplumber.open(str(pdf_path)) as pdf:
        page = pdf.pages[page_index]
        width, height = float(page.width), float(page.height)
        words = page.extract_words()
        inside = 0
        for word in words:
            cx = (float(word["x0"]) + float(word["x1"])) / 2 / width
            cy = (float(word["top"]) + float(word["bottom"])) / 2 / height
            if any(
                block["bbox"][0] - 1e-4 <= cx <= block["bbox"][2] + 1e-4
                and block["bbox"][1] - 1e-4 <= cy <= block["bbox"][3] + 1e-4
                for block in blocks
            ):
                inside += 1
    assert inside / len(words) >= 0.995, (paper_no, page_index, inside, len(words))


def test_p1_page_six_keeps_the_image_table_body(papers: dict[str, dict]) -> None:
    page = papers["P1"]["pages"][5]
    tables = [block for block in page["blocks"] if block["kind"] == "table" and block["text"].strip()]
    assert tables, [(block["block_type"], block["kind"], block["text"][:60]) for block in page["blocks"]]
    table_text = "\n".join(block["text"] for block in tables)
    assert "Spiking Neuron Network" in table_text
    assert "\n" in table_text
    assert papers["P1"]["routing"]["fidelity"]["status"] == "passed"


def test_standard_fallback_runs_a_real_standard_tier(monkeypatch) -> None:
    import app.parsing.fidelity as fidelity_module
    import app.parsing.mineru_adapter as adapter
    from app.parsing.fidelity import DocumentFidelity

    calls: list[bool] = []
    real_parse_tiered = adapter._parse_tiered

    def recording_parse_tiered(*args, force_standard: bool = False, **kwargs):
        calls.append(force_standard)
        return real_parse_tiered(*args, force_standard=force_standard, **kwargs)

    monkeypatch.setattr(adapter, "_parse_tiered", recording_parse_tiered)

    real_evaluate = fidelity_module.evaluate_fidelity
    seen = {"count": 0}

    def first_failed(*args, **kwargs):
        report = real_evaluate(*args, **kwargs)
        seen["count"] += 1
        if seen["count"] == 1:
            return DocumentFidelity("failed", report.pages, (0,), report.source_pages, {"word_glue": 1})
        return report

    monkeypatch.setattr(fidelity_module, "evaluate_fidelity", first_failed)

    entry = next(item for item in SOURCES if item["paper_no"] == "P1")
    parsed = parse_pdf_file(str(OPEN_PAPERS / entry["file"]))

    assert calls == [False, True]
    assert seen["count"] == 2
    assert parsed["routing"]["fidelity"]["fallback"] == "standard"
    assert parsed["routing"]["fidelity"]["status"] == "passed"
    assert parsed["routing"]["page_routes"] == ["standard"] * parsed["page_count"]
    assert all(page["text_source"] == "mineru_standard" for page in parsed["pages"])


def test_unavailable_standard_never_replaces_failed_fast(monkeypatch) -> None:
    import app.parsing.mineru_adapter as adapter
    from app.services.documents_persist import _fidelity_failure

    calls: list[bool] = []

    def fake_parse_tiered(probes, probe_failed, page_count, page_sizes, executor, *, force_standard: bool = False):
        calls.append(force_standard)
        pages = [
            {
                "page_index": index,
                "width": 612.0,
                "height": 792.0,
                "rotation": 0,
                "text": "",
                "text_source": "unavailable",
                "blocks": [],
            }
            for index in range(page_count)
        ]
        routes = ["unavailable"] * page_count
        if force_standard:
            fidelity = {
                "status": "not_applicable",
                "score": 1.0,
                "source_pages": 0,
                "failed_pages": [],
                "reason_counts": {},
                "metrics": [],
            }
        else:
            fidelity = {
                "status": "failed",
                "score": 0.0,
                "source_pages": 1,
                "failed_pages": [0],
                "reason_counts": {"text_loss": 1},
                "metrics": [
                    {
                        "page_index": 0,
                        "word_boundary": None,
                        "text_recall": 0.0,
                        "table_recall": None,
                        "table_rows": [0, 0],
                        "table_columns": [0, 0],
                        "reasons": ["text_loss"],
                    }
                ],
            }
        routing = {"version": "tiered-1", "adapter_version": "4.2.3-adapter-6", "fidelity": fidelity}
        return pages, routes, routing, {"quality": "no_text_layer", "text_layer_ratio": 0.0}

    monkeypatch.setattr(adapter, "_parse_tiered", fake_parse_tiered)
    entry = next(item for item in SOURCES if item["paper_no"] == "P1")
    parsed = parse_pdf_file(str(OPEN_PAPERS / entry["file"]))

    assert calls == [False, True]
    assert parsed["routing"]["fidelity"]["status"] == "failed"
    assert "fallback" not in parsed["routing"]["fidelity"]
    failure = _fidelity_failure(parsed, "doc_test")
    assert failure is not None and failure.code == "PARSE_FIDELITY_FAILED"


def test_standard_cannot_hide_a_fast_failed_page_as_unavailable(monkeypatch) -> None:
    import app.parsing.mineru_adapter as adapter
    from app.services.documents_persist import _fidelity_failure

    calls: list[bool] = []

    def fake_parse_tiered(probes, probe_failed, page_count, page_sizes, executor, *, force_standard: bool = False):
        calls.append(force_standard)
        pages = []
        for index in range(page_count):
            text = ""
            text_source = "unavailable"
            if index == 0:
                text = "healthy page body"
                text_source = "mineru_standard" if force_standard else "mineru_native"
            elif index == 1 and not force_standard:
                text = "fast failed page body"
                text_source = "mineru_native"
            pages.append(
                {
                    "page_index": index,
                    "width": 612.0,
                    "height": 792.0,
                    "rotation": 0,
                    "text": text,
                    "text_source": text_source,
                    "blocks": [],
                }
            )
        if force_standard:
            routes = ["standard" if index == 0 else "unavailable" for index in range(page_count)]
            fidelity = {
                "status": "passed",
                "score": 1.0,
                "source_pages": 1,
                "failed_pages": [],
                "reason_counts": {},
                "metrics": [
                    {
                        "page_index": 0,
                        "word_boundary": 1.0,
                        "text_recall": 1.0,
                        "table_recall": None,
                        "table_rows": [0, 0],
                        "table_columns": [0, 0],
                        "reasons": [],
                    }
                ],
            }
        else:
            routes = ["native" if index < 2 else "unavailable" for index in range(page_count)]
            fidelity = {
                "status": "failed",
                "score": 0.5,
                "source_pages": 2,
                "failed_pages": [1],
                "reason_counts": {"text_loss": 1},
                "metrics": [
                    {
                        "page_index": 0,
                        "word_boundary": 1.0,
                        "text_recall": 1.0,
                        "table_recall": None,
                        "table_rows": [0, 0],
                        "table_columns": [0, 0],
                        "reasons": [],
                    },
                    {
                        "page_index": 1,
                        "word_boundary": 0.5,
                        "text_recall": 0.5,
                        "table_recall": None,
                        "table_rows": [0, 0],
                        "table_columns": [0, 0],
                        "reasons": ["text_loss"],
                    },
                ],
            }
        routing = {"version": "tiered-1", "adapter_version": "4.2.3-adapter-6", "fidelity": fidelity}
        return pages, routes, routing, {"quality": "partial", "text_layer_ratio": 0.5}

    monkeypatch.setattr(adapter, "_parse_tiered", fake_parse_tiered)
    entry = next(item for item in SOURCES if item["paper_no"] == "P1")
    parsed = parse_pdf_file(str(OPEN_PAPERS / entry["file"]))

    assert calls == [False, True]
    assert parsed["routing"]["fidelity"]["status"] == "failed"
    assert "fallback" not in parsed["routing"]["fidelity"]
    assert parsed["pages"][1]["text"] == "fast failed page body"
    failure = _fidelity_failure(parsed, "doc_test")
    assert failure is not None and failure.code == "PARSE_FIDELITY_FAILED"
