"""Card, template and evidence contract regressions for the backend refactor.

These tests lock the audit-confirmed card pipeline defects before the fix:

- summary slots must be paired by slot, never by list position;
- model ``evidence_ids`` must be a string array (fatal schema violation);
- generic card fields / template_fields must reject dict/string shapes;
- an evidence-less ``direct`` statement must never become an ``ok`` claim;
- the two extraction phases accept aliases only, never raw Evidence IDs;
- patching a non-active template version creates the chain's next version
  without duplicating a version number or leaving several active rows;
- the returned card and the persisted ``fields_json`` share one complete
  ``reused_claim_ids`` mapping;
- both extraction phases receive the paper-card schema, and one request builds
  its evidence index once instead of rescanning per field.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import func, select

from app.config import Settings
from app.db import Database
from app.errors import CoScienceError
from app.ids import new_id
from app.models import Claim, Document, EvidenceLink, ModelCall, PaperCard, Project, Template
from app.services.analysis import PAPER_CARD_SCHEMA, SUMMARY_SLOTS, generate_paper_card
from app.services.evidence import AliasMap, clean_and_validate
from app.services.paper_cards import CARD_FIELDS
from app.services.templates import create_template, patch_template
from tests.conftest import import_corpus, wait_task

TEMPLATE_FIELDS = [{"key": "core_claim", "label": "核心论点", "source": "body", "depends_on": []}]


# ---------------------------------------------------------------------------
# fixtures and fakes
# ---------------------------------------------------------------------------


def _project(client, name: str) -> dict[str, Any]:
    response = client.post(
        "/api/v1/projects",
        json={
            "name": name,
            "research_direction": "反馈与学习效果",
            "research_question": "反馈如何影响学习？",
            "purpose": "综述",
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def _parsed_document(client, project_id: str, corpus) -> str:
    imported = import_corpus(client, project_id, [corpus[0]])
    document_id = imported["files"][0]["document_id"]
    task = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"}).json()
    assert wait_task(client, task["task_id"])["state"] == "complete"
    return document_id


def _valid_card_payload(payload: dict[str, Any], aliases: list[str]) -> dict[str, Any]:
    slot_texts = {slot: f"摘要-{slot}" for slot in SUMMARY_SLOTS}
    return {
        "_meta": {"model_id": "fake-model", "prompt_hash": "fake-hash", "provider_mode": "mock", "model_call_id": "mc-fake"},
        "schema_version": "1.0",
        "document_id": payload.get("document_id"),
        "summary_sentences": [
            {"slot": slot, "text": slot_texts[slot], "evidence_ids": aliases[:1], "statement_type": "direct"}
            for slot in SUMMARY_SLOTS
        ],
        **{
            field: [{"text": f"{field} 的内容。", "evidence_ids": aliases[:1], "statement_type": "direct"}]
            for field in CARD_FIELDS
        },
        "template_fields": [
            {
                "key": entry["key"],
                "text": f"{entry['key']} 的提取。",
                "evidence_ids": aliases[:1],
                "statement_type": "direct",
            }
            for entry in payload["template"]["fields"]
        ],
    }


class _CardGateway:
    """Deterministic paper-card gateway; ``mutate`` edits the raw JSON."""

    def __init__(self, mutate=None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.mutate = mutate
        self.card_calls = 0

    async def complete_json(self, *, stage, payload, alias_map, project_id, **kwargs):
        self.calls.append(
            {
                "stage": stage,
                "payload": payload,
                "alias_map": dict(alias_map),
                "kwargs": dict(kwargs),
            }
        )
        aliases = [item["alias"] for item in payload.get("evidence", []) if item.get("alias")]
        if stage == "paper_card":
            self.card_calls += 1
            raw = _valid_card_payload(payload, aliases)
            if self.mutate is not None:
                self.mutate(raw, payload)
            return raw
        return {
            "_meta": {"model_id": "fake-model", "prompt_hash": "fake-hash", "provider_mode": "mock", "model_call_id": "mc-fake"},
            "schema_version": "1.0",
            "dimensions": [field["key"] for field in payload.get("dimensions", [])],
            "cells": [],
            "difference_groups": [],
        }


async def _generate(client, live_server, corpus, gateway, *, template_id: str | None = None, fields=None):
    project = _project(client, "卡片重构项目")
    document_id = _parsed_document(client, project["id"], corpus)
    if fields is not None:
        response = client.post(f"/api/v1/projects/{project['id']}/templates", json={"name": "卡片模板", "fields": fields})
        assert response.status_code == 201, response.text
        template_id = response.json()["id"]
    db = live_server["app"].state.db
    result = await generate_paper_card(
        db,
        gateway,
        project_id=project["id"],
        document_id=document_id,
        template_id=template_id,
    )
    return project, document_id, result


# ---------------------------------------------------------------------------
# summary slots
# ---------------------------------------------------------------------------


async def test_summary_slots_are_reordered_by_slot_not_by_position(client, live_server, corpus) -> None:
    def reverse_summary(raw: dict[str, Any], _payload: dict[str, Any]) -> None:
        raw["summary_sentences"] = list(reversed(raw["summary_sentences"]))

    gateway = _CardGateway(reverse_summary)
    _project_row, _document_id, result = await _generate(client, live_server, corpus, gateway)
    sentences = result["card"]["summary_sentences"]
    assert [sentence["slot"] for sentence in sentences] == list(SUMMARY_SLOTS)
    assert [sentence["text"] for sentence in sentences] == [f"摘要-{slot}" for slot in SUMMARY_SLOTS]


async def test_summary_duplicate_slot_is_still_rejected(client, live_server, corpus) -> None:
    def duplicate_slot(raw: dict[str, Any], _payload: dict[str, Any]) -> None:
        raw["summary_sentences"][4]["slot"] = "problem"

    gateway = _CardGateway(duplicate_slot)
    with pytest.raises(CoScienceError) as excinfo:
        await _generate(client, live_server, corpus, gateway)
    assert excinfo.value.code == "MODEL_SCHEMA_VIOLATION"


# ---------------------------------------------------------------------------
# evidence_ids shape
# ---------------------------------------------------------------------------


def _evidence(evidence_id: str = "EV-1") -> SimpleNamespace:
    return SimpleNamespace(
        id=evidence_id,
        project_id="prj",
        document_id="doc",
        quote_raw="quote",
        page_index=0,
        char_start=0,
    )


def test_clean_and_validate_rejects_non_list_evidence_ids() -> None:
    alias_map = AliasMap({"E1": "EV-1"})
    cleaned, report = clean_and_validate(
        {"items": [{"evidence_ids": "E1"}]},
        alias_map=alias_map,
        evidence_by_id={"EV-1": _evidence()},
        project_id="prj",
        allowed_document_ids={"doc"},
    )
    assert report.ok is False
    assert any(violation["code"] == "EVIDENCE_IDS_NOT_LIST" for violation in report.violations)
    # never iterate the string character by character
    assert cleaned["items"][0]["evidence_ids"] == []


def test_clean_and_validate_rejects_non_string_alias_items() -> None:
    alias_map = AliasMap({"E1": "EV-1"})
    cleaned, report = clean_and_validate(
        {"items": [{"evidence_ids": [123, "E1"]}]},
        alias_map=alias_map,
        evidence_by_id={"EV-1": _evidence()},
        project_id="prj",
        allowed_document_ids={"doc"},
    )
    assert report.ok is False
    assert any(violation["code"] == "EVIDENCE_ALIAS_NOT_STRING" for violation in report.violations)
    assert cleaned["items"][0]["evidence_ids"] == ["EV-1"]


async def test_card_with_string_evidence_ids_is_a_schema_violation(client, live_server, corpus) -> None:
    def string_evidence_ids(raw: dict[str, Any], _payload: dict[str, Any]) -> None:
        raw["main_results"] = [{"text": "字符串证据。", "evidence_ids": "E1", "statement_type": "direct"}]

    gateway = _CardGateway(string_evidence_ids)
    with pytest.raises(CoScienceError) as excinfo:
        await _generate(client, live_server, corpus, gateway)
    assert excinfo.value.code == "MODEL_SCHEMA_VIOLATION"


# ---------------------------------------------------------------------------
# illegal card/template shapes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_value", [{"text": "字典"}, "字符串"])
async def test_card_field_non_list_shape_is_rejected(client, live_server, corpus, bad_value) -> None:
    def bad_card_field(raw: dict[str, Any], _payload: dict[str, Any]) -> None:
        raw["main_results"] = bad_value

    gateway = _CardGateway(bad_card_field)
    with pytest.raises(CoScienceError) as excinfo:
        await _generate(client, live_server, corpus, gateway)
    assert excinfo.value.code == "MODEL_SCHEMA_VIOLATION"


@pytest.mark.parametrize("bad_value", [{"core_claim": []}, "not-a-list"])
async def test_template_fields_non_list_shape_is_rejected(client, live_server, corpus, bad_value) -> None:
    def bad_template_fields(raw: dict[str, Any], _payload: dict[str, Any]) -> None:
        raw["template_fields"] = bad_value

    gateway = _CardGateway(bad_template_fields)
    with pytest.raises(CoScienceError) as excinfo:
        await _generate(client, live_server, corpus, gateway, fields=TEMPLATE_FIELDS)
    assert excinfo.value.code == "MODEL_SCHEMA_VIOLATION"


async def test_template_fields_non_object_entry_is_rejected(client, live_server, corpus) -> None:
    def bad_entry(raw: dict[str, Any], _payload: dict[str, Any]) -> None:
        raw["template_fields"] = [*raw["template_fields"], "not-an-object"]

    gateway = _CardGateway(bad_entry)
    with pytest.raises(CoScienceError) as excinfo:
        await _generate(client, live_server, corpus, gateway, fields=TEMPLATE_FIELDS)
    assert excinfo.value.code == "MODEL_SCHEMA_VIOLATION"


# ---------------------------------------------------------------------------
# evidence-less direct statements
# ---------------------------------------------------------------------------


async def test_direct_without_evidence_never_becomes_an_ok_claim(client, live_server, corpus) -> None:
    def no_evidence(raw: dict[str, Any], _payload: dict[str, Any]) -> None:
        raw["main_results"] = [{"text": "未给出证据。", "evidence_ids": [], "statement_type": "direct"}]
        for entry in raw["template_fields"]:
            entry["evidence_ids"] = []
            entry["statement_type"] = "direct"

    gateway = _CardGateway(no_evidence)
    _project_row, document_id, result = await _generate(
        client, live_server, corpus, gateway, fields=TEMPLATE_FIELDS
    )
    assert result["card"]["main_results"][0]["statement_type"] == "not_reported"
    assert result["card"]["template_fields"]["core_claim"][0]["statement_type"] == "not_reported"

    db = live_server["app"].state.db
    with db.session() as session:
        field_claims = list(
            session.execute(
                select(Claim).where(Claim.document_id == document_id, Claim.kind == "field", Claim.slot == "main_results")
            ).scalars()
        )
        template_claims = list(
            session.execute(
                select(Claim).where(
                    Claim.document_id == document_id, Claim.kind == "template_field", Claim.slot == "core_claim"
                )
            ).scalars()
        )
        assert field_claims and template_claims
        assert all(claim.status != "ok" for claim in field_claims + template_claims)
        assert all(claim.statement_type == "not_reported" for claim in field_claims + template_claims)
        links = session.execute(
            select(func.count()).select_from(EvidenceLink).where(
                EvidenceLink.claim_id.in_([claim.id for claim in field_claims + template_claims])
            )
        ).scalar_one()
        assert links == 0


# ---------------------------------------------------------------------------
# two-phase alias rules
# ---------------------------------------------------------------------------


def _phase_fields() -> list[dict[str, Any]]:
    return [{"key": "core_claim", "label": "核心论点", "source": "body", "depends_on": []}]


def test_phase_validation_accepts_alias_and_resolves_it() -> None:
    from app.services.paper_cards import clean_template_phase_entries

    alias_map = AliasMap({"E1": "EV-1"})
    cleaned, violations = clean_template_phase_entries(
        [{"key": "core_claim", "text": "提取。", "evidence_ids": ["E1"], "statement_type": "direct"}],
        fields=_phase_fields(),
        allowed_ids_by_field={"core_claim": [("EV-1", "text")]},
        alias_map=alias_map,
    )
    assert violations == []
    item = cleaned["core_claim"][0]
    assert item["evidence_ids"] == ["EV-1"]
    assert item["evidence_aliases"] == ["E1"]


def test_phase_validation_rejects_raw_evidence_id_bypass() -> None:
    from app.services.paper_cards import clean_template_phase_entries

    alias_map = AliasMap({"E1": "EV-1"})
    cleaned, violations = clean_template_phase_entries(
        [{"key": "core_claim", "text": "提取。", "evidence_ids": ["EV-1"], "statement_type": "direct"}],
        fields=_phase_fields(),
        allowed_ids_by_field={"core_claim": [("EV-1", "text")]},
        alias_map=alias_map,
    )
    assert violations, "真实 Evidence ID 不得绕过 alias 白名单"
    assert cleaned["core_claim"][0]["evidence_ids"] == []


def test_phase_validation_rejects_unknown_alias_and_non_string_item() -> None:
    from app.services.paper_cards import clean_template_phase_entries

    alias_map = AliasMap({"E1": "EV-1"})
    _cleaned, violations = clean_template_phase_entries(
        [{"key": "core_claim", "text": "提取。", "evidence_ids": ["E9", 7], "statement_type": "direct"}],
        fields=_phase_fields(),
        allowed_ids_by_field={"core_claim": [("EV-1", "text")]},
        alias_map=alias_map,
    )
    assert any("E9" in violation for violation in violations)
    assert any("7" in violation for violation in violations)


async def test_followup_phase_rejects_real_evidence_id(client, live_server, corpus) -> None:
    fields = [
        {"key": "study_design", "label": "研究设计", "source": "body", "depends_on": []},
        {"key": "intervention", "label": "干预", "source": "body", "depends_on": ["study_design"]},
    ]

    class _SecondPhaseRawId(_CardGateway):
        def __init__(self) -> None:
            super().__init__()
            self.phase = 0

        async def complete_json(self, *, stage, payload, alias_map, project_id, **kwargs):
            first = self.phase
            self.phase += 1
            raw = await super().complete_json(
                stage=stage, payload=payload, alias_map=alias_map, project_id=project_id, **kwargs
            )
            if stage == "paper_card" and first > 0:
                real_id = next(iter(dict(alias_map).values()), None)
                if real_id:
                    raw["template_fields"] = [
                        {"key": "intervention", "text": "真实 ID。", "evidence_ids": [real_id], "statement_type": "direct"}
                    ]
            return raw

    gateway = _SecondPhaseRawId()
    with pytest.raises(CoScienceError) as excinfo:
        await _generate(client, live_server, corpus, gateway, fields=fields)
    assert excinfo.value.code == "MODEL_SCHEMA_VIOLATION"


# ---------------------------------------------------------------------------
# template patch versioning
# ---------------------------------------------------------------------------


@pytest.fixture()
def runtime(tmp_path):
    settings = Settings(mode="mock", data_dir=tmp_path, log_dir=tmp_path / "logs")
    db = Database(settings)
    db.migrate()
    yield db
    db.dispose()


def _seed_template(db: Database) -> tuple[str, str]:
    with db.session() as session:
        project = Project(id=new_id("prj"), name="模板项目")
        session.add(project)
        session.flush()
        template = create_template(session, project.id, name="模板", fields=TEMPLATE_FIELDS)
        return project.id, template.id


def test_patch_old_version_creates_chain_next_version(runtime) -> None:
    project_id, template_id = _seed_template(runtime)
    with runtime.session() as session:
        second = patch_template(session, template_id, fields=[{**TEMPLATE_FIELDS[0], "label": "新标签"}])
    assert second["version"] == 2

    with runtime.session() as session:
        third = patch_template(session, template_id, fields=[{**TEMPLATE_FIELDS[0], "label": "再次修改"}])

    assert third["version"] == 3
    with runtime.session() as session:
        rows = list(session.execute(select(Template).where(Template.project_id == project_id)).scalars())
        assert sorted(row.version for row in rows) == [1, 2, 3]
        active = [row for row in rows if row.is_active]
        assert len(active) == 1
        assert active[0].id == third["id"]


def test_patch_active_version_creates_one_next_version(runtime) -> None:
    project_id, template_id = _seed_template(runtime)
    with runtime.session() as session:
        second = patch_template(session, template_id, fields=[{**TEMPLATE_FIELDS[0], "label": "v2"}])
    with runtime.session() as session:
        third = patch_template(session, second["id"], fields=[{**TEMPLATE_FIELDS[0], "label": "v3"}])
    assert third["version"] == 3
    with runtime.session() as session:
        rows = list(session.execute(select(Template).where(Template.project_id == project_id)).scalars())
        assert sorted(row.version for row in rows) == [1, 2, 3]
        active = [row for row in rows if row.is_active]
        assert len(active) == 1 and active[0].version == 3


# ---------------------------------------------------------------------------
# persistence/response mapping and model-call contract
# ---------------------------------------------------------------------------


async def test_returned_card_and_fields_json_share_complete_claim_mapping(client, live_server, corpus) -> None:
    gateway = _CardGateway()
    _project_row, document_id, result = await _generate(
        client, live_server, corpus, gateway, fields=TEMPLATE_FIELDS
    )
    returned = result["card"]["template"]["reused_claim_ids"]
    assert set(returned) == {"core_claim"}

    db = live_server["app"].state.db
    with db.session() as session:
        card = session.execute(
            select(PaperCard).where(PaperCard.document_id == document_id, PaperCard.is_current.is_(True))
        ).scalar_one()
        persisted = card.fields_json["template"]["reused_claim_ids"]
        assert persisted == returned
        claim = session.get(Claim, persisted["core_claim"])
        assert claim is not None
        assert (claim.artifact_id, claim.slot, claim.kind) == (card.id, "core_claim", "template_field")


async def test_both_extraction_phases_receive_paper_card_schema(client, live_server, corpus) -> None:
    fields = [
        {"key": "study_design", "label": "研究设计", "source": "body", "depends_on": []},
        {"key": "intervention", "label": "干预", "source": "body", "depends_on": ["study_design"]},
    ]
    gateway = _CardGateway()
    await _generate(client, live_server, corpus, gateway, fields=fields)
    card_calls = [call for call in gateway.calls if call["stage"] == "paper_card"]
    assert len(card_calls) == 2
    assert all(call["kwargs"].get("extra_system") == PAPER_CARD_SCHEMA for call in card_calls)


async def test_request_builds_the_evidence_index_once(client, live_server, corpus, monkeypatch) -> None:
    import app.services.paper_cards as paper_cards

    calls = {"count": 0}
    original = paper_cards.evidence_with_kinds

    def counting(*args, **kwargs):
        calls["count"] += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(paper_cards, "evidence_with_kinds", counting)
    gateway = _CardGateway()
    await _generate(client, live_server, corpus, gateway)
    assert calls["count"] == 1, f"单次生成应按请求只扫描一次证据索引，实际扫描 {calls['count']} 次"


# ---------------------------------------------------------------------------
# bounded recovery after a truncated first card response
# ---------------------------------------------------------------------------


class _TruncatedInitialGateway(_CardGateway):
    """First request is truncated; grouped retries return only requested keys."""

    async def complete_json(self, *, stage, payload, alias_map, project_id, **kwargs):
        if "generation_fields" not in payload:
            self.calls.append(
                {
                    "stage": stage,
                    "payload": payload,
                    "alias_map": dict(alias_map),
                    "kwargs": dict(kwargs),
                }
            )
            raise CoScienceError("MODEL_OUTPUT_TRUNCATED", detail={"stage": stage, "finish_reason": "length"})
        raw = await super().complete_json(
            stage=stage, payload=payload, alias_map=alias_map, project_id=project_id, **kwargs
        )
        keys = payload["generation_fields"]
        return {
            **{key: raw[key] for key in keys},
            "_meta": raw["_meta"],
            "document_id": raw["document_id"],
        }


class _AlwaysTruncatedGateway(_CardGateway):
    """Every request, including each recovery group, exhausts its budget."""

    async def complete_json(self, *, stage, payload, alias_map, project_id, **kwargs):
        self.calls.append(
            {
                "stage": stage,
                "payload": payload,
                "alias_map": dict(alias_map),
                "kwargs": dict(kwargs),
            }
        )
        raise CoScienceError("MODEL_OUTPUT_TRUNCATED", detail={"stage": stage, "finish_reason": "length"})


async def test_truncated_initial_card_is_recovered_in_bounded_groups(client, live_server, corpus) -> None:
    gateway = _TruncatedInitialGateway()
    project, document_id, result = await _generate(
        client, live_server, corpus, gateway, fields=TEMPLATE_FIELDS
    )

    requested = [key for call in gateway.calls for key in call["payload"].get("generation_fields", [])]
    assert "summary_sentences" in requested
    assert "template_fields" in requested
    assert set(CARD_FIELDS).issubset(set(requested))
    assert len(result["card"]["summary_sentences"]) == 5
    assert result["card"]["document_id"] == document_id
    assert result["card"]["schema_version"] == "1.0"
    with live_server["app"].state.db.session() as session:
        assert result["card"]["title"] == session.get(Document, document_id).title
    assert result["card"]["research_question"] == project["research_question"]
    assert result["card"]["template_fields"]["core_claim"][0]["text"] == "core_claim 的提取。"
    assert result["card"]["template"]["dependency_call_count"] == 6

    initial = gateway.calls[0]
    assert "generation_fields" not in initial["payload"]
    assert [entry["key"] for entry in initial["payload"]["template"]["fields"]] == ["core_claim"]

    recovered = gateway.calls[1:]
    assert len(recovered) == 5
    for call in recovered:
        keys = call["payload"]["generation_fields"]
        assert call["kwargs"]["extra_system"].startswith(PAPER_CARD_SCHEMA)
        assert "本轮字段：" in call["kwargs"]["extra_system"]
        if keys == ["template_fields"]:
            assert [entry["key"] for entry in call["payload"]["template"]["fields"]] == ["core_claim"]
        else:
            assert call["payload"]["template"]["fields"] == []
    # The initial payload (and its nested template fields) must never be mutated.
    assert "generation_fields" not in initial["payload"]
    assert [entry["key"] for entry in initial["payload"]["template"]["fields"]] == ["core_claim"]


async def test_truncation_during_group_recovery_is_not_retried(client, live_server, corpus) -> None:
    project = _project(client, "截断恢复失败项目")
    document_id = _parsed_document(client, project["id"], corpus)
    gateway = _AlwaysTruncatedGateway()
    db = live_server["app"].state.db

    with pytest.raises(CoScienceError) as excinfo:
        await generate_paper_card(
            db,
            gateway,
            project_id=project["id"],
            document_id=document_id,
            template_id=None,
        )

    assert excinfo.value.code == "MODEL_OUTPUT_TRUNCATED"
    # initial request + exactly one recovery group, never a retry of the same group
    assert len(gateway.calls) == 2
    assert gateway.calls[1]["payload"]["generation_fields"] == ["summary_sentences"]
    with db.session() as session:
        cards = session.execute(
            select(func.count()).select_from(PaperCard).where(PaperCard.document_id == document_id)
        ).scalar_one()
        assert cards == 0


async def test_normal_initial_card_never_sends_generation_fields(client, live_server, corpus) -> None:
    gateway = _CardGateway()
    _project_row, _document_id, result = await _generate(
        client, live_server, corpus, gateway, fields=TEMPLATE_FIELDS
    )
    assert len(gateway.calls) == 1
    assert all("generation_fields" not in call["payload"] for call in gateway.calls)
    assert result["card"]["template"]["dependency_call_count"] == 1


class _GroupResponseGateway:
    def __init__(self, override, *, include_document_id: bool = True) -> None:
        self.override = override
        self.include_document_id = include_document_id
        self.calls: list[dict[str, Any]] = []

    async def complete_json(self, **kwargs):
        self.calls.append(kwargs)
        keys = kwargs["payload"]["generation_fields"]
        response = {"_meta": {}, **{key: [] for key in keys}}
        if self.include_document_id:
            response["document_id"] = "doc"
        return self.override(response, keys)


async def test_group_recovery_rejects_a_missing_field() -> None:
    from app.services.paper_cards import _complete_card_in_groups

    def drop_a_field(response: dict[str, Any], keys: list[str]) -> dict[str, Any]:
        if "background_and_problem" in keys:
            response.pop("background_and_problem")
        return response

    gateway = _GroupResponseGateway(drop_a_field)
    with pytest.raises(CoScienceError) as excinfo:
        await _complete_card_in_groups(
            gateway,
            payload={"document_id": "doc", "template": {"fields": []}},
            alias_map=AliasMap(),
            document_id="doc",
            project_id="prj",
            run_id=None,
            task_step_id=None,
            fault=None,
            deadline_at=None,
            cancel_event=None,
        )
    assert excinfo.value.code == "MODEL_SCHEMA_VIOLATION"
    assert any("background_and_problem" in error for error in excinfo.value.detail["errors"])


async def test_group_recovery_rejects_a_foreign_document_id() -> None:
    from app.services.paper_cards import _complete_card_in_groups

    def swap_document(response: dict[str, Any], keys: list[str]) -> dict[str, Any]:
        response["document_id"] = "doc-other"
        return response

    gateway = _GroupResponseGateway(swap_document)
    with pytest.raises(CoScienceError) as excinfo:
        await _complete_card_in_groups(
            gateway,
            payload={"document_id": "doc", "template": {"fields": []}},
            alias_map=AliasMap(),
            document_id="doc",
            project_id="prj",
            run_id=None,
            task_step_id=None,
            fault=None,
            deadline_at=None,
            cancel_event=None,
        )
    assert excinfo.value.code == "MODEL_SCHEMA_VIOLATION"


async def test_template_group_without_fields_is_not_requested() -> None:
    from app.services.paper_cards import _complete_card_in_groups

    gateway = _GroupResponseGateway(lambda response, keys: response)
    raw, _meta, calls = await _complete_card_in_groups(
        gateway,
        payload={"document_id": "doc", "template": {"fields": []}},
        alias_map=AliasMap(),
        document_id="doc",
        project_id="prj",
        run_id=None,
        task_step_id=None,
        fault=None,
        deadline_at=None,
        cancel_event=None,
    )

    assert calls == 4
    assert len(gateway.calls) == 4
    assert raw["template_fields"] == []
    assert all(
        "template_fields" not in call["payload"]["generation_fields"] for call in gateway.calls
    )
    assert set(CARD_FIELDS).issubset(set(raw))


class _TopLevelMetadataGateway(_CardGateway):
    """Normal model path that emits the card's ordinary top-level metadata."""

    async def complete_json(self, *, stage, payload, alias_map, project_id, **kwargs):
        raw = await super().complete_json(
            stage=stage, payload=payload, alias_map=alias_map, project_id=project_id, **kwargs
        )
        if stage == "paper_card":
            aliases = [item["alias"] for item in payload.get("evidence", []) if item.get("alias")]
            raw["title"] = payload["title"]
            raw["research_question"] = payload["research_question"]
            raw["claims"] = [
                {
                    "topic": "核心论点",
                    "text": "顶层论点。",
                    "evidence_ids": aliases[:1],
                    "statement_type": "direct",
                }
            ]
        return raw


async def test_normal_card_keeps_top_level_contract(client, live_server, corpus) -> None:
    gateway = _TopLevelMetadataGateway()
    project, document_id, result = await _generate(
        client, live_server, corpus, gateway, fields=TEMPLATE_FIELDS
    )
    card = result["card"]
    with live_server["app"].state.db.session() as session:
        title = session.get(Document, document_id).title
    assert card["schema_version"] == "1.0"
    assert card["title"] == title
    assert card["research_question"] == project["research_question"]
    assert card["claims"][0]["text"] == "顶层论点。"
    assert set(card["claims"][0]["evidence_ids"]) <= set(gateway.calls[0]["alias_map"].values())
    assert result["violations"] == []


class _RecoveredMetadataGateway(_TruncatedInitialGateway):
    """Recovery groups volunteer top-level claims and template pollution."""

    async def complete_json(self, *, stage, payload, alias_map, project_id, **kwargs):
        response = await super().complete_json(
            stage=stage, payload=payload, alias_map=alias_map, project_id=project_id, **kwargs
        )
        if "generation_fields" in payload:
            aliases = [item["alias"] for item in payload.get("evidence", []) if item.get("alias")]
            response["claims"] = [
                {
                    "topic": "核心论点",
                    "text": "分组顶层论点。",
                    "evidence_ids": aliases[:1],
                    "statement_type": "direct",
                }
            ]
            if "template_fields" not in payload["generation_fields"]:
                response["template_fields"] = [
                    {
                        "key": "core_claim",
                        "text": "其他组不应污染模板字段。",
                        "evidence_ids": [],
                        "statement_type": "not_reported",
                    }
                ]
        return response


async def test_recovered_card_keeps_contract_and_ignores_template_pollution(client, live_server, corpus) -> None:
    gateway = _RecoveredMetadataGateway()
    project, document_id, result = await _generate(
        client, live_server, corpus, gateway, fields=TEMPLATE_FIELDS
    )
    card = result["card"]
    with live_server["app"].state.db.session() as session:
        title = session.get(Document, document_id).title
    assert card["schema_version"] == "1.0"
    assert card["title"] == title
    assert card["research_question"] == project["research_question"]
    assert card["document_id"] == document_id
    assert card["claims"][0]["text"] == "分组顶层论点。"
    assert set(card["claims"][0]["evidence_ids"]) <= set(gateway.calls[0]["alias_map"].values())
    assert card["template_fields"]["core_claim"][0]["text"] == "core_claim 的提取。"
    assert result["violations"] == []


async def test_group_recovery_rejects_a_none_field() -> None:
    from app.services.paper_cards import _complete_card_in_groups

    def none_field(response: dict[str, Any], keys: list[str]) -> dict[str, Any]:
        if "summary_sentences" in keys:
            response["summary_sentences"] = None
        return response

    gateway = _GroupResponseGateway(none_field)
    with pytest.raises(CoScienceError) as excinfo:
        await _complete_card_in_groups(
            gateway,
            payload={"document_id": "doc", "template": {"fields": []}},
            alias_map=AliasMap(),
            document_id="doc",
            project_id="prj",
            run_id=None,
            task_step_id=None,
            fault=None,
            deadline_at=None,
            cancel_event=None,
        )
    assert excinfo.value.code == "MODEL_SCHEMA_VIOLATION"
    assert any("summary_sentences" in error for error in excinfo.value.detail["errors"])


async def test_group_recovery_rejects_an_empty_document_id() -> None:
    from app.services.paper_cards import _complete_card_in_groups

    def blank_document(response: dict[str, Any], keys: list[str]) -> dict[str, Any]:
        response["document_id"] = ""
        return response

    gateway = _GroupResponseGateway(blank_document)
    with pytest.raises(CoScienceError) as excinfo:
        await _complete_card_in_groups(
            gateway,
            payload={"document_id": "doc", "template": {"fields": []}},
            alias_map=AliasMap(),
            document_id="doc",
            project_id="prj",
            run_id=None,
            task_step_id=None,
            fault=None,
            deadline_at=None,
            cancel_event=None,
        )
    assert excinfo.value.code == "MODEL_SCHEMA_VIOLATION"


async def test_group_recovery_keeps_the_target_document_id_when_missing() -> None:
    from app.services.paper_cards import _complete_card_in_groups

    gateway = _GroupResponseGateway(lambda response, keys: response, include_document_id=False)
    raw, _meta, calls = await _complete_card_in_groups(
        gateway,
        payload={"document_id": "doc", "template": {"fields": []}},
        alias_map=AliasMap(),
        document_id="doc",
        project_id="prj",
        run_id=None,
        task_step_id=None,
        fault=None,
        deadline_at=None,
        cancel_event=None,
    )

    assert calls == 4
    assert raw["document_id"] == "doc"
    assert raw["schema_version"] == "1.0"
    assert raw["title"] is None
    assert raw["research_question"] is None


class _SecondGroupFailsGateway(_CardGateway):
    """First group succeeds; the second raises a terminal task error."""

    def __init__(self, code: str) -> None:
        super().__init__()
        self.code = code

    async def complete_json(self, *, stage, payload, alias_map, project_id, **kwargs):
        self.calls.append(
            {
                "stage": stage,
                "payload": payload,
                "alias_map": dict(alias_map),
                "kwargs": dict(kwargs),
            }
        )
        if "generation_fields" not in payload:
            raise CoScienceError("MODEL_OUTPUT_TRUNCATED", detail={"stage": stage, "finish_reason": "length"})
        keys = payload["generation_fields"]
        if keys == list(CARD_FIELDS[:3]):
            raise CoScienceError(self.code, detail={"stage": stage})
        aliases = [item["alias"] for item in payload.get("evidence", []) if item.get("alias")]
        raw = _valid_card_payload(payload, aliases)
        return {
            **{key: raw[key] for key in keys},
            "_meta": raw["_meta"],
            "document_id": raw["document_id"],
        }


@pytest.mark.parametrize("code", ["CANCELLED", "DEADLINE_EXCEEDED"])
async def test_second_recovery_group_failure_stops_and_writes_no_card(
    client, live_server, corpus, code
) -> None:
    project = _project(client, "恢复中途中止项目")
    document_id = _parsed_document(client, project["id"], corpus)
    gateway = _SecondGroupFailsGateway(code)
    db = live_server["app"].state.db

    with pytest.raises(CoScienceError) as excinfo:
        await generate_paper_card(db, gateway, project_id=project["id"], document_id=document_id)

    assert excinfo.value.code == code
    assert len(gateway.calls) == 3
    assert [call["payload"]["generation_fields"] for call in gateway.calls[1:]] == [
        ["summary_sentences"],
        list(CARD_FIELDS[:3]),
    ]
    with db.session() as session:
        cards = session.execute(
            select(func.count()).select_from(PaperCard).where(PaperCard.document_id == document_id)
        ).scalar_one()
    assert cards == 0


async def test_real_gateway_recovers_truncated_card_across_six_model_calls(
    client, live_server, corpus, monkeypatch, tmp_path
) -> None:
    from app.llm.gateway import ModelGateway

    project = _project(client, "真实网关截断恢复项目")
    document_id = _parsed_document(client, project["id"], corpus)
    template_response = client.post(
        f"/api/v1/projects/{project['id']}/templates",
        json={"name": "跨层模板", "fields": TEMPLATE_FIELDS},
    )
    assert template_response.status_code == 201, template_response.text
    template_id = template_response.json()["id"]
    db = live_server["app"].state.db
    settings = Settings(
        mode="live",
        data_dir=tmp_path,
        log_dir=tmp_path / "logs",
        llm_api_key="test-key",
        llm_base_url="https://provider.example/v1",
        llm_protocol="openai-chat",
        llm_model="deepseek-v4.1-flash",
        llm_max_output_tokens=4000,
    )
    gateway = ModelGateway(settings, db, "token")
    requests: list[dict[str, Any]] = []

    async def fake_post(url, headers, body, timeout, adapter_name, **kwargs):
        request_payload = json.loads(body["messages"][-1]["content"])["payload"]
        requests.append(request_payload)
        if "generation_fields" not in request_payload:
            content = '{"summary_sentences": ['
            finish_reason = "length"
            tokens = (5000, 4000)
            request_id = "chatcmpl-initial"
        else:
            aliases = [item["alias"] for item in request_payload.get("evidence", []) if item.get("alias")]
            full = _valid_card_payload(request_payload, aliases)
            requested = request_payload["generation_fields"]
            group = {key: full[key] for key in requested}
            group["document_id"] = request_payload["document_id"]
            content = json.dumps(group, ensure_ascii=False)
            finish_reason = "stop"
            tokens = (1000, 500)
            request_id = f"chatcmpl-group-{len(requests)}"
        return {
            "id": request_id,
            "model": settings.llm_model,
            "choices": [
                {
                    "finish_reason": finish_reason,
                    "message": {"role": "assistant", "content": content},
                }
            ],
            "usage": {"prompt_tokens": tokens[0], "completion_tokens": tokens[1]},
        }

    monkeypatch.setattr("app.llm.adapters.post_json", fake_post)

    result = await generate_paper_card(
        db,
        gateway,
        project_id=project["id"],
        document_id=document_id,
        template_id=template_id,
    )

    assert len(requests) == 6
    assert [request.get("generation_fields") for request in requests[1:]] == [
        ["summary_sentences"],
        list(CARD_FIELDS[:3]),
        list(CARD_FIELDS[3:6]),
        list(CARD_FIELDS[6:]),
        ["template_fields"],
    ]

    with db.session() as session:
        calls = list(
            session.execute(select(ModelCall).where(ModelCall.project_id == project["id"])).scalars()
        )
        card = session.execute(
            select(PaperCard).where(PaperCard.document_id == document_id, PaperCard.is_current.is_(True))
        ).scalar_one()

    assert len(calls) == 6
    failed = [call for call in calls if call.state == "failed"]
    succeeded = [call for call in calls if call.state == "succeeded"]
    assert len(failed) == 1
    assert failed[0].error_code == "MODEL_OUTPUT_TRUNCATED"
    assert (failed[0].tokens_in, failed[0].tokens_out) == (5000, 4000)
    assert len(succeeded) == 5
    assert all((call.tokens_in, call.tokens_out) == (1000, 500) for call in succeeded)
    assert all(call.error_code is None and call.provider_request_id for call in succeeded)
    assert sum(call.tokens_in for call in calls) == 10000
    assert sum(call.tokens_out for call in calls) == 6500

    fields = card.fields_json
    assert fields["document_id"] == document_id
    assert [sentence["slot"] for sentence in fields["summary_sentences"]] == list(SUMMARY_SLOTS)
    assert all(fields[field] for field in CARD_FIELDS)
    assert fields["template_fields"]["core_claim"][0]["text"] == "core_claim 的提取。"
    assert result["card"]["template"]["dependency_call_count"] == 6
