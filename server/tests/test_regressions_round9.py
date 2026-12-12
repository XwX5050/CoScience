"""Round-9 (P1 first batch): editable extraction templates truly drive extraction + matrix.

Scope: template field validation, template_id flowing from /analyze into task
execution/paper card/matrix, matrix persistence of template id/version with a
snapshot-backed view, content-hash validity keys with field-level partial
invalidation, and no fabrication for evidence-less custom fields.
"""

from __future__ import annotations

import httpx

from tests.conftest import import_corpus, wait_task
from tests.test_ai_card_matrix_integration import (
    card_group_arguments,
    matrix_group_arguments,
)

DEFAULT_KEYS = [
    "research_question",
    "core_claim",
    "theory_method",
    "sample_data",
    "key_evidence",
    "main_conclusion",
    "applicability",
    "limitation",
]
INTERVENTION = {"key": "intervention", "label": "干预措施", "source": "body", "depends_on": ["sample_data"]}


def _project(client: httpx.Client, name: str) -> dict:
    return client.post(
        "/api/v1/projects",
        json={"name": name, "research_direction": "反馈与学习效果", "research_question": "反馈如何影响学习？", "purpose": "综述"},
    ).json()


def _count(db, model, **filters) -> int:
    from sqlalchemy import func, select

    with db.session() as session:
        stmt = select(func.count()).select_from(model)
        for key, value in filters.items():
            stmt = stmt.where(getattr(model, key) == value)
        return int(session.execute(stmt).scalar() or 0)


# ---------------------------------------------------------------------------
# counterexample 1: template field validation
# ---------------------------------------------------------------------------


def test_template_field_validation_rejects_bad_specs(client: httpx.Client) -> None:
    project = _project(client, "模板校验项目")
    base = [{"key": key, "label": key, "source": "body", "depends_on": []} for key in DEFAULT_KEYS]

    def create(fields: list[dict]) -> httpx.Response:
        return client.post(f"/api/v1/projects/{project['id']}/templates", json={"name": "校验", "fields": fields})

    # duplicate keys
    response = create([*base, {"key": "sample_data", "label": "重复", "source": "body", "depends_on": []}])
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_FAILED"

    # empty label
    response = create([*base, {"key": "intervention", "label": "  ", "source": "body", "depends_on": []}])
    assert response.status_code == 422

    # source outside 正文/表格/图注
    response = create([*base, {"key": "intervention", "label": "干预", "source": "附录", "depends_on": []}])
    assert response.status_code == 422

    # illegal key
    response = create([*base, {"key": "Bad-Key", "label": "非法", "source": "body", "depends_on": []}])
    assert response.status_code == 422

    # depends_on referencing a missing field
    response = create([*base, {"key": "intervention", "label": "干预", "source": "body", "depends_on": ["nonexistent"]}])
    assert response.status_code == 422

    # depends_on cycle a -> b -> a
    response = create(
        [
            *base,
            {"key": "alpha", "label": "甲", "source": "body", "depends_on": ["beta"]},
            {"key": "beta", "label": "乙", "source": "body", "depends_on": ["alpha"]},
        ]
    )
    assert response.status_code == 422

    # self dependency
    response = create([*base, {"key": "alpha", "label": "甲", "source": "body", "depends_on": ["alpha"]}])
    assert response.status_code == 422

    # valid template is accepted and normalized (source default, depends_on list)
    response = create([*base, INTERVENTION])
    assert response.status_code == 201, response.text
    created = response.json()
    assert created["fields"][-1]["key"] == "intervention"
    assert created["fields"][-1]["source"] == "body"

    # patch also validates: duplicate keys rejected
    patched = client.patch(
        f"/api/v1/templates/{created['id']}",
        json={"fields": [*base, {"key": "sample_data", "label": "重复", "source": "body", "depends_on": []}]},
    )
    assert patched.status_code == 422, patched.text


# ---------------------------------------------------------------------------
# counterexample 2: template_id flows into model input, card fields, matrix
# ---------------------------------------------------------------------------


class _FakeGateway:
    """Records the exact payload sent to the model and returns controlled JSON."""

    def __init__(self) -> None:
        self.captured: list[dict] = []

    def whole_card(self, payload: dict) -> dict:
        from app.services.analysis import SUMMARY_SLOTS

        aliases = [item["alias"] for item in payload.get("evidence", []) if item.get("alias")]
        template_entries = []
        for entry in (payload.get("template") or {}).get("fields", []):
            key = entry["key"]
            if key == "intervention":
                template_entries.append(
                    {"key": key, "text": "采用了即时反馈作为干预。", "evidence_ids": aliases[:1], "statement_type": "direct"}
                )
            elif key == "no_evidence_field":
                template_entries.append(
                    {"key": key, "text": "论文未报告该字段。", "evidence_ids": [], "statement_type": "not_reported"}
                )
            else:
                template_entries.append(
                    {"key": key, "text": f"{key} 的提取。", "evidence_ids": aliases[:1], "statement_type": "direct"}
                )
        return {
            "_meta": {"model_id": "fake-model", "prompt_hash": "fake-prompt-hash", "provider_mode": "mock", "model_call_id": "mc-fake"},
            "schema_version": "1.0",
            "document_id": payload.get("document_id"),
            "summary_sentences": [
                {"slot": slot, "text": f"{slot} 的句子。", "evidence_ids": aliases[:1], "statement_type": "direct"}
                for slot in SUMMARY_SLOTS
            ],
            **{
                field: [{"text": f"{field} 的内容。", "evidence_ids": aliases[:1], "statement_type": "direct"}]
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
            "template_fields": template_entries,
        }

    def whole_matrix(self, payload: dict) -> dict:
        documents = payload.get("documents", [])
        dimension_keys = [item["key"] for item in payload.get("dimensions", [])]
        cells = []
        for doc in documents:
            doc_aliases = [item["alias"] for item in doc.get("evidence", []) if item.get("alias")]
            for key in dimension_keys:
                if key == "no_evidence_field":
                    cells.append(
                        {
                            "document_id": doc["document_id"],
                            "dimension_key": key,
                            "text": "声称已报告但没有证据。",
                            "stance": "reported",
                            "evidence_ids": [],
                        }
                    )
                    continue
                cells.append(
                    {
                        "document_id": doc["document_id"],
                        "dimension_key": key,
                        "text": f"{doc['paper_no']} 在 {key} 的观点。",
                        "stance": "reported",
                        "evidence_ids": doc_aliases[:1],
                    }
                )
        groups = []
        if len(documents) >= 2:
            left, right = documents[0], documents[1]
            left_aliases = [item["alias"] for item in left.get("evidence", []) if item.get("alias")]
            right_aliases = [item["alias"] for item in right.get("evidence", []) if item.get("alias")]
            if left_aliases and right_aliases:
                groups.append(
                    {
                        "dimension_key": dimension_keys[0],
                        "relation": "genuine_difference",
                        "comparability": "limited",
                        "rationale": "两篇观点不同。",
                        "sides": [
                            {"document_id": left["document_id"], "position": "左", "evidence_ids": left_aliases[:1]},
                            {"document_id": right["document_id"], "position": "右", "evidence_ids": right_aliases[:1]},
                        ],
                    }
                )
        return {
            "_meta": {"model_id": "fake-model", "prompt_hash": "fake-prompt-hash", "provider_mode": "mock", "model_call_id": "mc-fake"},
            "schema_version": "1.0",
            "dimensions": dimension_keys,
            "cells": cells,
            "difference_groups": groups,
        }

    async def complete_structured(self, contract, payload, **kwargs):
        group = payload["group"]
        self.captured.append({"stage": contract.stage, "payload": payload, "group": group, "alias_map": dict(kwargs.get("alias_map") or {})})
        if contract.stage == "paper_card":
            return card_group_arguments(self.whole_card(payload), group, payload)
        return matrix_group_arguments(self.whole_matrix(payload), group)


async def test_model_input_and_card_fields_carry_custom_template(client: httpx.Client, live_server, corpus) -> None:
    from app.services.analysis import generate_paper_card
    from app.services.templates import content_hash, normalize_fields

    project = _project(client, "假网关卡片项目")
    imported = import_corpus(client, project["id"], [corpus[0]])
    document_id = imported["files"][0]["document_id"]
    task = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"}).json()
    assert wait_task(client, task["task_id"])["state"] == "complete"

    template = client.post(
        f"/api/v1/projects/{project['id']}/templates",
        json={
            "name": "自定义模板",
            "fields": [INTERVENTION, {"key": "no_evidence_field", "label": "未报告字段"}, *({"key": key, "label": key} for key in DEFAULT_KEYS)],
        },
    ).json()
    fields = normalize_fields(template["fields"])
    assert fields[0]["key"] == "intervention"

    gateway = _FakeGateway()
    db = live_server["app"].state.db
    result = await generate_paper_card(db, gateway, project_id=project["id"], document_id=document_id, template_id=template["id"])

    # the model extraction input contains the template (custom fields present;
    # since R13 a field whose depends_on sibling is extracted in the same run is
    # requested in a second phase, so "first" spans the captured calls)
    assert gateway.captured and gateway.captured[0]["stage"] == "paper_card"
    all_field_payloads = [entry["payload"] for entry in gateway.captured if entry["stage"] == "paper_card"]
    assert any(
        payload_item["template"]["fields"] and payload_item["template"]["fields"][0]["key"] == "intervention"
        for payload_item in all_field_payloads
    )
    payload = all_field_payloads[0]
    assert payload["template"]["id"] == template["id"]
    assert payload["template"]["version"] == 1
    assert payload["template"]["content_hash"] == content_hash(fields)
    # the dependency-deferred field is requested exactly once its dependency
    # completed, with the dependency's value as context
    followups = [payload_item for payload_item in all_field_payloads if payload_item is not payload]
    for payload_item in followups:
        for field_entry in payload_item["template"]["fields"]:
            if field_entry["key"] == "intervention":
                assert field_entry["depends_on_values"]["sample_data"]

    # card structured fields contain the custom field with real evidence ids
    card = result["card"]
    assert card["template"]["id"] == template["id"]
    intervention = card["template_fields"]["intervention"]
    assert intervention and intervention[0]["evidence_ids"]
    assert all(evidence_id.startswith("EV-") for evidence_id in intervention[0]["evidence_ids"])

    # evidence-less custom fields are stored as not reported, never fabricated
    missing = card["template_fields"]["no_evidence_field"]
    assert missing[0]["statement_type"] == "not_reported"
    assert missing[0]["evidence_ids"] == []


async def test_matrix_without_evidence_custom_cell_is_not_fabricated(client: httpx.Client, live_server, corpus) -> None:
    from app.services.analysis import generate_matrix, generate_paper_card

    project = _project(client, "假网关矩阵项目")
    imported = import_corpus(client, project["id"], [corpus[0], corpus[1]])
    document_ids = [item["document_id"] for item in imported["files"]]
    for document_id in document_ids:
        task = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"}).json()
        assert wait_task(client, task["task_id"])["state"] == "complete"

    template = client.post(
        f"/api/v1/projects/{project['id']}/templates",
        json={"name": "含空字段模板", "fields": [{"key": "intervention", "label": "干预措施"}, {"key": "no_evidence_field", "label": "未报告字段"}]},
    ).json()

    gateway = _FakeGateway()
    db = live_server["app"].state.db
    for document_id in document_ids:
        await generate_paper_card(db, gateway, project_id=project["id"], document_id=document_id, template_id=template["id"])
    result = await generate_matrix(
        db, gateway, project_id=project["id"], document_ids=document_ids, template_id=template["id"]
    )
    assert result["status"] == "complete", result

    matrix = client.get(f"/api/v1/matrices/{result['matrix_id']}").json()
    assert matrix["template_id"] == template["id"]
    assert matrix["template_version"] == 1
    assert [dimension["key"] for dimension in matrix["dimensions"]] == ["intervention", "no_evidence_field"]

    no_evidence_cells = [cell for cell in matrix["cells"] if cell["dimension_key"] == "no_evidence_field"]
    assert len(no_evidence_cells) == 2
    for cell in no_evidence_cells:
        # "reported" without evidence is downgraded, never stored with fabricated links
        assert cell["stance"] == "insufficient_evidence", cell
        assert cell["evidence_count"] == 0
        assert cell["evidence_ids"] == []


# ---------------------------------------------------------------------------
# integration: custom template drives the six-paper matrix
# ---------------------------------------------------------------------------


def _template_project(client: httpx.Client, corpus) -> dict:
    project = _project(client, "自定义模板六篇项目")
    imported = import_corpus(client, project["id"], corpus)
    document_ids = [item["document_id"] for item in imported["files"]]
    template = client.post(
        f"/api/v1/projects/{project['id']}/templates",
        json={"name": "干预模板", "fields": [INTERVENTION, *({"key": key, "label": key} for key in DEFAULT_KEYS)]},
    ).json()
    task = client.post(
        f"/api/v1/projects/{project['id']}/analyze",
        json={"document_ids": document_ids, "template_id": template["id"], "deadline_seconds": 300},
    ).json()
    finished = wait_task(client, task["task_id"], timeout=240)
    return {
        "project": project,
        "document_ids": document_ids,
        "template": template,
        "task": finished,
        "matrix_id": client.get(f"/api/v1/projects/{project['id']}").json()["matrix"]["id"],
    }


def test_custom_template_drives_six_paper_matrix(client: httpx.Client, corpus) -> None:
    state = _template_project(client, corpus)

    assert state["task"]["state"] == "complete", state["task"]
    matrix = client.get(f"/api/v1/matrices/{state['matrix_id']}").json()
    assert matrix["template_id"] == state["template"]["id"]
    assert matrix["template_version"] == 1
    keys = [dimension["key"] for dimension in matrix["dimensions"]]
    assert keys == ["intervention", *DEFAULT_KEYS]
    assert len(matrix["documents"]) == 6
    assert len(matrix["cells"]) == 6 * 9
    combos = {(cell["document_id"], cell["dimension_key"]) for cell in matrix["cells"]}
    assert len(combos) == 54
    intervention_cells = [cell for cell in matrix["cells"] if cell["dimension_key"] == "intervention"]
    assert len(intervention_cells) == 6
    for cell in intervention_cells:
        if cell["stance"] == "reported":
            assert cell["evidence_count"] >= 1 and cell["text"].strip()

    # paper cards carry the custom field as structured fields
    detail = client.get(f"/api/v1/documents/{state['document_ids'][0]}").json()
    card = detail["card"]
    assert card["template"]["id"] == state["template"]["id"]
    intervention = card["template_fields"]["intervention"]
    assert intervention and intervention[0]["evidence_ids"]
    assert all(evidence_id.startswith("EV-") for evidence_id in intervention[0]["evidence_ids"])


def test_matrix_view_uses_template_snapshot_and_keeps_history(client: httpx.Client, corpus) -> None:
    state = _template_project(client, corpus)
    old_matrix_id = state["matrix_id"]

    # patch: move intervention to the last column and change its label
    fields = [
        *({"key": key, "label": key} for key in DEFAULT_KEYS),
        {**INTERVENTION, "label": "干预方式"},
    ]
    patched = client.patch(f"/api/v1/templates/{state['template']['id']}", json={"fields": fields})
    assert patched.status_code == 200, patched.text
    new_template = patched.json()

    # the OLD matrix keeps its own template snapshot (columns unchanged)
    old_view = client.get(f"/api/v1/matrices/{old_matrix_id}").json()
    assert [dimension["key"] for dimension in old_view["dimensions"]] == ["intervention", *DEFAULT_KEYS]

    task = client.post(
        f"/api/v1/projects/{state['project']['id']}/analyze",
        json={"document_ids": state["document_ids"], "template_id": new_template["id"], "deadline_seconds": 300},
    ).json()
    finished = wait_task(client, task["task_id"], timeout=240)
    assert finished["state"] == "complete", finished

    current = client.get(f"/api/v1/projects/{state['project']['id']}").json()["matrix"]
    assert current["id"] != old_matrix_id
    new_view = client.get(f"/api/v1/matrices/{current['id']}").json()
    assert new_view["template_id"] == new_template["id"]
    assert new_view["template_version"] == 2
    assert [dimension["key"] for dimension in new_view["dimensions"]] == [*DEFAULT_KEYS, "intervention"]
    assert new_view["dimensions"][-1]["label"] == "干预方式"

    # and the historical matrix still renders its own columns after the rerun
    old_view_after = client.get(f"/api/v1/matrices/{old_matrix_id}").json()
    assert [dimension["key"] for dimension in old_view_after["dimensions"]] == ["intervention", *DEFAULT_KEYS]


# ---------------------------------------------------------------------------
# counterexample 3: content-hash validity + partial invalidation
# ---------------------------------------------------------------------------


def test_single_field_change_only_invalidates_affected_column(client: httpx.Client, live_server, corpus) -> None:
    from app.models import Annotation, ModelCall, ParseRun

    state = _template_project(client, corpus)
    project_id = state["project"]["id"]
    db = live_server["app"].state.db

    # a user verifies one cell in an unaffected column and leaves an annotation
    matrix_before = client.get(f"/api/v1/matrices/{state['matrix_id']}").json()
    target = next(cell for cell in matrix_before["cells"] if cell["dimension_key"] == "research_question")
    document_id = target["document_id"]
    verified = client.post(f"/api/v1/matrix-cells/{target['id']}/verify", json={"review_state": "verified", "reason": "人工核验"})
    assert verified.status_code == 200, verified.text
    evidence_detail = client.get(f"/api/v1/evidence/{target['evidence_ids'][0]}").json()
    annotation = client.post(
        f"/api/v1/documents/{document_id}/annotations",
        json={
            "evidence_id": target["evidence_ids"][0],
            "kind": "support",
            "comment": "关键证据已复核",
            "quote": evidence_detail["quote"][:80],
        },
    )
    assert annotation.status_code == 201, annotation.text

    parse_runs_before = _count(db, ParseRun)
    model_calls_before = _count(db, ModelCall)
    annotations_before = _count(db, Annotation)

    # change ONLY the intervention field label
    fields = [INTERVENTION, *({"key": key, "label": key} for key in DEFAULT_KEYS)]
    fields[0] = {**INTERVENTION, "label": "干预方式"}
    patched = client.patch(f"/api/v1/templates/{state['template']['id']}", json={"fields": fields})
    assert patched.status_code == 200, patched.text
    new_template = patched.json()
    assert new_template["version"] == 2

    # saving the template does not consume model quota by itself
    assert _count(db, ModelCall) == model_calls_before

    # rerun the affected part explicitly
    task = client.post(
        f"/api/v1/projects/{project_id}/analyze",
        json={"document_ids": state["document_ids"], "template_id": new_template["id"], "deadline_seconds": 300},
    ).json()
    finished = wait_task(client, task["task_id"], timeout=240)
    assert finished["state"] == "complete", finished

    # PDF is never reparsed
    assert _count(db, ParseRun) == parse_runs_before
    parse_steps = [step for step in finished["steps"] if step["stage"] == "parse"]
    assert parse_steps and all(step["detail"].get("reused") is True for step in parse_steps)
    # cards and matrix were regenerated for the changed template; the grouped
    # pipeline uses several calls per card, so only the direction is exact.
    assert _count(db, ModelCall) > model_calls_before

    current = client.get(f"/api/v1/projects/{project_id}").json()["matrix"]
    after = client.get(f"/api/v1/matrices/{current['id']}").json()

    # the unaffected column keeps its verified state and identical text
    target_after = next(cell for cell in after["cells"] if cell["document_id"] == document_id and cell["dimension_key"] == "research_question")
    assert target_after["review_state"] == "verified", target_after
    assert target_after["text"] == target["text"]

    # the affected column was actually regenerated with the new label
    intervention_cells = [cell for cell in after["cells"] if cell["dimension_key"] == "intervention"]
    assert len(intervention_cells) == 6
    assert all("干预方式" in cell["text"] for cell in intervention_cells if cell["stance"] == "reported")

    # user data untouched
    assert _count(db, Annotation) == annotations_before


def test_identical_template_patch_keeps_validity_and_consumes_no_quota(client: httpx.Client, live_server, corpus) -> None:
    from app.models import ModelCall

    project = _project(client, "同内容补丁项目")
    imported = import_corpus(client, project["id"], corpus[:2])
    document_ids = [item["document_id"] for item in imported["files"]]
    task = client.post(f"/api/v1/projects/{project['id']}/analyze", json={"document_ids": document_ids}).json()
    assert wait_task(client, task["task_id"])["state"] == "complete"

    templates = client.get(f"/api/v1/projects/{project['id']}/templates").json()["items"]
    assert templates, templates
    template = templates[0]
    db = live_server["app"].state.db
    model_calls_before = _count(db, ModelCall)

    # patch with IDENTICAL field content: the version bumps but the content hash must not
    patched = client.patch(f"/api/v1/templates/{template['id']}", json={"fields": template["fields"]})
    assert patched.status_code == 200, patched.text
    body = patched.json()
    assert body["version"] == 2
    assert body["content_hash"] == body["previous_content_hash"]
    assert body["affected"] == {"added": [], "removed": [], "modified": []}
    assert _count(db, ModelCall) == model_calls_before

    # rerun: every stage is reused because the validity key follows the content hash
    rerun = client.post(
        f"/api/v1/projects/{project['id']}/analyze",
        json={"document_ids": document_ids, "template_id": body["id"], "deadline_seconds": 300},
    ).json()
    finished = wait_task(client, rerun["task_id"], timeout=240)
    assert finished["state"] == "complete", finished
    reused_stages = [step for step in finished["steps"] if step["stage"] in ("card", "matrix")]
    assert reused_stages and all(step["detail"].get("reused") is True for step in reused_stages)
    assert _count(db, ModelCall) == model_calls_before


def test_analyze_rejects_template_from_another_project(client: httpx.Client, corpus) -> None:
    first = _project(client, "模板归属甲")
    second = _project(client, "模板归属乙")
    imported = import_corpus(client, second["id"], [corpus[0]])
    template = client.get(f"/api/v1/projects/{first['id']}/templates").json()["items"][0]

    response = client.post(
        f"/api/v1/projects/{second['id']}/analyze",
        json={"document_ids": [imported["files"][0]["document_id"]], "template_id": template["id"]},
    )
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_FAILED"
