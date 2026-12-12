"""Tiered parsing structural golden (PDFBENCH30).

The golden freezes route/reason, block type, reading order, indexing, character
offsets and bbox summaries for P1-P6, a synthetic Chinese two-column page, a
mixed text/scan document, a rotated page and the legacy pdfplumber baseline.
Block text is never stored.  Wall-clock performance is measured by
``scripts/parse_benchmark.py`` and is deliberately not asserted here.

Regenerate deliberately after a parser/version change::

    server/.venv/bin/python scripts/parse_benchmark.py --write-golden
"""

from __future__ import annotations

import json
import pathlib
import sys
from typing import Any

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from scripts import parse_benchmark as benchmark  # noqa: E402

from app.parsing.block_semantics import BLOCK_TYPES, KINDS  # noqa: E402
from app.parsing.mineru_adapter import parse_pdf_file  # noqa: E402
from app.parsing.pdf import _parse_pdf_file_legacy  # noqa: E402
from app.parsing.pdf_router import count_order_violations, reference_leaks  # noqa: E402

TIERED_DOCUMENTS = ("P1", "P2", "P3", "P4", "P5", "P6", "mixed_scan", "chinese_two_column", "rotated_90")
ALL_DOCUMENTS = (*TIERED_DOCUMENTS, "legacy_P2")
BLOCK_KEYS = {
    "block_no",
    "reading_order",
    "block_type",
    "kind",
    "section",
    "indexed",
    "char_start",
    "char_end",
    "bbox",
}
LEGACY_BLOCK_KEYS = {"block_no", "reading_order", "kind", "section", "indexed", "bbox"}


@pytest.fixture(scope="module")
def golden() -> dict[str, Any]:
    assert benchmark.GOLDEN_PATH.is_file(), (
        f"tiered golden is missing at {benchmark.GOLDEN_PATH}; "
        "run `server/.venv/bin/python scripts/parse_benchmark.py --write-golden`"
    )
    return json.loads(benchmark.GOLDEN_PATH.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def synthetic(tmp_path_factory: pytest.TempPathFactory) -> dict[str, pathlib.Path]:
    return benchmark.synthetic_documents(tmp_path_factory.mktemp("tiered-golden"))


@pytest.fixture(scope="module")
def parsed(synthetic: dict[str, pathlib.Path]) -> dict[str, dict[str, Any]]:
    documents = {
        entry["paper_no"]: parse_pdf_file(str(benchmark.OPEN_PAPERS / entry["file"]))
        for entry in benchmark.paper_sources()
    }
    for name, path in synthetic.items():
        documents[name] = parse_pdf_file(str(path))
    return documents


@pytest.fixture(scope="module")
def legacy_parsed() -> dict[str, Any]:
    entry = benchmark.source_for("P2")
    return _parse_pdf_file_legacy(str(benchmark.OPEN_PAPERS / entry["file"]))


def _compare(expected: Any, actual: Any, path: str = "root") -> None:
    if isinstance(expected, dict):
        assert isinstance(actual, dict), path
        assert set(expected) == set(actual), (path, sorted(set(expected) ^ set(actual)))
        for key in expected:
            _compare(expected[key], actual[key], f"{path}.{key}")
        return
    if isinstance(expected, list):
        assert isinstance(actual, list), path
        assert len(expected) == len(actual), (path, len(expected), len(actual))
        if path.endswith("bbox"):
            for index, (old, new) in enumerate(zip(expected, actual, strict=True)):
                assert abs(float(old) - float(new)) <= 0.002, (path, index, old, new)
            return
        for index, (old, new) in enumerate(zip(expected, actual, strict=True)):
            _compare(old, new, f"{path}[{index}]")
        return
    assert expected == actual, (path, expected, actual)


def _assert_no_text(payload: Any, path: str = "root") -> None:
    if isinstance(payload, dict):
        assert "text" not in payload, path
        assert "quote" not in payload, path
        for key, value in payload.items():
            _assert_no_text(value, f"{path}.{key}")
    elif isinstance(payload, list):
        for index, value in enumerate(payload):
            _assert_no_text(value, f"{path}[{index}]")


def _blocks(document: dict[str, Any], page_index: int) -> list[dict[str, Any]]:
    return document["pages"][page_index]["blocks"]


def _nonempty(document: dict[str, Any], page_index: int, block_types: set[str]) -> list[dict[str, Any]]:
    return [
        block
        for block in _blocks(document, page_index)
        if block["block_type"] in block_types and block["text"].strip()
    ]


def test_golden_provenance_versions_and_corpus_hashes(
    golden: dict[str, Any], synthetic: dict[str, pathlib.Path]
) -> None:
    assert golden["schema_version"] == 1
    assert set(golden["documents"]) == set(ALL_DOCUMENTS)

    provenance = golden["provenance"]
    assert provenance["versions"] == benchmark._versions()
    assert provenance["versions"]["parser_version"] == "4.2.3-adapter-4"
    assert provenance["versions"]["parser_major"] == 3
    assert provenance["versions"]["routing_version"] == "tiered-1"
    assert provenance["versions"]["probe_version"] == "probe-1"
    assert provenance["versions"]["mineru_version"] == "4.2.3", (
        "golden was frozen with a different MinerU version; regenerate deliberately"
    )

    corpus = provenance["corpus"]
    for entry in benchmark.paper_sources():
        expected = corpus[entry["paper_no"]]
        path = benchmark.OPEN_PAPERS / entry["file"]
        assert expected["path"] == str(path.relative_to(ROOT))
        assert expected["sha256"] == benchmark._sha256(path)

    for name, path in synthetic.items():
        assert corpus[name]["builder"] == benchmark.SYNTHETIC_BUILDERS[name]
        assert corpus[name]["sha256"] == benchmark._sha256(path), (
            f"{name} fixture changed; regenerate the golden deliberately"
        )

    legacy = corpus["legacy_P2"]
    legacy_path = benchmark.OPEN_PAPERS / benchmark.source_for("P2")["file"]
    assert legacy["sha256"] == benchmark._sha256(legacy_path)
    assert legacy["parser"] == "pdfplumber/1.2"

    assert benchmark.LEGACY_GOLDEN_PATH.is_file()
    legacy_golden = json.loads(benchmark.LEGACY_GOLDEN_PATH.read_text(encoding="utf-8"))
    assert legacy_golden["provenance"]["parser_major"] == 1


def test_golden_matches_current_parser_output(
    golden: dict[str, Any], parsed: dict[str, dict[str, Any]], legacy_parsed: dict[str, Any]
) -> None:
    for name in TIERED_DOCUMENTS:
        _compare(golden["documents"][name], benchmark.summarise_document(parsed[name]), name)
    _compare(golden["documents"]["legacy_P2"], benchmark.summarise_legacy(legacy_parsed), "legacy_P2")


def test_golden_stores_structure_only(golden: dict[str, Any]) -> None:
    _assert_no_text(golden)
    for name in TIERED_DOCUMENTS:
        for page in golden["documents"][name]["pages"]:
            for block in page["blocks"]:
                assert set(block) == BLOCK_KEYS, (name, page["page_index"], block)
                assert block["block_type"] in BLOCK_TYPES
                assert block["kind"] in KINDS
    for page in golden["documents"]["legacy_P2"]["pages"]:
        for block in page["blocks"]:
            assert set(block) == LEGACY_BLOCK_KEYS


def test_invariants_and_manual_checkpoints(parsed: dict[str, dict[str, Any]], legacy_parsed: dict[str, Any]) -> None:
    for name in TIERED_DOCUMENTS:
        failures = benchmark.invariant_failures(parsed[name])
        assert not failures, (name, failures)

    for paper_no in ("P1", "P2", "P3", "P4", "P5", "P6"):
        failures = benchmark.structural_failures(parsed[paper_no], paper_no)
        assert not failures, (paper_no, failures)

    chinese = parsed["chinese_two_column"]
    assert chinese["routing"]["page_routes"] == ["native"]
    chinese_blocks = chinese["pages"][0]["blocks"]
    left = [block for block in chinese_blocks if "左栏" in block["text"]]
    right = [block for block in chinese_blocks if "右栏" in block["text"]]
    assert left and right
    assert all(block["bbox"][2] < 0.55 for block in left)
    assert all(block["bbox"][0] > 0.45 for block in right)
    assert chinese_blocks.index(left[0]) < chinese_blocks.index(right[0])
    assert not any("左栏" in block["text"] and "右栏" in block["text"] for block in chinese_blocks)
    assert count_order_violations(benchmark._gate_blocks(chinese["pages"][0])) == 0

    mixed = parsed["mixed_scan"]
    assert mixed["routing"]["page_routes"] == ["native", "native", "ocr"]
    assert [page["text_source"] for page in mixed["pages"]] == [
        "mineru_native",
        "mineru_native",
        "mineru_ocr",
    ]
    assert mixed["quality"] == "good"
    assert sum(1 for char in mixed["pages"][2]["text"] if char.isalnum()) >= 50

    rotated = parsed["rotated_90"]
    assert rotated["routing"]["page_routes"] == ["rotated"]
    assert rotated["pages"][0]["text_source"] == "mineru_rotation"
    rotated_text = rotated["pages"][0]["text"].lower()
    assert "rotated line one" in rotated_text
    assert "rotated line two" in rotated_text

    assert legacy_parsed["parser_name"] == "pdfplumber"
    assert legacy_parsed["parser_version"] == "1.2"
    assert legacy_parsed["page_count"] == 6


def test_p2_headers_and_footers_are_stabilised(parsed: dict[str, dict[str, Any]]) -> None:
    pages_with_furniture = 0
    for page in parsed["P2"]["pages"]:
        blocks = page["blocks"]
        header_indexes = [index for index, block in enumerate(blocks) if block["block_type"] == "header"]
        tail_indexes = [
            index for index, block in enumerate(blocks) if block["block_type"] in {"footer", "page_number"}
        ]
        body_indexes = [
            index
            for index, block in enumerate(blocks)
            if block["block_type"] not in {"header", "footer", "page_number"}
        ]
        if not header_indexes and not tail_indexes:
            continue
        pages_with_furniture += 1
        if header_indexes and body_indexes:
            assert max(header_indexes) < min(body_indexes), page["page_index"]
        if tail_indexes and body_indexes:
            assert min(tail_indexes) > max(body_indexes), page["page_index"]
    assert pages_with_furniture >= 1


def test_references_do_not_leak_into_the_index(parsed: dict[str, dict[str, Any]]) -> None:
    for paper_no in ("P1", "P6"):
        for page in parsed[paper_no]["pages"]:
            assert reference_leaks(page["blocks"]) == 0, (paper_no, page["page_index"])
