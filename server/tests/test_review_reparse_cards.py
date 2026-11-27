"""Review regression: a no-op parse re-run keeps the current paper card.

``persist_parse`` used to demote every PaperCard on every parse.  A reparse of
the same file with the same evidence therefore dropped the current card and
the exported 5-sentence summary, even though nothing had been invalidated.
These tests pin the rule: only an actual invalidation event from this parse
(active evidence disappearing or a parser version change) may demote, and a
demoted card is never made current again by a later reparse.
"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import func, select

from app.models import Artifact, Block, Claim, Document, Evidence, EvidenceLink, ModelCall, PaperCard, ParseRun
from app.parsing.pdf import PARSER_VERSION, parse_pdf_file
from app.services import documents as documents_service
from tests.conftest import import_corpus, wait_task


def _analysed_document(client: Any, corpus: list[Any], name: str) -> tuple[dict[str, Any], str]:
    project = client.post(
        "/api/v1/projects",
        json={
            "name": name,
            "research_direction": "反馈与学习",
            "research_question": "反馈如何影响学习？",
            "purpose": "文献综述",
        },
    ).json()
    imported = import_corpus(client, project["id"], corpus[:1])
    document_id = imported["files"][0]["document_id"]
    task = client.post(f"/api/v1/projects/{project['id']}/analyze", json={"document_ids": [document_id]}).json()
    finished = wait_task(client, task["task_id"])
    assert finished["state"] == "complete", finished
    return project, document_id


def _current_cards(db: Any, document_id: str) -> list[PaperCard]:
    with db.session() as session:
        return list(
            session.execute(
                select(PaperCard)
                .where(PaperCard.document_id == document_id, PaperCard.is_current.is_(True))
                .order_by(PaperCard.artifact_version.desc())
            ).scalars()
        )


def _card_snapshot(db: Any, document_id: str) -> dict[str, Any]:
    with db.session() as session:
        cards = list(
            session.execute(
                select(PaperCard)
                .where(PaperCard.document_id == document_id, PaperCard.is_current.is_(True))
                .order_by(PaperCard.artifact_version.desc())
            ).scalars()
        )
        assert len(cards) == 1, [card.id for card in cards]
        card = cards[0]
        claims = list(
            session.execute(
                select(Claim).where(Claim.artifact_id == card.id, Claim.kind == "summary").order_by(Claim.ordinal)
            ).scalars()
        )
        claim_ids = [claim.id for claim in claims]
        links = list(
            session.execute(select(EvidenceLink).where(EvidenceLink.claim_id.in_(claim_ids or [""]))).scalars()
        )
        sentences = (card.fields_json or {}).get("summary_sentences") or []
        return {
            "card_id": card.id,
            "artifact_version": card.artifact_version,
            "summary_sentences": [
                {
                    "slot": sentence.get("slot"),
                    "text": sentence.get("text"),
                    "evidence_ids": list(sentence.get("evidence_ids") or []),
                    "statement_type": sentence.get("statement_type"),
                }
                for sentence in sentences
            ],
            "claims": [
                {
                    "id": claim.id,
                    "ordinal": claim.ordinal,
                    "slot": claim.slot,
                    "text": claim.text,
                    "statement_type": claim.statement_type,
                    "status": claim.status,
                }
                for claim in claims
            ],
            "links": sorted(
                (link.claim_id, link.evidence_id, link.relation, link.origin, link.support_level) for link in links
            ),
        }


def _export_document(client: Any, project_id: str, document_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    response = client.post("/api/v1/exports", json={"project_id": project_id, "kind": "json"})
    assert response.status_code == 201, response.text
    body = response.json()
    download = client.get(f"/api/v1/exports/{body['export_id']}/download")
    assert download.status_code == 200, download.text
    payload = json.loads(download.content)
    document = next(item for item in payload["documents"] if item["id"] == document_id)
    return body, document


def _summary_projection(sentences: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "slot": sentence.get("slot"),
            "text": sentence.get("text"),
            "evidence_ids": list(sentence.get("evidence_ids") or []),
            "statement_type": sentence.get("statement_type"),
        }
        for sentence in sentences
    ]


def _model_calls(db: Any, project_id: str) -> int:
    with db.session() as session:
        return int(
            session.execute(
                select(func.count()).select_from(ModelCall).where(ModelCall.project_id == project_id)
            ).scalar_one()
        )


def _parse_superseded_counts(db: Any, document_id: str) -> list[int]:
    with db.session() as session:
        artifacts = list(
            session.execute(
                select(Artifact)
                .where(Artifact.kind == "parse", Artifact.key == document_id)
                .order_by(Artifact.created_at, Artifact.id)
            ).scalars()
        )
        return [int((artifact.metadata_json or {}).get("superseded") or 0) for artifact in artifacts]


def _stored_parse(db: Any, document_id: str) -> dict[str, Any]:
    with db.session() as session:
        document = session.get(Document, document_id)
        assert document is not None
        return parse_pdf_file(document.stored_path)


def _linked_block(db: Any, document_id: str) -> dict[str, Any]:
    """First evidence row linked from the document's current summary card."""
    with db.session() as session:
        card = (
            session.execute(
                select(PaperCard)
                .where(PaperCard.document_id == document_id, PaperCard.is_current.is_(True))
                .order_by(PaperCard.artifact_version.desc())
            )
            .scalars()
            .first()
        )
        assert card is not None
        evidence_id = session.execute(
            select(EvidenceLink.evidence_id)
            .join(Claim, Claim.id == EvidenceLink.claim_id)
            .where(Claim.artifact_id == card.id, Claim.kind == "summary")
            .order_by(Claim.ordinal, EvidenceLink.id)
            .limit(1)
        ).scalar_one()
        evidence = session.get(Evidence, evidence_id)
        assert evidence is not None
        block = session.get(Block, evidence.block_id)
        assert block is not None
        return {
            "evidence_id": evidence_id,
            "page_index": block.page_index,
            "block_no": block.block_no,
            "bbox": list(block.bbox_json or []),
        }


def _drop_block(parsed: dict[str, Any], target: dict[str, Any]) -> dict[str, Any]:
    updated = json.loads(json.dumps(parsed))
    for page in updated["pages"]:
        if page["page_index"] != target["page_index"]:
            continue
        page["blocks"] = [item for item in page["blocks"] if item["block_no"] != target["block_no"]]
    return updated


def _move_block(parsed: dict[str, Any], target: dict[str, Any]) -> dict[str, Any]:
    updated = json.loads(json.dumps(parsed))
    for page in updated["pages"]:
        if page["page_index"] != target["page_index"]:
            continue
        for item in page["blocks"]:
            if item["block_no"] != target["block_no"]:
                continue
            x0, y0, x1, y1 = item["bbox"]
            item["bbox"] = [min(x0 + 0.01, 0.9), min(y0 + 0.01, 0.9), min(x1 + 0.01, 0.95), min(y1 + 0.01, 0.95)]
    return updated


def _persist(db: Any, settings: Any, document_id: str, parsed: dict[str, Any], run_id: str) -> dict[str, Any]:
    with db.session() as session:
        return documents_service.persist_parse(session, settings, document_id, parsed, run_id=run_id)


def test_noop_reparse_keeps_current_card_summary_links_and_export(
    client: Any, live_server: dict[str, Any], corpus: list[Any]
) -> None:
    project, document_id = _analysed_document(client, corpus, "无变化重解析保留卡片")
    project_id = project["id"]
    db = live_server["app"].state.db
    before = _card_snapshot(db, document_id)
    assert len(before["summary_sentences"]) == 5
    assert before["links"], "the analysed card must have evidence links"
    _, document_before = _export_document(client, project_id, document_id)
    assert len(document_before["summary"]) == 5
    assert document_before["evidence_ids"]
    calls_before = _model_calls(db, project_id)

    reprocess = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"}).json()
    finished = wait_task(client, reprocess["task_id"])
    assert finished["state"] == "complete", finished

    assert _parse_superseded_counts(db, document_id)[-1] == 0
    after = _card_snapshot(db, document_id)
    assert after == before
    body, document_after = _export_document(client, project_id, document_id)
    assert body["checks"]["ok"] is True, body["checks"]
    assert document_after["summary"] == document_before["summary"]
    assert len(document_after["summary"]) == 5
    assert document_after["evidence_ids"] == document_before["evidence_ids"]
    assert _model_calls(db, project_id) == calls_before
    assert client.get(f"/api/v1/documents/{document_id}").json()["status"] == "analyzed"


def test_relocated_evidence_reparse_keeps_card(client: Any, live_server: dict[str, Any], corpus: list[Any]) -> None:
    """Moving a quote is not an invalidation: the same Evidence IDs remain."""
    project, document_id = _analysed_document(client, corpus, "证据定位变化保留卡片")
    db = live_server["app"].state.db
    before = _card_snapshot(db, document_id)
    target = _linked_block(db, document_id)
    parsed = _stored_parse(db, document_id)
    moved = _move_block(parsed, target)
    assert moved != parsed

    result = _persist(db, live_server["settings"], document_id, moved, run_id="review-relocate")
    assert result["superseded"] == 0
    assert _card_snapshot(db, document_id) == before
    _, document_after = _export_document(client, project["id"], document_id)
    assert _summary_projection(document_after["summary"]) == before["summary_sentences"]


def test_missing_evidence_reparse_demotes_and_never_revives_old_card(
    client: Any, live_server: dict[str, Any], corpus: list[Any]
) -> None:
    project, document_id = _analysed_document(client, corpus, "证据消失降级卡片")
    db = live_server["app"].state.db
    before = _card_snapshot(db, document_id)
    target = _linked_block(db, document_id)
    parsed = _stored_parse(db, document_id)

    result = _persist(db, live_server["settings"], document_id, _drop_block(parsed, target), run_id="review-drop")
    assert result["superseded"] >= 1
    assert _current_cards(db, document_id) == []
    with db.session() as session:
        old_card = session.get(PaperCard, before["card_id"])
        assert old_card is not None and old_card.is_current is False
    _, document_after = _export_document(client, project["id"], document_id)
    assert document_after["summary"] == []

    # The quote comes back, but a demoted card must not be revived implicitly.
    restored = _persist(db, live_server["settings"], document_id, parsed, run_id="review-return")
    assert restored["superseded"] == 0
    assert _current_cards(db, document_id) == []
    with db.session() as session:
        old_card = session.get(PaperCard, before["card_id"])
        assert old_card is not None and old_card.is_current is False
    _, document_after_return = _export_document(client, project["id"], document_id)
    assert document_after_return["summary"] == []


def test_recorded_previous_parse_version_change_demotes_card(
    client: Any, live_server: dict[str, Any], corpus: list[Any]
) -> None:
    """The parse-run record is the parser-version provenance of the evidence."""
    project, document_id = _analysed_document(client, corpus, "记录解析版本变化降级卡片")
    db = live_server["app"].state.db
    before = _card_snapshot(db, document_id)
    with db.session() as session:
        latest_run = (
            session.execute(
                select(ParseRun)
                .where(ParseRun.document_id == document_id, ParseRun.status == "succeeded")
                .order_by(ParseRun.id.desc())
                .limit(1)
            )
            .scalars()
            .first()
        )
        assert latest_run is not None
        latest_run.parser_version = "1.1"

    parsed = _stored_parse(db, document_id)
    assert parsed["parser_version"] == PARSER_VERSION
    result = _persist(db, live_server["settings"], document_id, parsed, run_id="review-recorded-version")
    assert result["superseded"] == 0
    assert _current_cards(db, document_id) == []
    with db.session() as session:
        old_card = session.get(PaperCard, before["card_id"])
        assert old_card is not None and old_card.is_current is False


def test_parser_version_change_demotes_without_evidence_loss_and_never_revives_old_card(
    client: Any, live_server: dict[str, Any], corpus: list[Any]
) -> None:
    project, document_id = _analysed_document(client, corpus, "解析版本变化降级卡片")
    db = live_server["app"].state.db
    before = _card_snapshot(db, document_id)
    parsed = _stored_parse(db, document_id)
    parsed["parser_version"] = "9.9-review-test"

    result = _persist(db, live_server["settings"], document_id, parsed, run_id="review-version")
    assert result["superseded"] == 0, "no evidence disappeared; only the parser version moved"
    assert _current_cards(db, document_id) == []
    with db.session() as session:
        old_card = session.get(PaperCard, before["card_id"])
        assert old_card is not None and old_card.is_current is False
    _, document_after = _export_document(client, project["id"], document_id)
    assert document_after["summary"] == []

    # Parsing again with the installed version must not resurrect the card.
    original = _stored_parse(db, document_id)
    assert original["parser_version"] == PARSER_VERSION
    restored = _persist(db, live_server["settings"], document_id, original, run_id="review-version-return")
    assert restored["superseded"] == 0
    assert _current_cards(db, document_id) == []
    with db.session() as session:
        old_card = session.get(PaperCard, before["card_id"])
        assert old_card is not None and old_card.is_current is False
    _, document_after_return = _export_document(client, project["id"], document_id)
    assert document_after_return["summary"] == []
