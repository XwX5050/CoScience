"""Round-2 compatibility tests for parsing and Evidence versioning.

Concern 1: evidence auto-superseded by a parse is allowed to return to
``active`` when the identical quote reappears. A human ``invalid`` or
``superseded`` decision stays frozen; a human ``low_confidence`` decision only
keeps its confidence and does not block revival.

Concern 2: splitting a multi-table page into independent source zones may only
change ``Block.kind``.  Page/block text, ``block_no``, bbox and Evidence IDs
must stay identical to the frozen pre-refactor baseline captured in
``fixtures/expected/parsing_compat_golden.json`` for the same PDF.
"""

from __future__ import annotations

import copy
import hashlib
import json
import pathlib
from typing import Any

import pdfplumber
import pytest
from sqlalchemy import select

from app.models import Block, Document, Evidence, Revision
from app.parsing.pdf import _parse_pdf_file_legacy, parse_pdf_file
from app.parsing.pdf_sources import _inside_zone, _ruled_table_zones
from app.services import documents as documents_service
from app.services import userdata as userdata_service
from app.services.evidence import build_evidence_id
from tests.conftest import import_corpus, wait_task

ROOT = pathlib.Path(__file__).resolve().parents[2]
OPEN_PAPERS = ROOT / "fixtures" / "open-papers"
GOLDEN_PATH = ROOT / "fixtures" / "expected" / "parsing_compat_golden.json"
CONTROLLED_PDF = ROOT / "fixtures" / "expected" / "spaced_two_tables.pdf"
CONTROLLED_NAME = CONTROLLED_PDF.name
GOLDEN_PROJECT_ID = "prj_compat"
GOLDEN_DOCUMENT_ID = "doc_compat"
GOLDEN_DOCUMENT_NAMES = (
    "P2_generic_feedback_children.pdf",
    "P3_deferred_feedback_category_learning.pdf",
    "P4_podcast_driving_retention.pdf",
    CONTROLLED_NAME,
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
_PAGE_KEYS = ("page_index", "width", "height", "rotation", "text", "text_source")
_BLOCK_KEYS = ("block_no", "reading_order", "bbox", "text", "section", "indexed")


def _golden_baseline() -> dict[str, Any]:
    """Frozen output of the pre-refactor parser; tests never read ``.temp``.

    Regenerate deliberately with ``server/.venv/bin/python tests/freeze_parsing_golden.py``
    (see the provenance block for the recorded source and hashes).
    """
    assert GOLDEN_PATH.is_file(), (
        f"frozen parsing baseline is missing at {GOLDEN_PATH}; "
        "run `python tests/freeze_parsing_golden.py` from server/ with the .temp backup present"
    )
    return json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))


def _golden_document(name: str) -> dict[str, Any]:
    documents = _golden_baseline()["documents"]
    assert name in documents, f"{name} is missing from the frozen parsing baseline"
    return documents[name]


# ---------------------------------------------------------------------------
# Concern 1: Evidence version state transitions
# ---------------------------------------------------------------------------


def _import_and_parse(client: Any, corpus: list[pathlib.Path], name: str) -> tuple[str, str]:
    project = client.post("/api/v1/projects", json={"name": name}).json()
    imported = import_corpus(client, project["id"], corpus[:1])
    document_id = imported["files"][0]["document_id"]
    task = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"}).json()
    finished = wait_task(client, task["task_id"])
    assert finished["state"] == "complete", finished
    return project["id"], document_id


def _parsed_payload(session: Any, document_id: str) -> dict[str, Any]:
    document = session.get(Document, document_id)
    assert document is not None
    return parse_pdf_file(document.stored_path)


def _active_evidence(session: Any, document_id: str, limit: int) -> list[Evidence]:
    rows = list(
        session.execute(
            select(Evidence)
            .where(Evidence.document_id == document_id, Evidence.state == "active")
            .order_by(Evidence.page_index, Evidence.block_id)
            .limit(limit)
        )
        .scalars()
        .all()
    )
    assert len(rows) >= limit, len(rows)
    return rows


def _drop_blocks(parsed: dict[str, Any], blocks: list[Block]) -> dict[str, Any]:
    updated = copy.deepcopy(parsed)
    targets = {(block.page_index, block.block_no) for block in blocks}
    for page in updated["pages"]:
        page["blocks"] = [
            block for block in page["blocks"] if (page["page_index"], block["block_no"]) not in targets
        ]
    return updated


def _persist(session: Any, live_server: Any, document_id: str, parsed: dict[str, Any], run_id: str) -> None:
    documents_service.persist_parse(session, live_server["settings"], document_id, parsed, run_id=run_id)


def test_system_superseded_evidence_revives_when_the_same_quote_reappears(client, live_server, corpus) -> None:
    _, document_id = _import_and_parse(client, corpus, "系统淘汰证据复活")
    db = live_server["app"].state.db
    with db.session() as session:
        parsed = _parsed_payload(session, document_id)
        evidence = _active_evidence(session, document_id, limit=1)[0]
        evidence_id = evidence.id
        block = session.get(Block, evidence.block_id)
        assert block is not None

        _persist(session, live_server, document_id, _drop_blocks(parsed, [block]), run_id="test-drop")
        session.flush()
        dropped = session.get(Evidence, evidence_id)
        assert dropped is not None
        assert dropped.state == "superseded"
        system_revisions = [
            revision
            for revision in session.execute(select(Revision).where(Revision.entity_id == evidence_id)).scalars().all()
            if revision.actor == "system" and (revision.next_json or {}).get("state") == "superseded"
        ]
        assert system_revisions, "automatic supersede must be auditable as a system revision"

        _persist(session, live_server, document_id, parsed, run_id="test-return")
        session.flush()
        revived = session.get(Evidence, evidence_id)
        assert revived is not None
        assert revived.state == "active", "the same auto-superseded quote must become retrievable again"
        revival_revisions = [
            revision
            for revision in session.execute(select(Revision).where(Revision.entity_id == evidence_id)).scalars().all()
            if revision.actor == "system" and (revision.next_json or {}).get("state") == "active"
        ]
        assert revival_revisions, "the revival must be auditable as a system revision"


def test_legacy_auto_superseded_row_without_revision_can_revive(client, live_server, corpus) -> None:
    _, document_id = _import_and_parse(client, corpus, "旧系统淘汰证据复活")
    db = live_server["app"].state.db
    with db.session() as session:
        parsed = _parsed_payload(session, document_id)
        evidence = _active_evidence(session, document_id, limit=1)[0]
        evidence_id = evidence.id

        # Rows written by older versions were auto-superseded without a revision.
        evidence.state = "superseded"
        session.flush()
        _persist(session, live_server, document_id, parsed, run_id="test-legacy-return")
        session.flush()
        revived = session.get(Evidence, evidence_id)
        assert revived is not None
        assert revived.state == "active", "no human revision means the row was auto-superseded"


def _browse_ids(client: Any, project_id: str, document_id: str) -> set[str]:
    listing = client.get(
        "/api/v1/evidence",
        params={"project_id": project_id, "document_id": document_id, "limit": 100},
    ).json()
    return {item["evidence_id"] for item in listing["results"]}


def test_api_reparse_revives_auto_superseded_evidence(client, live_server, corpus) -> None:
    project_id, document_id = _import_and_parse(client, corpus, "API 重解析证据复活")
    evidence = client.get(
        "/api/v1/evidence",
        params={"project_id": project_id, "document_id": document_id, "limit": 1},
    ).json()["results"][0]
    assert evidence["evidence_id"] in _browse_ids(client, project_id, document_id)

    db = live_server["app"].state.db
    with db.session() as session:
        stored_path = pathlib.Path(session.get(Document, document_id).stored_path)
    original_bytes = stored_path.read_bytes()
    try:
        stored_path.write_bytes(corpus[1].read_bytes())
        task = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"}).json()
        assert wait_task(client, task["task_id"])["state"] == "complete"
        superseded = client.get(f"/api/v1/evidence/{evidence['evidence_id']}").json()
        assert superseded["state"] == "superseded"
        assert evidence["evidence_id"] not in _browse_ids(client, project_id, document_id)
    finally:
        stored_path.write_bytes(original_bytes)

    task = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"}).json()
    assert wait_task(client, task["task_id"])["state"] == "complete"
    revived = client.get(f"/api/v1/evidence/{evidence['evidence_id']}").json()
    assert revived["state"] == "active"
    assert revived["quote"] == evidence["quote"]
    assert evidence["evidence_id"] in _browse_ids(client, project_id, document_id)


def test_manual_adjudications_survive_system_supersede_and_reappearance(client, live_server, corpus) -> None:
    _, document_id = _import_and_parse(client, corpus, "人工判定证据不复活")
    db = live_server["app"].state.db
    with db.session() as session:
        parsed = _parsed_payload(session, document_id)
        rows = _active_evidence(session, document_id, limit=3)
        evidence_ids = [row.id for row in rows]
        blocks = [session.get(Block, row.block_id) for row in rows]
        assert all(block is not None for block in blocks)

        userdata_service.record_correction(
            session, evidence_ids[0], {"state": "superseded", "reason": "人工判定不再引用"}
        )
        userdata_service.record_correction(
            session,
            evidence_ids[1],
            {"state": "invalid", "confidence": "low_confidence", "reason": "人工判定不可引用"},
        )
        userdata_service.record_correction(
            session, evidence_ids[2], {"confidence": "low_confidence", "reason": "人工降低置信度"}
        )

        _persist(
            session,
            live_server,
            document_id,
            _drop_blocks(parsed, [block for block in blocks if block is not None]),
            run_id="test-manual-drop",
        )
        session.flush()
        assert session.get(Evidence, evidence_ids[0]).state == "superseded"
        assert session.get(Evidence, evidence_ids[1]).state == "invalid"
        assert session.get(Evidence, evidence_ids[2]).state == "superseded"

        _persist(session, live_server, document_id, parsed, run_id="test-manual-return")
        session.flush()
        manual_superseded = session.get(Evidence, evidence_ids[0])
        invalid = session.get(Evidence, evidence_ids[1])
        low_confidence = session.get(Evidence, evidence_ids[2])
        assert manual_superseded is not None and manual_superseded.state == "superseded"
        assert invalid is not None and invalid.state == "invalid"
        assert invalid.confidence == "low_confidence"
        # low_confidence only keeps the confidence decision: the quote is
        # allowed to revive after the automatic supersede.
        assert low_confidence is not None and low_confidence.state == "active"
        assert low_confidence.confidence == "low_confidence"


# ---------------------------------------------------------------------------
# Concern 2: multi-table zone classification characterization
# ---------------------------------------------------------------------------


def _evidence_id(page_index: int, block_no: int, text: str) -> str:
    return build_evidence_id(
        GOLDEN_PROJECT_ID,
        GOLDEN_DOCUMENT_ID,
        page_index,
        block_no,
        text,
        parser_major=1,
    )


def _evidence_ids(pages: list[dict[str, Any]]) -> list[str]:
    return [
        _evidence_id(page["page_index"], block["block_no"], block["text"])
        for page in pages
        for block in page["blocks"]
        if block["indexed"] and block["text"].strip()
    ]


def _assert_only_kind_changes(baseline: dict[str, Any], current: dict[str, Any]) -> list[dict[str, Any]]:
    for key in _METADATA_KEYS:
        assert baseline["metadata"][key] == current[key], key
    assert len(baseline["pages"]) == len(current["pages"])

    changed: list[dict[str, Any]] = []
    for old_page, new_page in zip(baseline["pages"], current["pages"], strict=True):
        for key in _PAGE_KEYS:
            assert old_page[key] == new_page[key], (old_page["page_index"], key)
        assert len(old_page["blocks"]) == len(new_page["blocks"]), old_page["page_index"]
        for old_block, new_block in zip(old_page["blocks"], new_page["blocks"], strict=True):
            for key in _BLOCK_KEYS:
                assert old_block[key] == new_block[key], (old_page["page_index"], old_block["block_no"], key)
            expected_id = old_block["evidence_id"]
            actual_id = (
                _evidence_id(old_page["page_index"], new_block["block_no"], new_block["text"])
                if new_block["indexed"] and new_block["text"].strip()
                else None
            )
            assert expected_id == actual_id, (old_page["page_index"], old_block["block_no"], "evidence_id")
            if old_block["kind"] != new_block["kind"]:
                assert (old_block["kind"], new_block["kind"]) == ("table", "text"), (
                    old_page["page_index"],
                    old_block["block_no"],
                    old_block["kind"],
                    new_block["kind"],
                )
                changed.append(
                    {
                        "page_index": old_page["page_index"],
                        "block_no": old_block["block_no"],
                        "bbox": old_block["bbox"],
                        "text": old_block["text"],
                    }
                )
    assert baseline["evidence_ids"] == _evidence_ids(current["pages"])
    return changed


def _assert_outside_table_zones(pdf_path: pathlib.Path, changed: list[dict[str, Any]]) -> None:
    with pdfplumber.open(str(pdf_path)) as pdf:
        zones_by_page: dict[int, list[tuple[float, float, float, float]]] = {}
        for item in changed:
            page = pdf.pages[item["page_index"]]
            zones = zones_by_page.setdefault(item["page_index"], _ruled_table_zones(page))
            x0, y0, x1, y1 = item["bbox"]
            centre_x = (x0 + x1) / 2 * page.width
            centre_y = (y0 + y1) / 2 * page.height
            assert not any(_inside_zone(zone, centre_y, centre_y, centre_x, centre_x) for zone in zones), (
                item["text"][:120],
                zones,
            )


def test_frozen_golden_baseline_records_its_source_and_covers_all_documents() -> None:
    golden = _golden_baseline()
    provenance = golden["provenance"]
    assert provenance["baseline_parser_source"] == (
        ".temp/backend-refactor-baseline-20261126/app/parsing/pdf.py"
    )
    assert len(provenance["baseline_parser_sha256"]) == 64
    assert provenance["parser_major"] == 1
    assert provenance["evidence_id_basis"] == {
        "project_id": GOLDEN_PROJECT_ID,
        "document_id": GOLDEN_DOCUMENT_ID,
        "parser_major": 1,
    }
    assert set(golden["documents"]) == set(GOLDEN_DOCUMENT_NAMES)

    for name, entry in provenance["pdfs"].items():
        assert name in GOLDEN_DOCUMENT_NAMES, name
        path = ROOT / entry["path"]
        assert path.is_file(), path
        assert hashlib.sha256(path.read_bytes()).hexdigest() == entry["sha256"], (name, path)

    for name, document in golden["documents"].items():
        assert document["pages"], name
        assert document["evidence_ids"], name
        assert len(document["evidence_ids"]) == len(
            [
                block
                for page in document["pages"]
                for block in page["blocks"]
                if block["indexed"] and block["text"].strip()
            ]
        ), name


@pytest.mark.parametrize(
    "name",
    ["P3_deferred_feedback_category_learning.pdf", "P4_podcast_driving_retention.pdf"],
)
def test_real_multi_table_pdf_differs_from_baseline_only_in_kind(name: str) -> None:
    pdf_path = OPEN_PAPERS / name
    assert pdf_path.exists(), pdf_path
    baseline = _golden_document(name)
    current = _parse_pdf_file_legacy(str(pdf_path))
    changed = _assert_only_kind_changes(baseline, current)
    assert changed, "real multi-table pages must exercise the table -> text reclassification"
    _assert_outside_table_zones(pdf_path, changed)


def test_controlled_multi_table_pdf_differs_only_in_kind() -> None:
    pdf_path = CONTROLLED_PDF
    assert pdf_path.exists(), pdf_path
    baseline = _golden_document(CONTROLLED_NAME)
    current = _parse_pdf_file_legacy(str(pdf_path))
    changed = _assert_only_kind_changes(baseline, current)
    assert changed, [block["kind"] for page in current["pages"] for block in page["blocks"]]
    assert all("MIDDLE BODY PARAGRAPH" in item["text"] for item in changed), changed
    _assert_outside_table_zones(pdf_path, changed)

    new_blocks = [block for page in current["pages"] for block in page["blocks"]]
    assert any("Immediate feedback" in block["text"] and block["kind"] == "table" for block in new_blocks)
    assert any("Peer assessment" in block["text"] and block["kind"] == "table" for block in new_blocks)


def test_single_table_paper_keeps_baseline_classification() -> None:
    pdf_path = OPEN_PAPERS / "P2_generic_feedback_children.pdf"
    baseline = _golden_document(pdf_path.name)
    current = _parse_pdf_file_legacy(str(pdf_path))
    assert _assert_only_kind_changes(baseline, current) == []
