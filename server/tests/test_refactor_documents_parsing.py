"""Focused regressions for the PDF/document refactor (rotation, zones, evidence, filters).

Each behavioural test below was written before the fix and failed for the stated
reason.  PDF-level tests build their own small fixtures; API tests use the
session corpus through the shared conftest helpers.
"""

from __future__ import annotations

import pathlib
import re
from typing import Any

import pytest
from sqlalchemy import select

from app.models import Block, Document, Evidence, Revision
from app.parsing.block_semantics import BLOCK_TYPES
from app.parsing.pdf import PARSER_MAJOR, _parse_pdf_file_legacy, parse_pdf_file, quote_hash
from app.services import documents as documents_service
from app.services.evidence import build_evidence_id
from tests.conftest import import_corpus, wait_task

ROTATION_TITLE = "ROTATION AWARE TITLE MARKER"
ROTATION_AUTHORS = ("Alice Smith", "Bob Jones")
ROTATION_DOI = "10.1234/rot.2024.777"


def _normalise(value: str) -> str:
    return "".join(ch.lower() for ch in value if ch.isalnum())


def _rotated_paper_pdf(tmp_path: pathlib.Path, rotation: int) -> pathlib.Path:
    from pypdf import PdfReader, PdfWriter
    from pypdf.generic import NameObject, NumberObject
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas

    base = tmp_path / f"rotation_source_{rotation}.pdf"
    width, height = A4
    c = canvas.Canvas(str(base), pagesize=A4, invariant=1, pageCompression=1)
    c.setFont("Helvetica-Bold", 20)
    c.drawString(40, height - 70, ROTATION_TITLE)
    c.setFont("Helvetica", 10)
    c.drawString(40, height - 100, "Alice Smith, Bob Jones")
    c.drawString(40, height - 115, f"doi: {ROTATION_DOI}")
    c.setFont("Helvetica", 10)
    c.drawString(40, height - 150, "Body text for rotation consistency checks stays readable.")
    c.showPage()
    c.save()

    reader = PdfReader(str(base))
    page = reader.pages[0]
    page[NameObject("/Rotate")] = NumberObject(rotation)
    writer = PdfWriter()
    writer.add_page(page)
    target = tmp_path / f"rotation_{rotation}.pdf"
    with target.open("wb") as handle:
        writer.write(handle)
    return target


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_rotated_pages_share_one_line_source_for_text_metadata_and_blocks(tmp_path: pathlib.Path, rotation: int) -> None:
    parsed = _parse_pdf_file_legacy(str(_rotated_paper_pdf(tmp_path, rotation)))
    assert _normalise(parsed["title"]) == _normalise(ROTATION_TITLE), parsed["title"]
    assert [_normalise(author) for author in parsed["authors"]] == [_normalise(author) for author in ROTATION_AUTHORS], parsed["authors"]
    assert parsed["doi"] == ROTATION_DOI, parsed["doi"]

    page = parsed["pages"][0]
    page_text = re.sub(r"\s+", " ", page["text"])
    assert ROTATION_TITLE in page_text, page["text"][:300]
    assert "Alice Smith" in page_text, page["text"][:300]
    assert ROTATION_DOI in page_text, page["text"][:300]
    assert "REKRAM" not in page_text and "100.4202" not in page_text

    blocks = page["blocks"]
    block_text = " ".join(block["text"] for block in blocks)
    assert ROTATION_TITLE in block_text
    assert "Alice Smith" in block_text
    assert ROTATION_DOI in block_text
    # Every block is made of the very lines that make up page.text.
    for block in blocks:
        assert re.sub(r"\s+", " ", block["text"]).strip() in page_text, (block["text"], page_text[:300])


def _two_table_pdf(tmp_path: pathlib.Path) -> pathlib.Path:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Table, TableStyle

    styles = getSampleStyleSheet()

    def ruled(rows: list[list[str]]) -> Table:
        table = Table(rows)
        table.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.6, colors.black)]))
        return table

    target = tmp_path / "two_tables.pdf"
    SimpleDocTemplate(str(target), pagesize=A4).build(
        [
            Paragraph("Intro paragraph before the tables.", styles["BodyText"]),
            ruled([["Group", "N", "Effect size"], ["Immediate feedback", "96", "0.31"]]),
            Paragraph("MIDDLE BODY PARAGRAPH between the two ruled tables stays ordinary text.", styles["BodyText"]),
            ruled([["Group", "N", "Effect size"], ["Peer assessment", "212", "0.18"]]),
            Paragraph("Closing body paragraph after the tables.", styles["BodyText"]),
        ]
    )
    return target


def test_compact_multi_table_page_keeps_baseline_blocks_and_evidence_ids(tmp_path: pathlib.Path) -> None:
    """Compatibility wins over isolating the middle prose of a compact page.

    The expectations below were captured once from the pre-refactor baseline
    parser (hard-coded characterization, not read from the .temp backup at test
    time).  Splitting ruled grids is only a classification concern; paragraph
    grouping keeps the legacy band, so the middle body paragraph may still ride
    along inside the merged table block.  Block count, text, block_no, bbox and
    Evidence IDs must stay identical to that baseline.
    """
    parsed = _parse_pdf_file_legacy(str(_two_table_pdf(tmp_path)))
    blocks = [block for page in parsed["pages"] for block in page["blocks"]]

    assert len(blocks) == 3, [(block["block_no"], block["text"][:60]) for block in blocks]
    assert [block["block_no"] for block in blocks] == [0, 1, 2]
    assert [block["reading_order"] for block in blocks] == [0, 1, 2]
    assert [block["text"] for block in blocks] == [
        "Intro paragraph before the tables.",
        (
            "Group N Effect size Immediate feedback 96 0.31 MIDDLE BODY PARAGRAPH between the two ruled tables "
            "stays ordinary text. Group N Effect size Peer assessment 212 0.18"
        ),
        "Closing body paragraph after the tables.",
    ]
    assert [value for block in blocks for value in block["bbox"]] == pytest.approx(
        [
            0.131032,
            0.095107,
            0.380362,
            0.106985,
            0.131032,
            0.112925,
            0.721078,
            0.210324,
            0.131032,
            0.22339,
            0.429835,
            0.235268,
        ]
    )
    evidence_ids = [build_evidence_id("prj", "doc", 0, block["block_no"], block["text"]) for block in blocks]
    assert evidence_ids == [
        "EV-PRJ-DOC-1-0-0-E41C05D962",
        "EV-PRJ-DOC-1-0-1-9A6181850C",
        "EV-PRJ-DOC-1-0-2-A31B813C2D",
    ]

    # The legacy band spans both tables: the prose is inside the merged table
    # block, which still keeps the table classification for its table content.
    merged = blocks[1]
    assert "MIDDLE BODY PARAGRAPH" in merged["text"]
    assert merged["kind"] == "table"
    assert blocks[0]["kind"] == "text"
    assert blocks[2]["kind"] == "text"


def _parsed_document(client: Any, corpus: list[pathlib.Path], name: str) -> tuple[str, str]:
    project = client.post("/api/v1/projects", json={"name": name}).json()
    imported = import_corpus(client, project["id"], corpus[:1])
    document_id = imported["files"][0]["document_id"]
    task = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"}).json()
    finished = wait_task(client, task["task_id"])
    assert finished["state"] == "complete", finished
    return project["id"], document_id


def _active_evidence(client: Any, project_id: str, document_id: str) -> dict[str, Any]:
    response = client.get(f"/api/v1/evidence?project_id={project_id}&document_id={document_id}&limit=1")
    assert response.status_code == 200, response.text
    results = response.json()["results"]
    assert results, response.text
    return results[0]


def test_evidence_reuse_refreshes_quote_and_parser_version_with_revision(client, live_server, corpus) -> None:
    project_id, document_id = _parsed_document(client, corpus, "证据复用刷新")
    evidence = _active_evidence(client, project_id, document_id)

    db = live_server["app"].state.db
    with db.session() as session:
        old = session.get(Evidence, evidence["evidence_id"])
        assert old is not None
        block = session.get(Block, old.block_id)
        assert block is not None
        old_version = old.parser_version
        document = session.get(Document, document_id)
        assert document is not None
        parsed = parse_pdf_file(document.stored_path)
        target = next(
            item
            for page in parsed["pages"]
            if page["page_index"] == block.page_index
            for item in page["blocks"]
            if item["block_no"] == block.block_no
        )
        changed_text = target["text"].replace(" ", "  ", 1)
        assert changed_text != target["text"]
        assert quote_hash(changed_text) == old.quote_hash, "whitespace-only change must keep the same evidence ID"
        expected_start, expected_end = target["char_start"], target["char_end"]
        assert expected_end > expected_start
        target["text"] = changed_text
        parsed["parser_version"] = "1.9-refactor-test"
        documents_service.persist_parse(session, live_server["settings"], document_id, parsed, run_id="test-refresh")

        refreshed = session.get(Evidence, evidence["evidence_id"])
        assert refreshed is not None
        assert refreshed.parser_version == "1.9-refactor-test"
        assert refreshed.quote_raw == changed_text
        assert refreshed.char_start == expected_start
        assert refreshed.char_end == expected_end
        refreshed_block = session.get(Block, refreshed.block_id)
        assert refreshed_block is not None
        assert refreshed_block.char_start == expected_start
        assert refreshed_block.char_end == expected_end
        assert refreshed_block.block_type in BLOCK_TYPES
        revisions = session.execute(
            select(Revision).where(Revision.entity_type == "evidence", Revision.entity_id == evidence["evidence_id"])
        ).scalars().all()
        assert any(
            revision.previous_json.get("parser_version") == old_version
            and revision.next_json.get("parser_version") == "1.9-refactor-test"
            for revision in revisions
        ), [revision.next_json for revision in revisions]


def test_manually_superseded_evidence_is_not_revived_by_reparse(client, corpus) -> None:
    project_id, document_id = _parsed_document(client, corpus, "人工淘汰证据")
    evidence = _active_evidence(client, project_id, document_id)
    marked = client.post(
        f"/api/v1/evidence/{evidence['evidence_id']}/verify",
        json={"state": "superseded", "reason": "人工判定不再引用"},
    )
    assert marked.status_code == 200, marked.text
    reprocess = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"}).json()
    assert wait_task(client, reprocess["task_id"])["state"] == "complete"
    after = client.get(f"/api/v1/evidence/{evidence['evidence_id']}").json()
    assert after["state"] == "superseded", after


def test_document_filters_accept_real_parse_and_evidence_states(client, live_server, corpus) -> None:
    project_id, first = _parsed_document(client, corpus, "真实状态筛选")
    imported = import_corpus(client, project_id, corpus[1:2])
    second = imported["files"][0]["document_id"]
    reprocess = client.post(f"/api/v1/documents/{second}/reprocess", json={"stage": "parse"}).json()
    assert wait_task(client, reprocess["task_id"])["state"] == "complete"

    db = live_server["app"].state.db
    with db.session() as session:
        session.get(Document, first).status = "parsed_degraded"
        session.get(Document, second).status = "analyzed"
        evidence = session.execute(select(Evidence).where(Evidence.document_id == first)).scalars().first()
        assert evidence is not None
        evidence.state = "superseded"

    degraded = client.get(
        f"/api/v1/projects/{project_id}/documents", params={"parse_status": "parsed_degraded"}
    )
    assert degraded.status_code == 200, degraded.text
    assert [item["id"] for item in degraded.json()["items"]] == [first]
    analyzed = client.get(f"/api/v1/projects/{project_id}/documents", params={"parse_status": "analyzed"})
    assert analyzed.status_code == 200, analyzed.text
    assert [item["id"] for item in analyzed.json()["items"]] == [second]
    superseded = client.get(
        f"/api/v1/projects/{project_id}/documents", params={"evidence_state": "superseded"}
    )
    assert superseded.status_code == 200, superseded.text
    assert [item["id"] for item in superseded.json()["items"]] == [first]
    assert client.get(f"/api/v1/projects/{project_id}/documents", params={"evidence_state": "bogus"}).status_code == 422


def test_parse_status_filter_accepts_deleted_with_include_deleted(client, corpus) -> None:
    project = client.post("/api/v1/projects", json={"name": "删除状态筛选"}).json()
    imported = import_corpus(client, project["id"], corpus[:1])
    document_id = imported["files"][0]["document_id"]
    assert client.delete(f"/api/v1/documents/{document_id}").status_code == 200
    response = client.get(
        f"/api/v1/projects/{project['id']}/documents",
        params={"parse_status": "deleted", "include_deleted": "true"},
    )
    assert response.status_code == 200, response.text
    assert [item["id"] for item in response.json()["items"]] == [document_id]
    visible = client.get(f"/api/v1/projects/{project['id']}/documents", params={"parse_status": "deleted"})
    assert visible.status_code == 200 and visible.json()["items"] == []


def test_restore_imported_document_returns_imported_status(client, corpus) -> None:
    project = client.post("/api/v1/projects", json={"name": "恢复未解析"}).json()
    imported = import_corpus(client, project["id"], corpus[:1])
    document_id = imported["files"][0]["document_id"]
    assert client.get(f"/api/v1/documents/{document_id}").json()["status"] == "imported"
    assert client.delete(f"/api/v1/documents/{document_id}").status_code == 200
    restored = client.post(f"/api/v1/documents/{document_id}/restore")
    assert restored.status_code == 200, restored.text
    assert client.get(f"/api/v1/documents/{document_id}").json()["status"] == "imported"


def test_restore_parsed_document_returns_parsed_status(client, corpus) -> None:
    project = client.post("/api/v1/projects", json={"name": "恢复已解析"}).json()
    imported = import_corpus(client, project["id"], corpus[:1])
    document_id = imported["files"][0]["document_id"]
    task = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"}).json()
    assert wait_task(client, task["task_id"])["state"] == "complete"
    assert client.get(f"/api/v1/documents/{document_id}").json()["status"] == "parsed"
    assert client.delete(f"/api/v1/documents/{document_id}").status_code == 200
    assert client.post(f"/api/v1/documents/{document_id}/restore").status_code == 200
    assert client.get(f"/api/v1/documents/{document_id}").json()["status"] == "parsed"


def test_restore_analyzed_document_returns_analyzed_status(client, corpus) -> None:
    project = client.post("/api/v1/projects", json={"name": "恢复已分析"}).json()
    imported = import_corpus(client, project["id"], corpus[:1])
    document_id = imported["files"][0]["document_id"]
    task = client.post(f"/api/v1/projects/{project['id']}/analyze", json={"document_ids": [document_id]}).json()
    assert wait_task(client, task["task_id"])["state"] == "complete"
    assert client.get(f"/api/v1/documents/{document_id}").json()["status"] == "analyzed"
    assert client.delete(f"/api/v1/documents/{document_id}").status_code == 200
    assert client.post(f"/api/v1/documents/{document_id}/restore").status_code == 200
    assert client.get(f"/api/v1/documents/{document_id}").json()["status"] == "analyzed"


def test_evidence_id_wiring_uses_mineru_parser_major() -> None:
    explicit = build_evidence_id("prj", "doc", 2, 7, "Same quote text", parser_major=PARSER_MAJOR)
    default = build_evidence_id("prj", "doc", 2, 7, "Same quote text")
    assert PARSER_MAJOR == 3
    assert explicit != default
    assert re.search(r"-3-2-7-[0-9A-F]{10}$", explicit)


def test_public_import_paths_remain_available() -> None:
    from app.parsing import pdf, pdf_geometry, pdf_layout, pdf_metadata, pdf_sources
    from app.services import documents_persist, documents_query

    for name in ("PARSER_MAJOR", "PARSER_VERSION", "parse_pdf_file", "normalize_quote", "quote_hash", "transform_bbox"):
        assert hasattr(pdf, name), name
    assert pdf_geometry.transform_bbox((0, 0, 10, 10), 10, 10) == [0.0, 0.0, 1.0, 1.0]
    assert pdf_layout._detect_section("Abstract") == "abstract"
    assert pdf_metadata.normalize_quote("Ａ") == "a"
    assert pdf_sources._inside_zone((0.0, 0.0, 1.0, 1.0), 0.5, 0.6, 0.5, 0.6)
    assert callable(documents_persist.persist_parse)
    assert callable(documents_query.list_documents_filtered)
    for name in (
        "import_bytes",
        "document_path",
        "persist_parse",
        "parse_document",
        "soft_delete",
        "list_documents_filtered",
        "list_documents",
        "document_detail",
        "page_payload",
        "get_progress",
        "put_progress",
        "merge_preview",
    ):
        assert callable(getattr(documents_service, name)), name
