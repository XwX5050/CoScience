"""Round-4 parsing edges from the independent review.

RED-first coverage for four combined defects:

- paragraph grouping must keep the legacy single band: splitting ruled grids is
  only a classification concern, so compact multi-table pages keep their
  baseline block/Evidence-ID boundaries (middle prose may ride along);
- grid connectivity tolerates 6pt partial/offset rules and falls back to the
  legacy band when connected-grid splitting yields nothing, so a ruled table
  never degrades to plain text;
- a manual ``low_confidence`` decision keeps only the confidence; it does not
  freeze the state, so the same quote revives after an automatic supersede
  (only human ``invalid``/``superseded`` stay frozen);
- restoring a deleted document keeps the most recent failed parse instead of
  recomputing ``parsed``/``analyzed``, while ``parsed_degraded`` still restores.
"""

from __future__ import annotations

import copy
import pathlib
from types import SimpleNamespace
from typing import Any

import pdfplumber
from sqlalchemy import select

from app.errors import CoScienceError
from app.models import Block, Document, Evidence, Revision
from app.parsing.pdf import parse_pdf_file
from app.parsing.pdf_sources import _grouping_table_zones, _ruled_table_zones
from app.services import documents as documents_service
from tests.conftest import import_corpus, wait_task

# ---------------------------------------------------------------------------
# PDF/page fixtures
# ---------------------------------------------------------------------------


def _compact_two_table_pdf(tmp_path: pathlib.Path) -> pathlib.Path:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Table, TableStyle

    styles = getSampleStyleSheet()

    def ruled(rows: list[list[str]]) -> Table:
        table = Table(rows)
        table.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.6, colors.black)]))
        return table

    target = tmp_path / "review_compact_two_tables.pdf"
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


def _offset_grid_pdf(tmp_path: pathlib.Path) -> pathlib.Path:
    """Ruled grid whose vertical rules stop 4pt short of the outer rows.

    Two-point connectivity leaves the top/bottom row rules outside the
    component; the table must still be classified as table (legacy fallback).
    """
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas

    target = tmp_path / "review_offset_grid.pdf"
    c = canvas.Canvas(str(target), pagesize=A4, invariant=1, pageCompression=1)
    c.setLineWidth(0.6)
    for y in (650, 620, 590, 560):
        c.line(100, y, 400, y)
    for x in (100, 200, 300, 400):
        c.line(x, 646, x, 564)
    c.setFont("Helvetica", 10)
    c.drawString(110, 632, "Group")
    c.drawString(210, 632, "N")
    c.drawString(310, 632, "Effect size")
    c.drawString(110, 602, "Immediate feedback")
    c.drawString(210, 602, "96")
    c.drawString(310, 602, "0.31")
    c.drawString(60, 520, "Body text outside the ruled table stays ordinary text.")
    c.showPage()
    c.save()
    return target


def _stroke(x0: float, x1: float, top: float, bottom: float) -> dict[str, float]:
    return {"x0": x0, "x1": x1, "y0": top, "y1": bottom, "top": top, "bottom": bottom}


def _fake_page(horizontals: list[tuple[float, float, float]], verticals: list[tuple[float, float, float]]) -> Any:
    return SimpleNamespace(
        rects=[],
        lines=[
            *[_stroke(x0, x1, y, y) for x0, x1, y in horizontals],
            *[_stroke(x, x, top, bottom) for x, top, bottom in verticals],
        ],
    )


# ---------------------------------------------------------------------------
# Concern 1: grouping stays on the legacy band; split zones only classify
# ---------------------------------------------------------------------------


def test_compact_multi_table_page_separates_body_from_tables(tmp_path: pathlib.Path) -> None:
    pdf_path = _compact_two_table_pdf(tmp_path)
    with pdfplumber.open(str(pdf_path)) as pdf:
        page = pdf.pages[0]
        split_zones = _ruled_table_zones(page)
        grouping_zones = _grouping_table_zones(page)

    assert len(split_zones) == 2, split_zones
    assert len(grouping_zones) == 1, grouping_zones
    grouped = grouping_zones[0]
    # The legacy band spans both ruled tables (and the prose between them).
    assert grouped[1] <= split_zones[0][1]
    assert grouped[3] >= split_zones[1][3]

    parsed_blocks = [block for page_data in parse_pdf_file(str(pdf_path))["pages"] for block in page_data["blocks"]]
    middle = [block for block in parsed_blocks if "MIDDLE BODY PARAGRAPH" in block["text"]]
    assert middle, [block["text"][:80] for block in parsed_blocks]
    assert all(block["kind"] == "text" for block in middle)
    assert any("Immediate feedback" in block["text"] and block["kind"] == "table" for block in parsed_blocks)
    assert any("Peer assessment" in block["text"] and block["kind"] == "table" for block in parsed_blocks)


def test_grid_connectivity_tolerance_is_at_least_six_points() -> None:
    """Two genuinely separate grids; the first has 5pt-inset vertical rules.

    A far page-border rule disqualifies the legacy single band, so the split
    result is the only classification source. With 2pt connectivity the inset
    grid loses its outer row rules and disappears; 6pt keeps both grids.
    """
    horizontals = [
        *[(50.0, 350.0, y) for y in (100.0, 130.0, 160.0, 190.0)],
        *[(50.0, 350.0, y) for y in (250.0, 280.0, 310.0, 340.0)],
    ]
    verticals = [
        *[(x, 105.0, 185.0) for x in (50.0, 150.0, 250.0, 350.0)],
        *[(x, 250.0, 340.0) for x in (50.0, 150.0, 250.0, 350.0)],
        # page-border rules far outside the bands: legacy band must be rejected.
        (20.0, 0.0, 400.0),
        (380.0, 0.0, 400.0),
    ]
    page = _fake_page(horizontals, verticals)

    zones = _ruled_table_zones(page)
    assert len(zones) == 2, zones
    assert zones[0][1] == 100.0 and zones[0][3] == 190.0, zones
    assert zones[1][1] == 250.0 and zones[1][3] == 340.0, zones


def test_split_without_connected_grid_falls_back_to_legacy_band() -> None:
    """Vertical rules are 8pt short of every row rule: no connected grid.

    The legacy band still describes a ruled table area, so the page must not be
    reclassified as plain text.
    """
    horizontals = [(50.0, 350.0, y) for y in (100.0, 130.0, 160.0, 190.0)]
    verticals = [(x, 108.0, 182.0) for x in (50.0, 150.0, 250.0, 350.0)]
    page = _fake_page(horizontals, verticals)

    assert _ruled_table_zones(page) == [(50.0, 100.0, 350.0, 190.0)]


def test_offset_grid_table_text_stays_table(tmp_path: pathlib.Path) -> None:
    pdf_path = _offset_grid_pdf(tmp_path)
    blocks = [block for page in parse_pdf_file(str(pdf_path))["pages"] for block in page["blocks"]]
    table_blocks = [block for block in blocks if block["kind"] == "table"]
    assert any("Immediate feedback" in block["text"] for block in table_blocks), [
        (block["kind"], block["text"][:60]) for block in blocks
    ]
    assert any("Group" in block["text"] for block in table_blocks), [block["text"][:60] for block in table_blocks]
    outside = [block for block in blocks if "outside the ruled table" in block["text"]]
    assert outside and all(block["kind"] == "text" for block in outside), outside


# ---------------------------------------------------------------------------
# Concern 2: low_confidence only keeps confidence; auto-supersede can revive
# ---------------------------------------------------------------------------


def _parsed_document(client: Any, corpus: list[pathlib.Path], name: str) -> tuple[str, str]:
    project = client.post("/api/v1/projects", json={"name": name}).json()
    imported = import_corpus(client, project["id"], corpus[:1])
    document_id = imported["files"][0]["document_id"]
    task = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"}).json()
    assert wait_task(client, task["task_id"])["state"] == "complete"
    return project["id"], document_id


def _drop_parsed_blocks(parsed: dict[str, Any], blocks: list[Block]) -> dict[str, Any]:
    updated = copy.deepcopy(parsed)
    targets = {(block.page_index, block.block_no) for block in blocks}
    for page in updated["pages"]:
        page["blocks"] = [
            block for block in page["blocks"] if (page["page_index"], block["block_no"]) not in targets
        ]
    return updated


def test_manual_superseded_decision_on_auto_superseded_row_stays_frozen(client, live_server, corpus) -> None:
    """A human re-affirming ``superseded`` is a state decision, not a no-op.

    Confidence did not move in this revision, so it must keep the row frozen
    even though the row was already auto-superseded before the decision.
    """
    project_id, document_id = _parsed_document(client, corpus, "人工再次失效证据")
    listing = client.get(
        "/api/v1/evidence",
        params={"project_id": project_id, "document_id": document_id, "limit": 1},
    ).json()
    evidence = listing["results"][0]
    db = live_server["app"].state.db
    with db.session() as session:
        parsed = parse_pdf_file(session.get(Document, document_id).stored_path)
        row = session.get(Evidence, evidence["evidence_id"])
        block = session.get(Block, row.block_id)
        documents_service.persist_parse(
            session, live_server["settings"], document_id, _drop_parsed_blocks(parsed, [block]), run_id="review-drop"
        )
        session.flush()
        assert session.get(Evidence, evidence["evidence_id"]).state == "superseded"

    marked = client.post(
        f"/api/v1/evidence/{evidence['evidence_id']}/verify",
        json={"state": "superseded", "reason": "人工再次确认不可引用"},
    )
    assert marked.status_code == 200, marked.text

    with db.session() as session:
        documents_service.persist_parse(session, live_server["settings"], document_id, parsed, run_id="review-return")
        session.flush()
        frozen = session.get(Evidence, evidence["evidence_id"])
        assert frozen is not None
        assert frozen.state == "superseded", "a human superseded decision must stay frozen"


def test_low_confidence_revives_with_the_same_quote_after_auto_supersede(client, live_server, corpus) -> None:
    project_id, document_id = _parsed_document(client, corpus, "低置信度证据复活")
    listing = client.get(
        "/api/v1/evidence",
        params={"project_id": project_id, "document_id": document_id, "limit": 1},
    ).json()
    evidence = listing["results"][0]
    lowered = client.post(
        f"/api/v1/evidence/{evidence['evidence_id']}/verify",
        json={"confidence": "low_confidence", "reason": "人工降低置信度"},
    )
    assert lowered.status_code == 200, lowered.text
    assert lowered.json()["state"] == "active"
    assert lowered.json()["confidence"] == "low_confidence"

    db = live_server["app"].state.db
    with db.session() as session:
        parsed = parse_pdf_file(session.get(Document, document_id).stored_path)
        row = session.get(Evidence, evidence["evidence_id"])
        block = session.get(Block, row.block_id)
        documents_service.persist_parse(
            session, live_server["settings"], document_id, _drop_parsed_blocks(parsed, [block]), run_id="review-drop"
        )
        session.flush()
        assert session.get(Evidence, evidence["evidence_id"]).state == "superseded"

        documents_service.persist_parse(session, live_server["settings"], document_id, parsed, run_id="review-return")
        session.flush()
        revived = session.get(Evidence, evidence["evidence_id"])
        assert revived is not None
        assert revived.state == "active", "low_confidence must not freeze the state against an automatic supersede"
        assert revived.confidence == "low_confidence", "the human confidence decision is preserved"
        revival_revisions = [
            revision
            for revision in session.execute(
                select(Revision).where(Revision.entity_type == "evidence", Revision.entity_id == revived.id)
            ).scalars()
            if revision.actor == "system" and (revision.next_json or {}).get("state") == "active"
        ]
        assert revival_revisions, "the revival must stay auditable as a system revision"


# ---------------------------------------------------------------------------
# Concern 3: restore keeps failed / parsed_degraded
# ---------------------------------------------------------------------------


def _stored_path(live_server: Any, document_id: str) -> pathlib.Path:
    with live_server["app"].state.db.session() as session:
        document = session.get(Document, document_id)
        assert document is not None
        return pathlib.Path(document.stored_path)


def _fail_parse(client: Any, live_server: Any, document_id: str) -> None:
    """Record a real failed parse through the persistence service.

    The task runner currently catches parse errors at the step level without
    touching the document row (outside this review's file scope), so the test
    drives ``parse_document`` itself: it marks the document failed, then raises.
    """
    stored = _stored_path(live_server, document_id)
    original = stored.read_bytes()
    try:
        stored.write_bytes(b"not a valid pdf")
        with live_server["app"].state.db.session() as session:
            try:
                documents_service.parse_document(session, live_server["settings"], document_id)
            except CoScienceError as exc:
                assert exc.code == "PDF_CORRUPTED", exc.code
                session.commit()
    finally:
        stored.write_bytes(original)
    detail = client.get(f"/api/v1/documents/{document_id}").json()
    assert detail["status"] == "failed", detail
    assert detail["quality"] == "corrupted", detail


def test_restore_keeps_failed_parse_instead_of_parsed(client, live_server, corpus) -> None:
    _, document_id = _parsed_document(client, corpus, "恢复失败解析")
    assert client.get(f"/api/v1/documents/{document_id}").json()["status"] == "parsed"

    _fail_parse(client, live_server, document_id)
    assert client.delete(f"/api/v1/documents/{document_id}").status_code == 200
    restored = client.post(f"/api/v1/documents/{document_id}/restore")
    assert restored.status_code == 200, restored.text
    assert restored.json()["status"] == "failed", restored.json()
    assert client.get(f"/api/v1/documents/{document_id}").json()["status"] == "failed"


def test_restore_keeps_failed_status_after_failed_task_reparse(client, live_server, corpus) -> None:
    """The normal reprocess task records a failed parse step (not a ParseRun).

    Restore must treat that latest failed attempt as the document's outcome
    instead of resurrecting an older successful parse.
    """
    _, document_id = _parsed_document(client, corpus, "任务失败后恢复")
    stored = _stored_path(live_server, document_id)
    original = stored.read_bytes()
    try:
        stored.write_bytes(b"not a valid pdf")
        task = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"}).json()
        assert wait_task(client, task["task_id"])["state"] == "failed"
    finally:
        stored.write_bytes(original)

    assert client.delete(f"/api/v1/documents/{document_id}").status_code == 200
    restored = client.post(f"/api/v1/documents/{document_id}/restore")
    assert restored.status_code == 200, restored.text
    assert restored.json()["status"] == "failed", restored.json()


def test_restore_keeps_failed_parse_instead_of_analyzed(client, live_server, corpus) -> None:
    project_id, document_id = _parsed_document(client, corpus, "恢复失败而非已分析")
    task = client.post(f"/api/v1/projects/{project_id}/analyze", json={"document_ids": [document_id]}).json()
    assert wait_task(client, task["task_id"])["state"] == "complete"
    assert client.get(f"/api/v1/documents/{document_id}").json()["status"] == "analyzed"

    _fail_parse(client, live_server, document_id)
    assert client.delete(f"/api/v1/documents/{document_id}").status_code == 200
    restored = client.post(f"/api/v1/documents/{document_id}/restore")
    assert restored.status_code == 200, restored.text
    assert restored.json()["status"] == "failed", restored.json()


def _degraded_pdf(tmp_path: pathlib.Path) -> pathlib.Path:
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas

    target = tmp_path / "review_no_text_layer.pdf"
    c = canvas.Canvas(str(target), pagesize=A4, invariant=1, pageCompression=1)
    c.setFillColorRGB(0.4, 0.4, 0.4)
    c.rect(100, 100, 300, 300, fill=1, stroke=1)
    c.showPage()
    c.save()
    return target


def test_restore_keeps_parsed_degraded_status(client, tmp_path: pathlib.Path) -> None:
    project = client.post("/api/v1/projects", json={"name": "恢复降级解析"}).json()
    imported = import_corpus(client, project["id"], [_degraded_pdf(tmp_path)])
    document_id = imported["files"][0]["document_id"]
    task = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"}).json()
    assert wait_task(client, task["task_id"])["state"] == "complete"
    detail = client.get(f"/api/v1/documents/{document_id}").json()
    assert detail["status"] == "parsed_degraded", detail
    assert detail["quality"] == "no_text_layer", detail

    assert client.delete(f"/api/v1/documents/{document_id}").status_code == 200
    restored = client.post(f"/api/v1/documents/{document_id}/restore")
    assert restored.status_code == 200, restored.text
    assert restored.json()["status"] == "parsed_degraded", restored.json()
