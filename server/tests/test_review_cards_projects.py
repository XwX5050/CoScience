"""Independent review regressions: summary negative checks and default templates.

These lock the round-4 combination defects before the fix:

- every explicit ``not_reported`` summary slot persists exactly one
  claim-linked ``NegativeCheck`` computed from ``keywords_for(slot)``; no
  ``claim_id`` NULL orphan rows and no duplicate retrieval traces;
- a substantive ``direct`` summary without evidence is stored as
  ``unverified`` + verification note + needs_review instead of being silently
  rewritten to ``not_reported`` (only an explicit model ``not_reported`` runs
  the real negative check); a legal evidence-backed ``direct`` is unchanged;
- project creation and the legacy ``resolve_template`` fallback build the
  default template through one helper, yield the same content hash, and do not
  alias the module-level field list.
"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import func, select

from app.config import Settings
from app.db import Database, ensure_fts
from app.ids import new_id
from app.models import (
    Block,
    Claim,
    Document,
    Evidence,
    NegativeCheck,
    Page,
    ParseRun,
    Project,
    RetrievalTrace,
    Template,
)
from app.services import projects as projects_service
from app.services import templates as templates_service
from app.services.keywords import keywords_for
from app.services.paper_cards import SUMMARY_SLOTS, generate_paper_card
from app.services.templates import content_hash, create_template, patch_template, resolve_template, template_fields
from tests.test_ai_card_matrix_integration import card_group_arguments

QUOTE = "alpha beta gamma delta epsilon"


@pytest.fixture()
def runtime(tmp_path):
    settings = Settings(mode="mock", data_dir=tmp_path, log_dir=tmp_path / "logs")
    db = Database(settings)
    db.migrate()
    ensure_fts(db.engine)
    yield db
    db.dispose()


def _seed_document(db: Database, *, quote: str = QUOTE) -> tuple[str, str, str]:
    project_id = new_id("prj")
    document_id = new_id("doc")
    parse_run_id = new_id("run")
    page_id = new_id("pg")
    block_id = new_id("blk")
    evidence_id = f"EV-{new_id('ev')}"
    with db.session() as session:
        session.add(Project(id=project_id, name="负向检查项目"))
        session.flush()
        session.add(
            Document(
                id=document_id,
                project_id=project_id,
                paper_no="P1",
                title="A paper",
                file_sha256="f" * 64,
                stored_path="/tmp/p1.pdf",
                page_count=1,
            )
        )
        session.flush()
        session.add(ParseRun(id=parse_run_id, document_id=document_id, status="complete"))
        session.flush()
        session.add(
            Page(
                id=page_id,
                document_id=document_id,
                parse_run_id=parse_run_id,
                pdf_page_index=0,
                width=100.0,
                height=100.0,
                text=quote,
            )
        )
        session.flush()
        session.add(
            Block(
                id=block_id,
                document_id=document_id,
                page_id=page_id,
                page_index=0,
                block_no=1,
                reading_order=1,
                kind="text",
                text=quote,
                section="results",
                indexed=True,
            )
        )
        session.flush()
        session.add(
            Evidence(
                id=evidence_id,
                project_id=project_id,
                document_id=document_id,
                block_id=block_id,
                page_id=page_id,
                page_index=0,
                quote_raw=quote,
                quote_norm=quote.lower(),
                quote_hash=f"hash-{document_id}",
                bbox_json=[0.0, 0.0, 1.0, 1.0],
                char_start=0,
                char_end=len(quote),
                state="active",
            )
        )
    return project_id, document_id, evidence_id


class _SummaryGateway:
    """Returns deliberately chosen summary statements for one paper card."""

    def __init__(self, sentences: list[dict[str, Any]]) -> None:
        self.sentences = sentences

    async def complete_structured(self, contract, payload, **kwargs):
        assert contract.stage == "paper_card"
        aliases = [item["alias"] for item in payload.get("evidence", []) if item.get("alias")]
        raw = {
            "_meta": {
                "model_id": "review-fake",
                "prompt_hash": "review-hash",
                "provider_mode": "mock",
                "model_call_id": "mc-review",
            },
            "document_id": payload.get("document_id"),
            "summary_sentences": [dict(sentence) for sentence in self.sentences],
            "template_fields": [
                {
                    "key": entry["key"],
                    "text": f"{entry['key']} 的提取。",
                    "evidence_ids": aliases[:1],
                    "statement_type": "direct" if aliases else "not_reported",
                    "verification_note": "",
                }
                for entry in (payload.get("template") or {}).get("fields", [])
            ],
            **{
                field: []
                for field in (
                    "background_and_problem",
                    "core_contribution",
                    "theoretical_framework",
                    "methods",
                    "sample_and_data",
                    "main_results",
                    "conclusions",
                    "limitations",
                    "applicability",
                )
            },
        }
        return card_group_arguments(raw, payload["group"], payload)


# ---------------------------------------------------------------------------
# 1. explicit not_reported summaries: keywords_for(slot), one linked row each
# ---------------------------------------------------------------------------


async def test_not_reported_summary_slots_persist_one_claim_linked_check(runtime) -> None:
    project_id, document_id, _evidence_id = _seed_document(runtime)
    sentences = [
        {"slot": slot, "text": f"{slot} 维度未报告。", "evidence_ids": [], "statement_type": "not_reported"}
        for slot in SUMMARY_SLOTS
    ]
    result = await generate_paper_card(
        runtime,
        _SummaryGateway(sentences),
        project_id=project_id,
        document_id=document_id,
    )
    assert [sentence["statement_type"] for sentence in result["card"]["summary_sentences"]] == [
        "not_reported"
    ] * len(SUMMARY_SLOTS)

    with runtime.session() as session:
        rows = list(session.execute(select(NegativeCheck)).scalars())
        claims = {
            claim.id: claim for claim in session.execute(select(Claim).where(Claim.kind == "summary")).scalars()
        }
        assert len(rows) == len(SUMMARY_SLOTS)
        assert all(row.claim_id is not None for row in rows), "orphan negative check row"
        rows_by_slot: dict[str, list[NegativeCheck]] = {}
        for row in rows:
            claim = claims[row.claim_id]
            rows_by_slot.setdefault(claim.slot, []).append(row)
        assert set(rows_by_slot) == set(SUMMARY_SLOTS)
        for slot, slot_rows in rows_by_slot.items():
            assert len(slot_rows) == 1, f"{slot} has duplicate negative checks"
            assert slot_rows[0].query_json["keywords"] == keywords_for(slot)
            assert slot_rows[0].hit_count == 0
        trace_count = session.scalar(
            select(func.count())
            .select_from(RetrievalTrace)
            .where(RetrievalTrace.strategy != "document_candidates")
        )
        assert trace_count == sum(len(keywords_for(slot)) for slot in SUMMARY_SLOTS)


async def test_not_reported_conflict_slot_keeps_one_linked_check_with_keywords(runtime) -> None:
    project_id, document_id, _evidence_id = _seed_document(runtime, quote="本研究存在局限。")
    sentences = [
        {"slot": slot, "text": f"{slot} 维度未报告。", "evidence_ids": [], "statement_type": "not_reported"}
        for slot in SUMMARY_SLOTS
    ]
    result = await generate_paper_card(
        runtime,
        _SummaryGateway(sentences),
        project_id=project_id,
        document_id=document_id,
    )
    statements = {
        sentence["slot"]: sentence["statement_type"] for sentence in result["card"]["summary_sentences"]
    }
    assert statements["conclusion_limit"] == "not_reported_conflict"
    assert statements["problem"] == "not_reported"

    with runtime.session() as session:
        rows = list(session.execute(select(NegativeCheck)).scalars())
        claims = {
            claim.id: claim for claim in session.execute(select(Claim).where(Claim.kind == "summary")).scalars()
        }
        assert len(rows) == len(SUMMARY_SLOTS)
        assert all(row.claim_id is not None for row in rows)
        by_slot = {claims[row.claim_id].slot: row for row in rows}
        assert set(by_slot) == set(SUMMARY_SLOTS)
        assert by_slot["conclusion_limit"].hit_count > 0
        assert by_slot["conclusion_limit"].query_json["keywords"] == keywords_for("conclusion_limit")
        assert by_slot["problem"].hit_count == 0
        trace_count = session.scalar(
            select(func.count())
            .select_from(RetrievalTrace)
            .where(RetrievalTrace.strategy != "document_candidates")
        )
        assert trace_count == sum(len(keywords_for(slot)) for slot in SUMMARY_SLOTS)


# ---------------------------------------------------------------------------
# 2. direct with text but no evidence: unverified, never a fake not_reported
# ---------------------------------------------------------------------------


async def test_generate_card_accepts_direct_without_evidence_as_unverified(runtime) -> None:
    project_id, document_id, _evidence_id = _seed_document(runtime)
    sentences = [
        {"slot": slot, "text": f"{slot} 的陈述。", "evidence_ids": [], "statement_type": "direct"}
        for slot in SUMMARY_SLOTS
    ]
    result = await generate_paper_card(
        runtime,
        _SummaryGateway(sentences),
        project_id=project_id,
        document_id=document_id,
    )
    stored = result["card"]["summary_sentences"]
    assert [sentence["statement_type"] for sentence in stored] == ["unverified"] * len(SUMMARY_SLOTS)
    assert all(sentence.get("verification_note") for sentence in stored)
    with runtime.session() as session:
        claims = list(session.execute(select(Claim).where(Claim.kind == "summary")).scalars())
        assert len(claims) == len(SUMMARY_SLOTS)
        assert all(claim.statement_type == "unverified" for claim in claims)
        assert all(claim.status == "needs_review" for claim in claims)
        assert session.scalar(select(func.count()).select_from(NegativeCheck)) == 0


def test_summary_direct_without_evidence_is_unverified_needs_review(runtime) -> None:
    from app.services.paper_cards import _store_summary_claims

    project_id, document_id, _evidence_id = _seed_document(runtime)
    card = {
        "summary_sentences": [
            {
                "slot": "conclusion_limit",
                "text": "本研究样本有限，结论外推需谨慎。",
                "evidence_ids": [],
                "statement_type": "direct",
            }
        ]
    }
    with runtime.session() as session:
        _store_summary_claims(
            session,
            project_id,
            document_id,
            card,
            "art-review",
            None,
            None,
        )
        claim = session.execute(select(Claim).where(Claim.kind == "summary")).scalar_one()
        assert claim.statement_type == "unverified"
        assert claim.status == "needs_review"
        assert session.scalar(select(func.count()).select_from(NegativeCheck)) == 0


def test_summary_direct_without_evidence_gains_a_verification_note() -> None:
    from app.services.paper_cards import _normalize_summary_sentence

    sentence = _normalize_summary_sentence(
        {
            "slot": "conclusion_limit",
            "text": "本研究样本有限，结论外推需谨慎。",
            "evidence_ids": [],
            "statement_type": "direct",
        }
    )
    assert sentence["statement_type"] == "unverified"
    assert sentence["verification_note"]


def test_summary_direct_with_evidence_stays_direct(runtime) -> None:
    from app.services.paper_cards import _store_summary_claims

    project_id, document_id, evidence_id = _seed_document(runtime)
    card = {
        "summary_sentences": [
            {
                "slot": "result",
                "text": "结果由证据支持。",
                "evidence_ids": [evidence_id],
                "statement_type": "direct",
            }
        ]
    }
    with runtime.session() as session:
        _store_summary_claims(
            session,
            project_id,
            document_id,
            card,
            "art-review",
            None,
            None,
        )
        claim = session.execute(select(Claim).where(Claim.kind == "summary")).scalar_one()
        assert claim.statement_type == "direct"
        assert claim.status == "ok"
        assert session.scalar(select(func.count()).select_from(NegativeCheck)) == 0


# ---------------------------------------------------------------------------
# 3. one default-template builder, identical content, independent rows
# ---------------------------------------------------------------------------


def test_project_default_template_and_legacy_fallback_share_content(runtime) -> None:
    with runtime.session() as session:
        project = projects_service.create_project(session, name="默认模板项目")
        session.flush()
        created = session.execute(select(Template).where(Template.project_id == project.id)).scalars().one()
        legacy = Project(id=new_id("prj"), name="旧项目")
        session.add(legacy)
        session.flush()
        fallback = resolve_template(session, legacy.id)

        assert created.id != fallback.id
        assert created.fields_json == fallback.fields_json == templates_service.DEFAULT_TEMPLATE_FIELDS
        assert created.fields_json is not templates_service.DEFAULT_TEMPLATE_FIELDS
        assert fallback.fields_json is not templates_service.DEFAULT_TEMPLATE_FIELDS
        assert content_hash(template_fields(created)) == content_hash(template_fields(fallback))
        assert content_hash(template_fields(created)) == content_hash(templates_service.DEFAULT_TEMPLATE_FIELDS)
        assert created.name == fallback.name == "默认精读模板"
        assert created.version == fallback.version == 1
        assert created.is_active is True and fallback.is_active is True
        assert created.depends_on_json == fallback.depends_on_json


def test_projects_and_templates_share_one_default_template_builder() -> None:
    assert projects_service.build_default_template is templates_service.build_default_template


def test_project_default_template_keeps_its_own_version_chain(runtime) -> None:
    with runtime.session() as session:
        project = projects_service.create_project(session, name="模板链项目")
        session.flush()
        default = session.execute(select(Template).where(Template.project_id == project.id)).scalars().one()
        custom = create_template(
            session,
            project.id,
            name="独立模板",
            fields=[{"key": "core_claim", "label": "核心论点", "source": "body", "depends_on": []}],
        )
        patched = patch_template(
            session,
            custom.id,
            fields=[{"key": "core_claim", "label": "核心论点（二版）", "source": "body", "depends_on": []}],
        )
        session.flush()
        assert patched["version"] == 2
        session.refresh(default)
        assert default.version == 1
        rows = list(
            session.execute(select(Template).where(Template.project_id == project.id)).scalars()
        )
        assert sorted(row.version for row in rows) == [1, 1, 2]
        assert {row.id for row in rows if row.is_active} == {default.id, patched["id"]}
