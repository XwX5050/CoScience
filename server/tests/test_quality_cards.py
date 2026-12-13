"""Correctness probes for paper-card summary, evidence and template reuse.

These tests pin six audited failures:

- a summary ``text``/``statement_type`` with the wrong type must be a
  ``MODEL_SCHEMA_VIOLATION`` before any Claim row is written, never a
  ``ProgrammingError`` from SQLite;
- the post-model session resolves evidence against ACTIVE rows only, so a row
  superseded while the model call was in flight is rejected with no card;
- a previous template value is reused only when every cited Evidence ID is
  still active and inside the field's source whitelist;
- unchanged template fields are carried before the payload is built: they are
  not sent to the model, cannot be overwritten, do not enter ``used_evidence``
  and their wrong aliases cannot fail the whole card;
- a ``direct`` field with valid evidence but blank text is never stored as an
  ``ok`` claim;
- the same reuse predicate drives the carried value and its reused Claim.
"""

from __future__ import annotations

import copy
import json
import pathlib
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
    Page,
    PaperCard,
    ParseRun,
    Project,
)
from app.services.documents_query import document_detail
from app.services.exports import create_export
from app.services.paper_cards import (
    CARD_FIELDS,
    SUMMARY_MISSING_EVIDENCE_NOTE,
    SUMMARY_SLOTS,
    generate_paper_card,
)
from app.services.templates import create_template, patch_template
from tests.test_ai_card_matrix_integration import card_group_arguments

META = {
    "model_id": "quality-fake",
    "prompt_hash": "quality-hash",
    "provider_mode": "mock",
    "model_call_id": "mc-quality",
}


@pytest.fixture()
def runtime(tmp_path):
    settings = Settings(mode="mock", data_dir=tmp_path, log_dir=tmp_path / "logs")
    db = Database(settings)
    db.migrate()
    ensure_fts(db.engine)
    yield db
    db.dispose()


def _seed(
    db: Database,
    *,
    body_quotes: tuple[str, ...] = ("alpha beta gamma delta", "epsilon zeta eta theta"),
    table_quotes: tuple[str, ...] = (),
) -> dict[str, Any]:
    project_id = new_id("prj")
    document_id = new_id("doc")
    parse_run_id = new_id("run")
    page_id = new_id("pg")
    quote_rows = [*((quote, "text") for quote in body_quotes), *((quote, "table") for quote in table_quotes)]
    evidence_by_kind: dict[str, list[str]] = {"text": [], "table": []}
    with db.session() as session:
        session.add(Project(id=project_id, name="卡片质量项目"))
        session.flush()
        session.add(
            Document(
                id=document_id,
                project_id=project_id,
                paper_no="P1",
                title="Quality paper",
                file_sha256="f" * 64,
                stored_path="/tmp/quality.pdf",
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
                text="\n".join(quote for quote, _kind in quote_rows),
            )
        )
        session.flush()
        for index, (quote, kind) in enumerate(quote_rows, start=1):
            block_id = new_id("blk")
            evidence_id = f"EV-{new_id('ev')}"
            session.add(
                Block(
                    id=block_id,
                    document_id=document_id,
                    page_id=page_id,
                    page_index=0,
                    block_no=index,
                    reading_order=index,
                    kind=kind,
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
                    quote_hash=f"hash-{index}-{document_id}",
                    bbox_json=[0.0, 0.0, 1.0, 1.0],
                    char_start=0,
                    char_end=len(quote),
                    state="active",
                )
            )
            evidence_by_kind[kind].append(evidence_id)
    return {
        "project_id": project_id,
        "document_id": document_id,
        "body_evidence_ids": evidence_by_kind["text"],
        "table_evidence_ids": evidence_by_kind["table"],
    }


_UNSET = object()


def _summary(*, alias: str | None = None, bad_text: Any = _UNSET, bad_type: Any = _UNSET) -> list[dict[str, Any]]:
    sentences = []
    for index, slot in enumerate(SUMMARY_SLOTS):
        sentence: dict[str, Any] = {
            "slot": slot,
            "text": f"{slot} 的摘要文本。",
            "evidence_ids": [alias] if alias else [],
            "statement_type": "direct" if alias else "unverified",
        }
        if not alias:
            sentence["verification_note"] = "本次探针未引用证据。"
        if index == 0 and bad_text is not _UNSET:
            sentence["text"] = copy.deepcopy(bad_text)
        if index == 0 and bad_type is not _UNSET:
            sentence["statement_type"] = copy.deepcopy(bad_type)
        sentences.append(sentence)
    return sentences


def _card_raw(
    payload: dict[str, Any],
    *,
    summary: list[dict[str, Any]] | None = None,
    field_items: dict[str, Any] | None = None,
    template_entries: list[Any] | None = None,
) -> dict[str, Any]:
    if template_entries is None:
        aliases = _aliases(payload)
        template_entries = [
            {
                "key": entry["key"],
                "text": f"{entry['key']} 的提取。",
                "evidence_ids": aliases[:1],
                "statement_type": "direct" if aliases else "not_reported",
            }
            for entry in (payload.get("template") or {}).get("fields", [])
        ]
    return {
        "_meta": dict(META),
        "document_id": payload.get("document_id"),
        "summary_sentences": copy.deepcopy(summary if summary is not None else _summary()),
        **{field: copy.deepcopy((field_items or {}).get(field, [])) for field in CARD_FIELDS},
        "template_fields": copy.deepcopy(template_entries),
    }


def _aliases(payload: dict[str, Any]) -> list[str]:
    return [item["alias"] for item in payload.get("evidence", []) if item.get("alias")]


def _template_group(payload: dict[str, Any]) -> bool:
    return (payload.get("group") or {}).get("kind") in ("template", "deps")


class _Gateway:
    def __init__(self, respond) -> None:
        self.respond = respond
        self.calls: list[dict[str, Any]] = []

    async def complete_structured(self, contract, payload, **kwargs):
        alias_map = dict(kwargs.get("alias_map") or {})
        self.calls.append(
            {
                "group": copy.deepcopy(payload.get("group") or {}),
                "payload": copy.deepcopy(payload),
                "alias_map": alias_map,
            }
        )
        raw = self.respond(len(self.calls) - 1, payload, alias_map)
        return card_group_arguments(raw, payload["group"], payload)


def _current_card(db: Database, document_id: str) -> PaperCard:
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
        return card


def _count(db: Database, model: Any) -> int:
    with db.session() as session:
        return int(session.scalar(select(func.count()).select_from(model)) or 0)


def _template(db: Database, project_id: str, fields: list[dict[str, Any]]) -> str:
    with db.session() as session:
        return create_template(session, project_id, name="质量模板", fields=fields).id


# ---------------------------------------------------------------------------
# summary text / statement_type contract
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_text",
    [None, 123, ["not", "a", "string"], {"text": "dict"}],
    ids=["none", "int", "list", "dict"],
)
async def test_summary_non_string_text_is_a_schema_violation(runtime, bad_text) -> None:
    seeded = _seed(runtime)
    gateway = _Gateway(
        lambda _index, payload, _alias_map: _card_raw(
            payload, summary=_summary(alias=_aliases(payload)[0], bad_text=bad_text)
        )
    )
    with pytest.raises(CoScienceError) as excinfo:
        await generate_paper_card(
            runtime,
            gateway,
            project_id=seeded["project_id"],
            document_id=seeded["document_id"],
        )
    assert excinfo.value.code == "MODEL_SCHEMA_VIOLATION"
    assert _count(runtime, PaperCard) == 0
    assert _count(runtime, Claim) == 0


@pytest.mark.parametrize(
    "bad_type",
    [None, 123, ["direct"], {"kind": "direct"}, "made_up_type", ""],
    ids=["none", "int", "list", "dict", "unknown", "empty"],
)
async def test_summary_invalid_statement_type_is_a_schema_violation(runtime, bad_type) -> None:
    seeded = _seed(runtime)
    gateway = _Gateway(
        lambda _index, payload, _alias_map: _card_raw(
            payload, summary=_summary(alias=_aliases(payload)[0], bad_type=bad_type)
        )
    )
    with pytest.raises(CoScienceError) as excinfo:
        await generate_paper_card(
            runtime,
            gateway,
            project_id=seeded["project_id"],
            document_id=seeded["document_id"],
        )
    assert excinfo.value.code == "MODEL_SCHEMA_VIOLATION"
    assert _count(runtime, PaperCard) == 0
    assert _count(runtime, Claim) == 0


# ---------------------------------------------------------------------------
# evidence active at write time
# ---------------------------------------------------------------------------


async def test_evidence_superseded_during_model_call_rejects_without_card(runtime) -> None:
    seeded = _seed(runtime, body_quotes=("alpha beta gamma",))

    def respond(_index: int, payload: dict[str, Any], alias_map: dict[str, str]) -> dict[str, Any]:
        cited_alias = _aliases(payload)[0]
        with runtime.session() as session:
            evidence = session.get(Evidence, alias_map[cited_alias])
            assert evidence is not None
            evidence.state = "superseded"
        return _card_raw(
            payload,
            field_items={
                "main_results": [
                    {"text": "结果引用了证据。", "evidence_ids": [cited_alias], "statement_type": "direct"}
                ]
            },
        )

    with pytest.raises(CoScienceError) as excinfo:
        await generate_paper_card(
            runtime,
            _Gateway(respond),
            project_id=seeded["project_id"],
            document_id=seeded["document_id"],
        )
    assert excinfo.value.code == "MODEL_SCHEMA_VIOLATION"
    codes = [item.get("code") for item in excinfo.value.detail.get("violations", [])]
    assert "EVIDENCE_STALE" in codes
    assert _count(runtime, PaperCard) == 0
    assert _count(runtime, Claim) == 0


# ---------------------------------------------------------------------------
# template carry-over requires active + source-valid evidence
# ---------------------------------------------------------------------------


async def test_unchanged_template_value_with_superseded_evidence_is_re_extracted(runtime) -> None:
    seeded = _seed(runtime, body_quotes=("first body quote", "second body quote"))
    template_id = _template(
        runtime,
        seeded["project_id"],
        [{"key": "core_claim", "label": "核心论点", "source": "body", "depends_on": []}],
    )

    def first_respond(_index: int, payload: dict[str, Any], _alias_map: dict[str, str]) -> dict[str, Any]:
        if not _template_group(payload):
            return _card_raw(payload)
        field = next(entry for entry in payload["template"]["fields"] if entry["key"] == "core_claim")
        allowed = field["allowed_evidence_aliases"]
        return _card_raw(
            payload,
            template_entries=[
                {"key": "core_claim", "text": "旧的核心论点。", "evidence_ids": allowed[:1], "statement_type": "direct"}
            ],
        )

    first = await generate_paper_card(
        runtime,
        _Gateway(first_respond),
        project_id=seeded["project_id"],
        document_id=seeded["document_id"],
        template_id=template_id,
    )
    first_item = first["card"]["template_fields"]["core_claim"][0]
    first_claim_id = first["card"]["template"]["reused_claim_ids"]["core_claim"]
    old_evidence_id = first_item["evidence_ids"][0]
    assert old_evidence_id in seeded["body_evidence_ids"]
    with runtime.session() as session:
        evidence = session.get(Evidence, old_evidence_id)
        assert evidence is not None
        evidence.state = "superseded"

    def second_respond(_index: int, payload: dict[str, Any], _alias_map: dict[str, str]) -> dict[str, Any]:
        if not _template_group(payload):
            return _card_raw(payload)
        field = next(entry for entry in payload["template"]["fields"] if entry["key"] == "core_claim")
        allowed = field["allowed_evidence_aliases"]
        assert allowed, "the other body evidence must remain available"
        return _card_raw(
            payload,
            template_entries=[
                {
                    "key": "core_claim",
                    "text": "重新抽取的核心论点。",
                    "evidence_ids": allowed[:1],
                    "statement_type": "direct",
                }
            ],
        )

    second = await generate_paper_card(
        runtime,
        _Gateway(second_respond),
        project_id=seeded["project_id"],
        document_id=seeded["document_id"],
        template_id=template_id,
    )
    second_item = second["card"]["template_fields"]["core_claim"][0]
    assert second_item["text"] == "重新抽取的核心论点。"
    assert old_evidence_id not in second_item["evidence_ids"]
    assert set(second_item["evidence_ids"]) <= set(seeded["body_evidence_ids"])
    assert second["card"]["template"]["reused_claim_ids"]["core_claim"] != first_claim_id


async def test_unchanged_template_value_with_wrong_source_evidence_is_re_extracted(runtime) -> None:
    seeded = _seed(runtime, body_quotes=("body quote",), table_quotes=("table quote",))
    assert seeded["table_evidence_ids"] and seeded["body_evidence_ids"]
    template_id = _template(
        runtime,
        seeded["project_id"],
        [{"key": "sample_table", "label": "样本表格", "source": "table", "depends_on": []}],
    )

    def first_respond(_index: int, payload: dict[str, Any], _alias_map: dict[str, str]) -> dict[str, Any]:
        if not _template_group(payload):
            return _card_raw(payload)
        field = next(entry for entry in payload["template"]["fields"] if entry["key"] == "sample_table")
        allowed = field["allowed_evidence_aliases"]
        assert set(allowed)
        return _card_raw(
            payload,
            template_entries=[
                {"key": "sample_table", "text": "旧的表格值。", "evidence_ids": allowed[:1], "statement_type": "direct"}
            ],
        )

    first = await generate_paper_card(
        runtime,
        _Gateway(first_respond),
        project_id=seeded["project_id"],
        document_id=seeded["document_id"],
        template_id=template_id,
    )
    first_item = first["card"]["template_fields"]["sample_table"][0]
    first_claim_id = first["card"]["template"]["reused_claim_ids"]["sample_table"]
    assert set(first_item["evidence_ids"]) <= set(seeded["table_evidence_ids"])

    # Simulate a stored value that cites active evidence from the wrong source.
    with runtime.session() as session:
        card = session.execute(
            select(PaperCard).where(PaperCard.document_id == seeded["document_id"], PaperCard.is_current.is_(True))
        ).scalar_one()
        fields_json = copy.deepcopy(card.fields_json)
        fields_json["template_fields"]["sample_table"][0]["evidence_ids"] = list(seeded["body_evidence_ids"])
        card.fields_json = fields_json

    def second_respond(_index: int, payload: dict[str, Any], _alias_map: dict[str, str]) -> dict[str, Any]:
        if not _template_group(payload):
            return _card_raw(payload)
        field = next(entry for entry in payload["template"]["fields"] if entry["key"] == "sample_table")
        allowed = field["allowed_evidence_aliases"]
        assert allowed
        return _card_raw(
            payload,
            template_entries=[
                {
                    "key": "sample_table",
                    "text": "重新抽取的表格值。",
                    "evidence_ids": allowed[:1],
                    "statement_type": "direct",
                }
            ],
        )

    second = await generate_paper_card(
        runtime,
        _Gateway(second_respond),
        project_id=seeded["project_id"],
        document_id=seeded["document_id"],
        template_id=template_id,
    )
    second_item = second["card"]["template_fields"]["sample_table"][0]
    assert second_item["text"] == "重新抽取的表格值。"
    assert set(second_item["evidence_ids"]) <= set(seeded["table_evidence_ids"])
    assert second["card"]["template"]["reused_claim_ids"]["sample_table"] != first_claim_id


# ---------------------------------------------------------------------------
# unchanged fields: not sent, not overwritten, not "used"
# ---------------------------------------------------------------------------


def _two_field_template(db: Database, project_id: str) -> str:
    return _template(
        db,
        project_id,
        [
            {"key": "alpha", "label": "阿尔法", "source": "body", "depends_on": []},
            {"key": "beta", "label": "贝塔", "source": "body", "depends_on": []},
        ],
    )


def _all_fields_responder(text_suffix: str):
    def respond(_index: int, payload: dict[str, Any], _alias_map: dict[str, str]) -> dict[str, Any]:
        if not _template_group(payload):
            return _card_raw(payload)
        entries = []
        for field in payload["template"]["fields"]:
            allowed = field.get("allowed_evidence_aliases") or []
            entries.append(
                {
                    "key": field["key"],
                    "text": f"{field['key']} {text_suffix}",
                    "evidence_ids": allowed[:1],
                    "statement_type": "direct" if allowed else "not_reported",
                }
            )
        return _card_raw(payload, template_entries=entries)

    return respond


async def test_unchanged_template_fields_are_not_sent_or_counted_as_used(runtime) -> None:
    seeded = _seed(runtime, body_quotes=("first body quote", "second body quote"))
    template_id = _two_field_template(runtime, seeded["project_id"])
    first = await generate_paper_card(
        runtime,
        _Gateway(_all_fields_responder("v1")),
        project_id=seeded["project_id"],
        document_id=seeded["document_id"],
        template_id=template_id,
    )
    first_values = copy.deepcopy(first["card"]["template_fields"])
    assert first_values["alpha"][0]["text"] == "alpha v1"
    assert first_values["beta"][0]["text"] == "beta v1"

    def second_respond(_index: int, payload: dict[str, Any], _alias_map: dict[str, str]) -> dict[str, Any]:
        if not _template_group(payload):
            return _card_raw(payload)
        return _card_raw(
            payload,
            template_entries=[
                {
                    "key": "alpha",
                    "text": "模型试图覆盖旧值。",
                    "evidence_ids": _aliases(payload)[:1],
                    "statement_type": "direct",
                }
            ],
        )

    gateway = _Gateway(second_respond)
    second = await generate_paper_card(
        runtime,
        gateway,
        project_id=seeded["project_id"],
        document_id=seeded["document_id"],
        template_id=template_id,
    )
    assert not [call for call in gateway.calls if call["group"]["kind"] in ("template", "deps")]
    assert second["card"]["template_fields"] == first_values
    assert second["used_evidence"] == []


async def test_unchanged_template_field_wrong_alias_cannot_fail_the_card(runtime) -> None:
    seeded = _seed(runtime, body_quotes=("first body quote", "second body quote"))
    template_id = _two_field_template(runtime, seeded["project_id"])
    first = await generate_paper_card(
        runtime,
        _Gateway(_all_fields_responder("v1")),
        project_id=seeded["project_id"],
        document_id=seeded["document_id"],
        template_id=template_id,
    )
    first_values = copy.deepcopy(first["card"]["template_fields"])

    def second_respond(_index: int, payload: dict[str, Any], _alias_map: dict[str, str]) -> dict[str, Any]:
        if not _template_group(payload):
            return _card_raw(payload)
        return _card_raw(
            payload,
            template_entries=[
                {"key": "alpha", "text": "错误别名。", "evidence_ids": ["E999"], "statement_type": "direct"}
            ],
        )

    second = await generate_paper_card(
        runtime,
        _Gateway(second_respond),
        project_id=seeded["project_id"],
        document_id=seeded["document_id"],
        template_id=template_id,
    )
    assert second["card"]["template_fields"] == first_values


# ---------------------------------------------------------------------------
# dependency context uses the final carried value
# ---------------------------------------------------------------------------


async def test_dependency_context_uses_carried_value_not_model_override(runtime) -> None:
    seeded = _seed(runtime, body_quotes=("first body quote", "second body quote"))
    base_fields = [
        {"key": "alpha", "label": "阿尔法", "source": "body", "depends_on": []},
        {"key": "beta", "label": "贝塔", "source": "body", "depends_on": ["alpha"]},
        {"key": "gamma", "label": "伽马", "source": "body", "depends_on": ["alpha", "beta"]},
    ]
    template_id = _template(runtime, seeded["project_id"], base_fields)
    first = await generate_paper_card(
        runtime,
        _Gateway(_all_fields_responder("v1")),
        project_id=seeded["project_id"],
        document_id=seeded["document_id"],
        template_id=template_id,
    )
    assert first["card"]["template_fields"]["alpha"][0]["text"] == "alpha v1"

    with runtime.session() as session:
        patched = patch_template(
            session,
            template_id,
            fields=[
                {"key": "alpha", "label": "阿尔法", "source": "body", "depends_on": []},
                {"key": "beta", "label": "贝塔第二版", "source": "body", "depends_on": ["alpha"]},
                {"key": "gamma", "label": "伽马第二版", "source": "body", "depends_on": ["alpha", "beta"]},
            ],
        )

    def second_respond(_index: int, payload: dict[str, Any], _alias_map: dict[str, str]) -> dict[str, Any]:
        if not _template_group(payload):
            return _card_raw(payload)
        entries = []
        for field in payload["template"]["fields"]:
            allowed = field.get("allowed_evidence_aliases") or []
            if field["key"] == "alpha":
                entries.append(
                    {
                        "key": "alpha",
                        "text": "模型覆盖的旧值。",
                        "evidence_ids": allowed[:1],
                        "statement_type": "direct",
                    }
                )
                continue
            entries.append(
                {
                    "key": field["key"],
                    "text": f"{field['key']} v2",
                    "evidence_ids": allowed[:1],
                    "statement_type": "direct",
                }
            )
        return _card_raw(payload, template_entries=entries)

    gateway = _Gateway(second_respond)
    second = await generate_paper_card(
        runtime,
        gateway,
        project_id=seeded["project_id"],
        document_id=seeded["document_id"],
        template_id=patched["id"],
    )
    deps_calls = [call for call in gateway.calls if call["group"]["kind"] == "deps"]
    assert [call["group"]["keys"] for call in deps_calls] == [["beta"], ["gamma"]]
    beta_field = next(entry for entry in deps_calls[0]["payload"]["template"]["fields"] if entry["key"] == "beta")
    assert beta_field["depends_on_values"]["alpha"][0]["text"] == "alpha v1"
    gamma_field = next(entry for entry in deps_calls[1]["payload"]["template"]["fields"] if entry["key"] == "gamma")
    context = gamma_field["depends_on_values"]["alpha"][0]
    assert context["text"] == "alpha v1"
    assert context["statement_type"] == "direct"
    assert second["card"]["template_fields"]["alpha"][0]["text"] == "alpha v1"
    assert second["card"]["template_fields"]["beta"][0]["text"] == "beta v2"
    assert second["card"]["template_fields"]["gamma"][0]["text"] == "gamma v2"


# ---------------------------------------------------------------------------
# blank direct text with valid evidence is never "ok"
# ---------------------------------------------------------------------------


async def test_blank_card_field_with_evidence_needs_review(runtime) -> None:
    seeded = _seed(runtime, body_quotes=("alpha beta gamma",))

    def respond(_index: int, payload: dict[str, Any], _alias_map: dict[str, str]) -> dict[str, Any]:
        return _card_raw(
            payload,
            field_items={
                "main_results": [{"text": "   ", "evidence_ids": _aliases(payload)[:1], "statement_type": "direct"}]
            },
        )

    result = await generate_paper_card(
        runtime,
        _Gateway(respond),
        project_id=seeded["project_id"],
        document_id=seeded["document_id"],
    )
    item = result["card"]["main_results"][0]
    assert item["statement_type"] != "direct"
    assert item.get("verification_note")
    with runtime.session() as session:
        claim = session.execute(
            select(Claim).where(
                Claim.document_id == seeded["document_id"],
                Claim.kind == "field",
                Claim.slot == "main_results",
            )
        ).scalar_one()
        assert claim.status == "needs_review"
        assert claim.statement_type != "direct"


async def test_blank_template_field_with_evidence_needs_review(runtime) -> None:
    seeded = _seed(runtime, body_quotes=("alpha beta gamma",))
    template_id = _template(
        runtime,
        seeded["project_id"],
        [{"key": "core_claim", "label": "核心论点", "source": "body", "depends_on": []}],
    )

    def respond(_index: int, payload: dict[str, Any], _alias_map: dict[str, str]) -> dict[str, Any]:
        if not _template_group(payload):
            return _card_raw(payload)
        field = next(entry for entry in payload["template"]["fields"] if entry["key"] == "core_claim")
        return _card_raw(
            payload,
            template_entries=[
                {
                    "key": "core_claim",
                    "text": "",
                    "evidence_ids": field["allowed_evidence_aliases"][:1],
                    "statement_type": "direct",
                }
            ],
        )

    result = await generate_paper_card(
        runtime,
        _Gateway(respond),
        project_id=seeded["project_id"],
        document_id=seeded["document_id"],
        template_id=template_id,
    )
    item = result["card"]["template_fields"]["core_claim"][0]
    assert item["statement_type"] != "direct"
    assert item.get("verification_note")
    with runtime.session() as session:
        claim = session.execute(
            select(Claim).where(
                Claim.document_id == seeded["document_id"],
                Claim.kind == "template_field",
                Claim.slot == "core_claim",
            )
        ).scalar_one()
        assert claim.status == "needs_review"
        assert claim.statement_type != "direct"


async def test_real_missing_evidence_note_on_direct_field_is_preserved(runtime) -> None:
    seeded = _seed(runtime)

    def respond(_index: int, payload: dict[str, Any], _alias_map: dict[str, str]) -> dict[str, Any]:
        return _card_raw(
            payload,
            field_items={
                "main_results": [
                    {
                        "text": "结果字段有实质文本。",
                        "evidence_ids": [],
                        "statement_type": "direct",
                        "verification_note": SUMMARY_MISSING_EVIDENCE_NOTE,
                    }
                ]
            },
        )

    result = await generate_paper_card(
        runtime,
        _Gateway(respond),
        project_id=seeded["project_id"],
        document_id=seeded["document_id"],
    )

    item = result["card"]["main_results"][0]
    assert item["verification_note"] == SUMMARY_MISSING_EVIDENCE_NOTE
    assert "_synthetic_missing_evidence_note" not in item
    with runtime.session() as session:
        claim = session.execute(
            select(Claim).where(
                Claim.document_id == seeded["document_id"],
                Claim.kind == "field",
                Claim.slot == "main_results",
            )
        ).scalar_one()
        assert claim.statement_type == "not_reported"
        assert claim.status == "needs_review"


async def test_real_missing_evidence_note_on_not_reported_field_is_preserved(runtime) -> None:
    seeded = _seed(runtime)

    def respond(_index: int, payload: dict[str, Any], _alias_map: dict[str, str]) -> dict[str, Any]:
        return _card_raw(
            payload,
            field_items={
                "conclusions": [
                    {
                        "text": "论文未报告该结论。",
                        "evidence_ids": [],
                        "statement_type": "not_reported",
                        "verification_note": SUMMARY_MISSING_EVIDENCE_NOTE,
                    }
                ]
            },
        )

    result = await generate_paper_card(
        runtime,
        _Gateway(respond),
        project_id=seeded["project_id"],
        document_id=seeded["document_id"],
    )

    item = result["card"]["conclusions"][0]
    assert item["verification_note"] == SUMMARY_MISSING_EVIDENCE_NOTE
    with runtime.session() as session:
        claim = session.execute(
            select(Claim).where(
                Claim.document_id == seeded["document_id"],
                Claim.kind == "field",
                Claim.slot == "conclusions",
            )
        ).scalar_one()
        assert claim.statement_type == "not_reported"
        assert claim.status == "needs_review"


async def test_synthetic_missing_evidence_note_does_not_pollute_field_card(runtime) -> None:
    seeded = _seed(runtime)

    def respond(_index: int, payload: dict[str, Any], _alias_map: dict[str, str]) -> dict[str, Any]:
        return _card_raw(
            payload,
            field_items={
                "main_results": [
                    {"text": "结果字段有实质文本。", "evidence_ids": [], "statement_type": "direct"}
                ]
            },
        )

    result = await generate_paper_card(
        runtime,
        _Gateway(respond),
        project_id=seeded["project_id"],
        document_id=seeded["document_id"],
    )

    item = result["card"]["main_results"][0]
    assert "verification_note" not in item
    assert "_synthetic_missing_evidence_note" not in item
    with runtime.session() as session:
        claim = session.execute(
            select(Claim).where(
                Claim.document_id == seeded["document_id"],
                Claim.kind == "field",
                Claim.slot == "main_results",
            )
        ).scalar_one()
        assert claim.statement_type == "not_reported"
        assert claim.status == "needs_review"


async def test_real_missing_evidence_note_on_direct_template_field_is_preserved(runtime) -> None:
    seeded = _seed(runtime)
    template_id = _template(
        runtime,
        seeded["project_id"],
        [{"key": "core_claim", "label": "核心论点", "source": "body", "depends_on": []}],
    )

    def respond(_index: int, payload: dict[str, Any], _alias_map: dict[str, str]) -> dict[str, Any]:
        if not _template_group(payload):
            return _card_raw(payload)
        return _card_raw(
            payload,
            template_entries=[
                {
                    "key": "core_claim",
                    "text": "模板字段有实质文本。",
                    "evidence_ids": [],
                    "statement_type": "direct",
                    "verification_note": SUMMARY_MISSING_EVIDENCE_NOTE,
                }
            ],
        )

    result = await generate_paper_card(
        runtime,
        _Gateway(respond),
        project_id=seeded["project_id"],
        document_id=seeded["document_id"],
        template_id=template_id,
    )

    item = result["card"]["template_fields"]["core_claim"][0]
    assert item["verification_note"] == SUMMARY_MISSING_EVIDENCE_NOTE
    assert "_synthetic_missing_evidence_note" not in item
    with runtime.session() as session:
        claim = session.execute(
            select(Claim).where(
                Claim.document_id == seeded["document_id"],
                Claim.kind == "template_field",
                Claim.slot == "core_claim",
            )
        ).scalar_one()
        assert claim.statement_type == "not_reported"
        assert claim.status == "needs_review"


async def test_real_missing_evidence_note_on_not_reported_template_field_is_preserved(runtime) -> None:
    seeded = _seed(runtime)
    template_id = _template(
        runtime,
        seeded["project_id"],
        [{"key": "core_claim", "label": "核心论点", "source": "body", "depends_on": []}],
    )

    def respond(_index: int, payload: dict[str, Any], _alias_map: dict[str, str]) -> dict[str, Any]:
        if not _template_group(payload):
            return _card_raw(payload)
        return _card_raw(
            payload,
            template_entries=[
                {
                    "key": "core_claim",
                    "text": "论文未报告该模板字段。",
                    "evidence_ids": [],
                    "statement_type": "not_reported",
                    "verification_note": SUMMARY_MISSING_EVIDENCE_NOTE,
                }
            ],
        )

    result = await generate_paper_card(
        runtime,
        _Gateway(respond),
        project_id=seeded["project_id"],
        document_id=seeded["document_id"],
        template_id=template_id,
    )

    item = result["card"]["template_fields"]["core_claim"][0]
    assert item["verification_note"] == SUMMARY_MISSING_EVIDENCE_NOTE
    with runtime.session() as session:
        claim = session.execute(
            select(Claim).where(
                Claim.document_id == seeded["document_id"],
                Claim.kind == "template_field",
                Claim.slot == "core_claim",
            )
        ).scalar_one()
        assert claim.statement_type == "not_reported"
        assert claim.status == "needs_review"


async def test_synthetic_missing_evidence_note_does_not_pollute_template_field_card(runtime) -> None:
    seeded = _seed(runtime)
    template_id = _template(
        runtime,
        seeded["project_id"],
        [{"key": "core_claim", "label": "核心论点", "source": "body", "depends_on": []}],
    )

    def respond(_index: int, payload: dict[str, Any], _alias_map: dict[str, str]) -> dict[str, Any]:
        if not _template_group(payload):
            return _card_raw(payload)
        return _card_raw(
            payload,
            template_entries=[
                {
                    "key": "core_claim",
                    "text": "模板字段有实质文本。",
                    "evidence_ids": [],
                    "statement_type": "direct",
                }
            ],
        )

    result = await generate_paper_card(
        runtime,
        _Gateway(respond),
        project_id=seeded["project_id"],
        document_id=seeded["document_id"],
        template_id=template_id,
    )

    item = result["card"]["template_fields"]["core_claim"][0]
    assert "verification_note" not in item
    assert "_synthetic_missing_evidence_note" not in item
    with runtime.session() as session:
        claim = session.execute(
            select(Claim).where(
                Claim.document_id == seeded["document_id"],
                Claim.kind == "template_field",
                Claim.slot == "core_claim",
            )
        ).scalar_one()
        assert claim.statement_type == "not_reported"
        assert claim.status == "needs_review"


def _contains_marker(value: Any) -> bool:
    if isinstance(value, dict):
        return "_synthetic_missing_evidence_note" in value or any(
            _contains_marker(item) for item in value.values()
        )
    if isinstance(value, list):
        return any(_contains_marker(item) for item in value)
    return False


async def test_forged_summary_marker_never_leaks_to_card_detail_or_export(runtime) -> None:
    seeded = _seed(runtime)
    summary = _summary(alias="E1")
    summary[0]["_synthetic_missing_evidence_note"] = True

    def respond(_index: int, payload: dict[str, Any], _alias_map: dict[str, str]) -> dict[str, Any]:
        return _card_raw(payload, summary=summary)

    result = await generate_paper_card(
        runtime,
        _Gateway(respond),
        project_id=seeded["project_id"],
        document_id=seeded["document_id"],
    )

    assert not _contains_marker(result["card"])
    sentence = result["card"]["summary_sentences"][0]
    assert sentence["text"] == summary[0]["text"]
    assert sentence["evidence_ids"] == seeded["body_evidence_ids"][:1]
    assert sentence["statement_type"] == "direct"

    with runtime.session() as session:
        card = session.execute(
            select(PaperCard)
            .where(PaperCard.document_id == seeded["document_id"])
            .order_by(PaperCard.artifact_version.desc())
        ).scalars().first()
        assert card is not None
        assert not _contains_marker(card.fields_json)
        detail = document_detail(session, seeded["document_id"])
        assert not _contains_marker(detail["card"])
        assert detail["summary"][0]["text"] == summary[0]["text"]
        assert detail["summary"][0]["statement_type"] == "direct"
        assert detail["summary"][0]["status"] == "ok"
        exported = create_export(runtime.settings, session, seeded["project_id"], "json", {})
    payload = json.loads(pathlib.Path(exported["content_path"]).read_text(encoding="utf-8"))
    assert not _contains_marker(payload)


async def test_card_source_whitelist_excludes_cover_and_keeps_visual_captions(runtime) -> None:
    project_id = new_id("prj")
    document_id = new_id("doc")
    parse_run_id = new_id("run")
    cover_quote = "引用本文 DOI 在线阅读 您可能感兴趣"
    body_quote = "Body evidence about feedback."
    table_quote = "Table 1. Results by condition."
    figure_quote = "Figure 1. Learning curve."
    with runtime.session() as session:
        session.add(Project(id=project_id, name="卡片来源项目"))
        session.flush()
        session.add(
            Document(
                id=document_id,
                project_id=project_id,
                paper_no="P1",
                title="Card source paper",
                file_sha256="a" * 64,
                stored_path="/tmp/card-source.pdf",
                page_count=2,
                status="analyzed",
            )
        )
        session.flush()
        session.add(ParseRun(id=parse_run_id, document_id=document_id, status="complete"))
        session.flush()
        page_ids = {}
        for page_index, page_text in (
            (0, cover_quote),
            (1, f"{body_quote} {table_quote} {figure_quote}"),
        ):
            page_id = new_id("pg")
            session.add(
                Page(
                    id=page_id,
                    document_id=document_id,
                    parse_run_id=parse_run_id,
                    pdf_page_index=page_index,
                    width=100.0,
                    height=100.0,
                    text=page_text,
                )
            )
            page_ids[page_index] = page_id
        session.flush()

        def add_evidence(text: str, page_index: int, kind: str, block_type: str | None, ordinal: int) -> None:
            block_id = new_id("blk")
            evidence_id = f"EV-{new_id('ev')}"
            session.add(
                Block(
                    id=block_id,
                    document_id=document_id,
                    page_id=page_ids[page_index],
                    page_index=page_index,
                    block_no=ordinal,
                    reading_order=ordinal,
                    kind=kind,
                    block_type=block_type,
                    text=text,
                    section="results" if page_index == 1 else None,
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
                    page_id=page_ids[page_index],
                    page_index=page_index,
                    quote_raw=text,
                    quote_norm=text.lower(),
                    quote_hash=new_id("hash"),
                    bbox_json=[0.1, 0.2, 0.9, 0.3],
                    char_start=0,
                    char_end=len(text),
                    state="active",
                )
            )

        add_evidence(cover_quote, 0, "text", None, 1)
        add_evidence(body_quote, 1, "text", "body", 2)
        add_evidence(table_quote, 1, "table", "table_caption", 3)
        add_evidence(figure_quote, 1, "figure_caption", None, 4)

    template_id = _template(
        runtime,
        project_id,
        [
            {"key": "body_claim", "label": "正文", "source": "body", "depends_on": []},
            {"key": "table_claim", "label": "表格", "source": "table", "depends_on": []},
            {"key": "figure_claim", "label": "图示", "source": "figure_caption", "depends_on": []},
        ],
    )

    def respond(_index: int, payload: dict[str, Any], _alias_map: dict[str, str]) -> dict[str, Any]:
        if not _template_group(payload):
            return _card_raw(payload)
        entries = []
        for field in payload["template"]["fields"]:
            allowed = field["allowed_evidence_aliases"]
            entries.append(
                {
                    "key": field["key"],
                    "text": f"{field['key']} 的提取。",
                    "evidence_ids": allowed[:1],
                    "statement_type": "direct" if allowed else "not_reported",
                }
            )
        return _card_raw(payload, template_entries=entries)

    gateway = _Gateway(respond)
    await generate_paper_card(
        runtime,
        gateway,
        project_id=project_id,
        document_id=document_id,
        template_id=template_id,
    )

    template_payloads = [
        call["payload"]
        for call in gateway.calls
        if (call["payload"].get("group") or {}).get("kind") in ("template", "deps")
    ]
    evidence_texts = [item["text"] for payload in template_payloads for item in payload["evidence"]]
    assert cover_quote not in evidence_texts
    assert body_quote in evidence_texts
    assert table_quote in evidence_texts
    assert figure_quote in evidence_texts

    fields = {
        field["key"]: field
        for payload in template_payloads
        for field in payload["template"]["fields"]
    }
    text_by_alias = {
        item["alias"]: item["text"]
        for payload in template_payloads
        for item in payload["evidence"]
    }
    def allowed_texts(key: str) -> list[str]:
        return [
            text_by_alias[alias]
            for alias in fields[key]["allowed_evidence_aliases"]
            if alias in text_by_alias
        ]

    assert cover_quote not in allowed_texts("body_claim")
    assert body_quote in allowed_texts("body_claim")
    assert table_quote in allowed_texts("table_claim")
    assert figure_quote in allowed_texts("figure_claim")
