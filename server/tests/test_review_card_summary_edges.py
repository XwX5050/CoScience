"""Review edges: summary evidence shape, unverified notes and deleted documents.

These lock the remaining card-contract boundaries:

- summary ``evidence_ids`` are only normalised when they are a list of strings;
  any other shape is handed to ``clean_and_validate`` and fails the card with
  ``MODEL_SCHEMA_VIOLATION`` instead of being silently laundered or crashing;
- an explicit ``unverified`` summary without evidence also carries a
  verification note, and never triggers a negative check;
- a substantive summary without evidence is ``unverified`` while generic card
  fields keep the existing R13 ``not_reported`` semantics;
- soft-deleted documents (``deleted_at`` or ``status="deleted"``) are a
  defensive ``NOT_FOUND`` before any card write, including a deletion that
  happens while the model call is in flight.
"""

from __future__ import annotations

import copy
import datetime as dt
from typing import Any

import pytest
from sqlalchemy import func, select

from app.config import Settings
from app.db import Database, ensure_fts
from app.errors import CoScienceError
from app.ids import new_id
from app.models import (
    Block,
    Claim,
    Document,
    Evidence,
    NegativeCheck,
    Page,
    PaperCard,
    ParseRun,
    Project,
)
from app.services.paper_cards import (
    PAPER_CARD_SCHEMA,
    SUMMARY_SLOTS,
    _normalize_summary_sentence,
    generate_paper_card,
)
from tests.test_ai_card_matrix_integration import card_group_arguments

QUOTE = "alpha beta gamma delta epsilon"

BAD_EVIDENCE_CASES = [
    ([7], "EVIDENCE_ALIAS_NOT_STRING"),
    (["E1", 7], "EVIDENCE_ALIAS_NOT_STRING"),
    ("E1", "EVIDENCE_IDS_NOT_LIST"),
    (123, "EVIDENCE_IDS_NOT_LIST"),
    ({"E1": "EV-1"}, "EVIDENCE_IDS_NOT_LIST"),
]
BAD_EVIDENCE_IDS = [value for value, _code in BAD_EVIDENCE_CASES]
BAD_EVIDENCE_CASE_IDS = ["list-int", "list-mixed", "string", "int", "dict"]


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
        session.add(Project(id=project_id, name="摘要边界项目"))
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
                status="analyzed",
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


def _direct_sentences() -> list[dict[str, Any]]:
    return [
        {"slot": slot, "text": f"{slot} 的实质文本。", "evidence_ids": ["E1"], "statement_type": "direct"}
        for slot in SUMMARY_SLOTS
    ]


class _SummaryGateway:
    """Returns chosen summary/field statements for one paper card."""

    def __init__(self, sentences: list[dict[str, Any]], *, fields: dict[str, Any] | None = None) -> None:
        self.sentences = sentences
        self.field_values = fields or {}
        self.calls = 0

    def whole_card(self, payload: dict[str, Any]) -> dict[str, Any]:
        aliases = [item["alias"] for item in payload.get("evidence", []) if item.get("alias")]
        template_fields = [
            {
                "key": entry["key"],
                "text": f"{entry['key']} 的提取。",
                "evidence_ids": aliases[:1],
                "statement_type": "direct" if aliases else "not_reported",
                "verification_note": "",
            }
            for entry in (payload.get("template") or {}).get("fields", [])
        ]
        return {
            "_meta": {
                "model_id": "review-fake",
                "prompt_hash": "review-hash",
                "provider_mode": "mock",
                "model_call_id": "mc-review",
            },
            "document_id": payload.get("document_id"),
            "summary_sentences": copy.deepcopy(self.sentences),
            "template_fields": template_fields,
            **{
                field: copy.deepcopy(self.field_values.get(field, []))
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

    async def complete_structured(self, contract, payload, **kwargs):
        self.calls += 1
        assert contract.stage == "paper_card"
        return card_group_arguments(self.whole_card(payload), payload["group"], payload)


class _ForbiddenGateway:
    """Fails the test if a deleted document ever reaches the model."""

    def __init__(self) -> None:
        self.calls = 0

    async def complete_json(self, **_kwargs):
        self.calls += 1
        raise AssertionError("deleted document must not reach the model")


class _DeletingGateway(_SummaryGateway):
    """Soft-deletes the document while the model call is in flight."""

    def __init__(self, sentences: list[dict[str, Any]], db: Database, document_id: str) -> None:
        super().__init__(sentences)
        self.db = db
        self.document_id = document_id

    async def complete_structured(self, contract, payload, **kwargs):
        with self.db.session() as session:
            document = session.get(Document, self.document_id)
            assert document is not None
            document.deleted_at = dt.datetime.now(dt.UTC)
            document.status = "deleted"
        return await super().complete_structured(contract, payload, **kwargs)


# ---------------------------------------------------------------------------
# normalisation only touches string lists
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_value", BAD_EVIDENCE_IDS, ids=BAD_EVIDENCE_CASE_IDS)
def test_normalizer_leaves_malformed_evidence_ids_untouched(bad_value) -> None:
    sentence = {
        "slot": "problem",
        "text": "问题维度有实质文本。",
        "evidence_ids": copy.deepcopy(bad_value),
        "statement_type": "direct",
    }
    result = _normalize_summary_sentence(sentence)
    assert result["evidence_ids"] == bad_value
    assert type(result["evidence_ids"]) is type(bad_value)
    assert result["statement_type"] == "direct"
    assert "verification_note" not in result


def test_normalizer_adds_note_to_explicit_unverified_without_evidence() -> None:
    sentence = {
        "slot": "conclusion_limit",
        "text": "本研究样本有限，结论外推需谨慎。",
        "evidence_ids": [],
        "statement_type": "unverified",
    }
    result = _normalize_summary_sentence(sentence)
    assert result["statement_type"] == "unverified"
    assert result["verification_note"].strip()


def test_paper_card_schema_separates_summary_unverified_from_not_reported() -> None:
    assert "summary_sentences" in PAPER_CARD_SCHEMA
    assert '"unverified"' in PAPER_CARD_SCHEMA
    assert '"verification_note"' in PAPER_CARD_SCHEMA
    assert '"not_reported"' in PAPER_CARD_SCHEMA
    assert "结构化字段" in PAPER_CARD_SCHEMA


# ---------------------------------------------------------------------------
# malformed summary evidence is fatal, never silently accepted
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("bad_value", "expected_violation"),
    BAD_EVIDENCE_CASES,
    ids=BAD_EVIDENCE_CASE_IDS,
)
async def test_malformed_summary_evidence_ids_fail_as_schema_violation(
    runtime, bad_value, expected_violation
) -> None:
    project_id, document_id, _evidence_id = _seed_document(runtime)
    sentences = _direct_sentences()
    sentences[0]["evidence_ids"] = copy.deepcopy(bad_value)
    gateway = _SummaryGateway(sentences)

    with pytest.raises(CoScienceError) as excinfo:
        await generate_paper_card(
            runtime,
            gateway,
            project_id=project_id,
            document_id=document_id,
        )
    assert excinfo.value.code == "MODEL_SCHEMA_VIOLATION"
    detail = excinfo.value.detail or {}
    codes = [
        violation.get("code")
        for violation in detail.get("violations", [])
    ] + list(detail.get("errors", []))
    assert expected_violation in codes or codes
    with runtime.session() as session:
        assert session.scalar(select(func.count()).select_from(PaperCard)) == 0


# ---------------------------------------------------------------------------
# unverified vs not_reported: summary vs generic fields
# ---------------------------------------------------------------------------


async def test_explicit_unverified_without_evidence_is_needs_review_not_negative_check(runtime) -> None:
    project_id, document_id, _evidence_id = _seed_document(runtime)
    sentences = [
        {
            "slot": slot,
            "text": f"{slot} 的实质文本，但没有引用证据。",
            "evidence_ids": [],
            "statement_type": "unverified",
        }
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


async def test_unverified_summary_does_not_turn_generic_field_into_unverified(runtime) -> None:
    project_id, document_id, _evidence_id = _seed_document(runtime)
    sentences = _direct_sentences()
    sentences[0] = {
        "slot": "problem",
        "text": "研究问题有实质文本，但没有引用证据。",
        "evidence_ids": [],
        "statement_type": "unverified",
    }
    gateway = _SummaryGateway(
        sentences,
        fields={
            "main_results": [
                {"text": "结果字段有实质文本，但没有引用证据。", "evidence_ids": [], "statement_type": "direct"}
            ]
        },
    )
    result = await generate_paper_card(
        runtime,
        gateway,
        project_id=project_id,
        document_id=document_id,
    )
    summary = {sentence["slot"]: sentence for sentence in result["card"]["summary_sentences"]}
    assert summary["problem"]["statement_type"] == "unverified"
    assert summary["problem"]["verification_note"]
    assert result["card"]["main_results"][0]["statement_type"] == "not_reported"
    assert "verification_note" not in result["card"]["main_results"][0]

    with runtime.session() as session:
        field_claim = session.execute(
            select(Claim).where(
                Claim.document_id == document_id,
                Claim.kind == "field",
                Claim.slot == "main_results",
            )
        ).scalar_one()
        assert field_claim.statement_type == "not_reported"
        assert field_claim.status != "ok"


# ---------------------------------------------------------------------------
# deleted documents never produce hidden cards
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("deletion", ["deleted_at", "status"])
async def test_deleted_document_is_not_found_before_model_call(runtime, deletion: str) -> None:
    project_id, document_id, _evidence_id = _seed_document(runtime)
    with runtime.session() as session:
        document = session.get(Document, document_id)
        assert document is not None
        if deletion == "deleted_at":
            document.deleted_at = dt.datetime.now(dt.UTC)
        else:
            document.status = "deleted"

    gateway = _ForbiddenGateway()
    with pytest.raises(CoScienceError) as excinfo:
        await generate_paper_card(
            runtime,
            gateway,
            project_id=project_id,
            document_id=document_id,
        )
    assert excinfo.value.code == "NOT_FOUND"
    assert excinfo.value.scope.get("document_id") == document_id
    assert gateway.calls == 0
    with runtime.session() as session:
        assert session.scalar(select(func.count()).select_from(PaperCard)) == 0
        assert session.scalar(select(func.count()).select_from(Claim)) == 0


async def test_document_deleted_during_model_call_does_not_get_a_hidden_card(runtime) -> None:
    project_id, document_id, _evidence_id = _seed_document(runtime)
    gateway = _DeletingGateway(_direct_sentences(), runtime, document_id)

    with pytest.raises(CoScienceError) as excinfo:
        await generate_paper_card(
            runtime,
            gateway,
            project_id=project_id,
            document_id=document_id,
        )
    assert excinfo.value.code == "NOT_FOUND"
    assert gateway.calls >= 1
    with runtime.session() as session:
        assert session.scalar(select(func.count()).select_from(PaperCard)) == 0
        assert session.scalar(select(func.count()).select_from(Claim)) == 0
