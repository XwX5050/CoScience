"""Freeze the pre-refactor parser output used by ``test_refactor_parsing_compat``.

This is a deliberate, one-off fixture generator, not a test.  It requires the
local ``.temp`` backup of the monolithic pre-refactor parser; the test suite
itself only reads the committed golden JSON and the frozen controlled PDF.

Run from ``server/``:

    .venv/bin/python tests/freeze_parsing_golden.py

The generated files are:

* ``fixtures/expected/parsing_compat_golden.json`` -- page/block text,
  ``block_no``, bbox, kind, section, indexed flags and per-block Evidence IDs.
* ``fixtures/expected/spaced_two_tables.pdf`` -- the controlled dual-table PDF,
  frozen so its geometry cannot drift with the installed reportlab version.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import pathlib
import sys
from datetime import UTC, datetime
from typing import Any

SERVER_ROOT = pathlib.Path(__file__).resolve().parents[1]
ROOT = SERVER_ROOT.parent
sys.path.insert(0, str(SERVER_ROOT))

from app.parsing.pdf import PARSER_MAJOR  # noqa: E402
from app.services.evidence import build_evidence_id  # noqa: E402

BASELINE_RELATIVE = pathlib.Path(".temp/backend-refactor-baseline-20261126/app/parsing/pdf.py")
BASELINE_PDF = ROOT / BASELINE_RELATIVE
GOLDEN_PATH = ROOT / "fixtures" / "expected" / "parsing_compat_golden.json"
CONTROLLED_PATH = ROOT / "fixtures" / "expected" / "spaced_two_tables.pdf"
PROJECT_ID = "prj_compat"
DOCUMENT_ID = "doc_compat"
OPEN_PAPER_NAMES = (
    "P2_generic_feedback_children.pdf",
    "P3_deferred_feedback_category_learning.pdf",
    "P4_podcast_driving_retention.pdf",
)
_METADATA_KEYS = (
    "title",
    "authors",
    "year",
    "doi",
    "page_count",
    "quality",
    "text_layer_ratio",
    "parser_name",
    "parser_version",
)


def _sha256(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _load_baseline_parser() -> Any:
    assert BASELINE_PDF.is_file(), (
        f"pre-refactor parser backup is missing at {BASELINE_PDF}; "
        "the golden fixture can only be regenerated where that backup exists"
    )
    spec = importlib.util.spec_from_file_location("refactor_baseline_pdf", BASELINE_PDF)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["refactor_baseline_pdf"] = module
    spec.loader.exec_module(module)
    return module


def _build_controlled_pdf(target: pathlib.Path) -> None:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    styles = getSampleStyleSheet()

    def ruled(rows: list[list[str]]) -> Table:
        table = Table(rows)
        table.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.6, colors.black)]))
        return table

    target.parent.mkdir(parents=True, exist_ok=True)
    SimpleDocTemplate(str(target), pagesize=A4).build(
        [
            Paragraph("Intro paragraph before the tables.", styles["BodyText"]),
            Spacer(1, 36),
            ruled([["Group", "N", "Effect size"], ["Immediate feedback", "96", "0.31"]]),
            Spacer(1, 36),
            Paragraph("MIDDLE BODY PARAGRAPH between the two ruled tables stays ordinary text.", styles["BodyText"]),
            Spacer(1, 36),
            ruled([["Group", "N", "Effect size"], ["Peer assessment", "212", "0.18"]]),
            Spacer(1, 36),
            Paragraph("Closing body paragraph after the tables.", styles["BodyText"]),
        ]
    )


def _document(parsed: dict[str, Any]) -> dict[str, Any]:
    pages: list[dict[str, Any]] = []
    evidence_ids: list[str] = []
    for page in parsed["pages"]:
        blocks: list[dict[str, Any]] = []
        for block in page["blocks"]:
            indexed = bool(block["indexed"]) and bool(block["text"].strip())
            evidence_id = (
                build_evidence_id(
                    PROJECT_ID,
                    DOCUMENT_ID,
                    page["page_index"],
                    block["block_no"],
                    block["text"],
                    parser_major=PARSER_MAJOR,
                )
                if indexed
                else None
            )
            if evidence_id is not None:
                evidence_ids.append(evidence_id)
            blocks.append(
                {
                    "block_no": block["block_no"],
                    "reading_order": block["reading_order"],
                    "bbox": block["bbox"],
                    "text": block["text"],
                    "kind": block["kind"],
                    "section": block["section"],
                    "indexed": block["indexed"],
                    "evidence_id": evidence_id,
                }
            )
        pages.append(
            {
                "page_index": page["page_index"],
                "width": page["width"],
                "height": page["height"],
                "rotation": page["rotation"],
                "text": page["text"],
                "text_source": page["text_source"],
                "blocks": blocks,
            }
        )
    return {
        "metadata": {key: parsed[key] for key in _METADATA_KEYS},
        "pages": pages,
        "evidence_ids": evidence_ids,
    }


def main() -> None:
    baseline = _load_baseline_parser()
    if getattr(baseline, "PARSER_MAJOR", PARSER_MAJOR) != PARSER_MAJOR:
        raise SystemExit(f"baseline parser major {baseline.PARSER_MAJOR} != current {PARSER_MAJOR}")

    _build_controlled_pdf(CONTROLLED_PATH)

    pdfs = {name: ROOT / "fixtures" / "open-papers" / name for name in OPEN_PAPER_NAMES}
    pdfs[CONTROLLED_PATH.name] = CONTROLLED_PATH

    documents: dict[str, Any] = {}
    for name, path in pdfs.items():
        assert path.is_file(), path
        documents[name] = _document(baseline.parse_pdf_file(str(path)))

    payload = {
        "provenance": {
            "generated_at_utc": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "generator": "server/tests/freeze_parsing_golden.py",
            "command": ".venv/bin/python tests/freeze_parsing_golden.py",
            "baseline_parser_source": str(BASELINE_RELATIVE),
            "baseline_parser_sha256": _sha256(BASELINE_PDF),
            "baseline_parser_version": getattr(baseline, "PARSER_VERSION", None),
            "parser_major": PARSER_MAJOR,
            "evidence_id_basis": {
                "project_id": PROJECT_ID,
                "document_id": DOCUMENT_ID,
                "parser_major": PARSER_MAJOR,
            },
            "pdfs": {name: {"path": str(path.relative_to(ROOT)), "sha256": _sha256(path)} for name, path in pdfs.items()},
        },
        "documents": documents,
    }
    GOLDEN_PATH.parent.mkdir(parents=True, exist_ok=True)
    GOLDEN_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(f"wrote {GOLDEN_PATH} ({GOLDEN_PATH.stat().st_size} bytes)")
    for name, document in documents.items():
        blocks = sum(len(page["blocks"]) for page in document["pages"])
        print(f"  {name}: pages={len(document['pages'])} blocks={blocks} evidence={len(document['evidence_ids'])}")


if __name__ == "__main__":
    main()
