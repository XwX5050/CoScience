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
from app.services.analysis import SUMMARY_SLOTS, generate_paper_card
from app.services.evidence import AliasMap, clean_and_validate
from app.services.paper_cards import CARD_FIELDS
from app.services.templates import create_template, patch_template
from tests.conftest import import_corpus, wait_task
from tests.test_ai_card_matrix_integration import card_group_arguments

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
            {
                "slot": slot,
                "text": slot_texts[slot],
                "evidence_ids": aliases[:1],
                "statement_type": "direct",
                "verification_note": "",
            }
            for slot in SUMMARY_SLOTS
        ],
        **{
            field: [
                {
                    "text": f"{field} 的内容。",
                    "evidence_ids": aliases[:1],
                    "statement_type": "direct",
                    "verification_note": "",
                }
            ]
            for field in CARD_FIELDS
        },
        "template_fields": [
            {
                "key": entry["key"],
                "text": f"{entry['key']} 的提取。",
                "evidence_ids": aliases[:1],
                "statement_type": "direct",
                "verification_note": "",
            }
            for entry in payload["template"]["fields"]
        ],
    }


class _CardGateway:
    """Deterministic paper-card gateway; ``mutate`` edits the raw whole card."""

    def __init__(self, mutate=None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.mutate = mutate
        self.card_calls = 0

    async def complete_structured(self, contract, payload, **kwargs):
        alias_map = dict(kwargs.get("alias_map") or {})
        self.calls.append(
            {
                "group": dict(payload.get("group") or {}),
                "payload": payload,
                "alias_map": alias_map,
                "kwargs": dict(kwargs),
            }
        )
        aliases = [item["alias"] for item in payload.get("evidence", []) if item.get("alias")]
        self.card_calls += 1
        raw = _valid_card_payload(payload, aliases)
        if self.mutate is not None:
            self.mutate(raw, payload)
        return card_group_arguments(raw, payload["group"], payload)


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


async def test_dependency_group_rejects_real_evidence_id(client, live_server, corpus) -> None:
    fields = [
        {"key": "study_design", "label": "研究设计", "source": "body", "depends_on": []},
        {"key": "intervention", "label": "干预", "source": "body", "depends_on": ["study_design"]},
    ]

    def raw_evidence_id(raw: dict[str, Any], payload: dict[str, Any]) -> None:
        if payload["group"]["kind"] == "deps":
            raw["template_fields"] = [
                {
                    "key": "intervention",
                    "text": "真实 ID。",
                    "evidence_ids": ["EV-not-an-alias"],
                    "statement_type": "direct",
                }
            ]

    gateway = _CardGateway(raw_evidence_id)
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
# grouped contract behaviour
# ---------------------------------------------------------------------------


async def test_both_extraction_groups_receive_their_own_contract_keys(client, live_server, corpus) -> None:
    fields = [
        {"key": "study_design", "label": "研究设计", "source": "body", "depends_on": []},
        {"key": "intervention", "label": "干预", "source": "body", "depends_on": ["study_design"]},
    ]
    gateway = _CardGateway()
    await _generate(client, live_server, corpus, gateway, fields=fields)
    groups = [call["group"] for call in gateway.calls]
    assert [group["kind"] for group in groups] == [
        "summary",
        "fields",
        "fields",
        "fields",
        "template",
        "deps",
    ]
    assert groups[4]["keys"] == ["study_design"]
    assert groups[5]["keys"] == ["intervention"]
    assert groups[5]["depends_on_values"]["intervention"]["study_design"][0]["text"] == "study_design 的提取。"


async def test_truncated_multi_field_group_is_bisected_to_single_fields(client, live_server, corpus) -> None:
    def truncate_multi(raw, payload):
        group = payload["group"]
        if group["kind"] == "fields" and len(group["keys"]) > 1:
            raise CoScienceError("MODEL_OUTPUT_TRUNCATED", detail={"stage": "paper_card"})
        return None

    gateway = _CardGateway(truncate_multi)
    _project_row, _document_id, result = await _generate(client, live_server, corpus, gateway)
    field_calls = [call for call in gateway.calls if call["group"]["kind"] == "fields"]
    single_keys = [
        call["group"]["keys"][0] for call in field_calls if len(call["group"]["keys"]) == 1
    ]
    assert sorted(single_keys) == sorted(CARD_FIELDS)
    assert set(CARD_FIELDS).issubset(result["card"])


async def test_single_field_truncation_is_terminal_and_publishes_nothing(client, live_server, corpus) -> None:
    project = _project(client, "单字段截断项目")
    document_id = _parsed_document(client, project["id"], corpus)

    def always_truncate(raw, payload):
        if payload["group"]["kind"] == "fields":
            raise CoScienceError("MODEL_OUTPUT_TRUNCATED", detail={"stage": "paper_card"})
        return None

    gateway = _CardGateway(always_truncate)
    db = live_server["app"].state.db
    with pytest.raises(CoScienceError) as excinfo:
        await generate_paper_card(
            db,
            gateway,
            project_id=project["id"],
            document_id=document_id,
        )
    assert excinfo.value.code == "MODEL_OUTPUT_TRUNCATED"
    with db.session() as session:
        assert (
            session.execute(
                select(func.count()).select_from(PaperCard).where(PaperCard.document_id == document_id)
            ).scalar_one()
            == 0
        )


async def test_foreign_document_group_is_rejected(client, live_server, corpus) -> None:
    project = _project(client, "外文分组项目")
    document_id = _parsed_document(client, project["id"], corpus)

    gateway = _CardGateway()
    gateway.mutate = lambda raw, payload: raw.update({"document_id": "doc-other"})
    db = live_server["app"].state.db
    with pytest.raises(CoScienceError) as excinfo:
        await generate_paper_card(db, gateway, project_id=project["id"], document_id=document_id)
    assert excinfo.value.code == "MODEL_SCHEMA_VIOLATION"
    assert "document_id" in str(excinfo.value.detail)


async def test_real_gateway_uses_grouped_contract_and_length_recovery(
    client, live_server, corpus, monkeypatch, tmp_path
) -> None:
    from app.ai.client import AiRuntimeError, FakeAiRuntimeClient, fake_structured_result
    from app.llm.gateway import ModelGateway
    from tests.test_ai_card_matrix_integration import card_group_arguments

    project = _project(client, "真实网关分组项目")
    document_id = _parsed_document(client, project["id"], corpus)
    template_id = client.post(
        f"/api/v1/projects/{project['id']}/templates",
        json={"name": "跨层模板", "fields": TEMPLATE_FIELDS},
    ).json()["id"]
    db = live_server["app"].state.db
    settings = Settings(
        mode="mock",
        data_dir=tmp_path,
        log_dir=tmp_path / "logs",
        llm_model="deepseek-v4.1-flash",
        llm_max_output_tokens=4000,
    )

    class Client(FakeAiRuntimeClient):
        def __init__(self) -> None:
            super().__init__()
            self.requests: list[dict[str, Any]] = []

        async def generate(self, request, **kwargs):
            payload = json.loads(request.messages[-1]["content"])["payload"]
            self.requests.append(payload)
            group = payload["group"]
            aliases = [item["alias"] for item in payload.get("evidence", []) if item.get("alias")]
            if group["kind"] == "fields" and len(group["keys"]) > 1:
                raise AiRuntimeError("LENGTH", detail={"finish_reason": "length"}, request_attempted=True)
            raw = _valid_card_payload(payload, aliases)
            arguments = card_group_arguments(raw, group, payload)
            arguments.pop("_meta", None)
            return fake_structured_result(arguments, tool_name=request.tools[0]["name"], model=request.model)

    client = Client()
    gateway = ModelGateway(settings, db, "token", ai_client=client)
    result = await generate_paper_card(
        db,
        gateway,
        project_id=project["id"],
        document_id=document_id,
        template_id=template_id,
    )
    assert result["card"]["document_id"] == document_id
    assert set(CARD_FIELDS).issubset(result["card"])
    assert any(
        payload["group"]["kind"] == "fields" and len(payload["group"]["keys"]) == 1
        for payload in client.requests
    )
    with db.session() as session:
        calls = list(session.execute(select(ModelCall).where(ModelCall.project_id == project["id"])).scalars())
        assert calls
        assert all(call.contract_version == "paper_card.tool_v1" for call in calls)
        assert all(call.group_key for call in calls)


# ---------------------------------------------------------------------------
# top-level contract
# ---------------------------------------------------------------------------


async def test_normal_card_keeps_target_metadata_without_model_claims(client, live_server, corpus) -> None:
    gateway = _CardGateway()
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
    assert card["template_fields"]["core_claim"][0]["text"] == "core_claim 的提取。"
    assert result["violations"] == []
