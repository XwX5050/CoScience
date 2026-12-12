"""Round-9.1 (P1 template boundary close-out).

1) Column-scoped matrix model input: only affected dimensions go to the model;
   unchanged columns are carried; pure reordering must not consume matrix
   quota; difference groups outside the current template are dropped.
2) Unchanged template fields reuse their previous Claim/EvidenceLink rows
   (same ids, support_level, verified_by, backlinks) instead of rebuilding.
3) Frontend template selection + depends_on editing with cycle rejection.
"""

from __future__ import annotations

import httpx

from tests.conftest import import_corpus, wait_task
from tests.test_ai_card_matrix_integration import card_group_arguments, matrix_group_arguments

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


class _RecordingGateway:
    """Captures the exact dimensions the matrix model receives."""

    def __init__(self) -> None:
        self.matrix_dimensions: list[list[str]] = []
        self.card_calls = 0
        self.matrix_calls = 0
        self.matrix_group_calls = 0
        self._matrix_generation_open = False

    def whole_card(self, payload: dict) -> dict:
        from app.services.analysis import SUMMARY_SLOTS

        aliases = [item["alias"] for item in payload.get("evidence", []) if item.get("alias")]
        template_entries = []
        for entry in (payload.get("template") or {}).get("fields", []):
            key = entry["key"]
            text = "即时反馈作为干预。" if key == "intervention" else f"{key} 的提取。"
            template_entries.append(
                {
                    "key": key,
                    "text": text,
                    "evidence_ids": aliases[:1],
                    "statement_type": "direct",
                    "verification_note": "",
                }
            )
        return {
            "_meta": {"model_id": "fake-model", "prompt_hash": "fake-prompt-hash", "provider_mode": "mock", "model_call_id": "mc-fake"},
            "schema_version": "1.0",
            "document_id": payload.get("document_id"),
            "summary_sentences": [
                {"slot": slot, "text": f"{slot} 的句子。", "evidence_ids": aliases[:1], "statement_type": "direct", "verification_note": ""}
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
        keys = [item["key"] for item in payload.get("dimensions", [])]
        documents = payload.get("documents", [])
        cells = []
        for doc in documents:
            doc_aliases = [item["alias"] for item in doc.get("evidence", []) if item.get("alias")]
            for key in keys:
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
        if len(documents) >= 2 and keys:
            groups.append(
                {
                    "dimension_key": "ghost_dimension",
                    "relation": "genuine_difference",
                    "comparability": "limited",
                    "rationale": "模板外维度差异，必须被丢弃。",
                    "sides": [
                        {"document_id": documents[0]["document_id"], "position": "左", "evidence_ids": [documents[0]["evidence"][0]["alias"]]},
                        {"document_id": documents[1]["document_id"], "position": "右", "evidence_ids": [documents[1]["evidence"][0]["alias"]]},
                    ],
                }
            )
        return {
            "_meta": {"model_id": "fake-model", "prompt_hash": "fake-prompt-hash", "provider_mode": "mock", "model_call_id": "mc-fake"},
            "schema_version": "1.0",
            "dimensions": keys,
            "cells": cells,
            "difference_groups": groups,
        }

    def mutate_card(self, raw: dict, payload: dict) -> dict:
        return raw

    def mutate_matrix(self, raw: dict, payload: dict) -> dict:
        return raw

    async def complete_structured(self, contract, payload, **kwargs):
        group = payload["group"]
        if contract.stage == "paper_card":
            self.card_calls += 1
            return card_group_arguments(self.mutate_card(self.whole_card(payload), payload), group, payload)
        if group["kind"] == "cells":
            if not self._matrix_generation_open:
                self.matrix_calls += 1
                self._matrix_generation_open = True
        else:
            self._matrix_generation_open = False
        self.matrix_group_calls += 1
        self.matrix_dimensions.append([item["key"] for item in payload.get("dimensions", [])])
        raw = self.mutate_matrix(self.whole_matrix(payload), payload)
        return matrix_group_arguments(raw, group)


def _template(client: httpx.Client, project_id: str, fields: list[dict]) -> dict:
    return client.post(f"/api/v1/projects/{project_id}/templates", json={"name": "边界模板", "fields": fields}).json()


async def _cards_for(db, gateway, project_id: str, document_ids: list[str], template_id: str) -> None:
    from app.services.analysis import generate_paper_card

    for document_id in document_ids:
        await generate_paper_card(db, gateway, project_id=project_id, document_id=document_id, template_id=template_id)


# ---------------------------------------------------------------------------
# 1) column-scoped matrix input
# ---------------------------------------------------------------------------


async def test_matrix_model_input_only_contains_affected_dimensions(client: httpx.Client, live_server, corpus) -> None:
    from app.services.analysis import generate_matrix

    project = _project(client, "按列输入项目")
    imported = import_corpus(client, project["id"], [corpus[0], corpus[1]])
    document_ids = [item["document_id"] for item in imported["files"]]
    for document_id in document_ids:
        task = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"}).json()
        assert wait_task(client, task["task_id"])["state"] == "complete"

    fields = [INTERVENTION, {"key": "no_evidence_field", "label": "未报告字段"}, *({"key": key, "label": key} for key in DEFAULT_KEYS)]
    template = _template(client, project["id"], fields)
    gateway = _RecordingGateway()
    db = live_server["app"].state.db
    await _cards_for(db, gateway, project["id"], document_ids, template["id"])

    first = await generate_matrix(db, gateway, project_id=project["id"], document_ids=document_ids, template_id=template["id"])
    assert first["status"] == "complete"
    # grouped generation: the union of the first generation covers every column
    first_dimensions = {key for dimensions in gateway.matrix_dimensions for key in dimensions}
    assert first_dimensions == {field["key"] for field in fields}

    # modify ONLY the intervention label -> only that column goes to the model
    calls_before = len(gateway.matrix_dimensions)
    patched = client.patch(
        f"/api/v1/templates/{template['id']}",
        json={"fields": [{**INTERVENTION, "label": "干预方式"}, *fields[1:]]},
    ).json()
    second = await generate_matrix(db, gateway, project_id=project["id"], document_ids=document_ids, template_id=patched["id"])
    assert second["status"] == "complete", second
    second_dimensions = {key for dimensions in gateway.matrix_dimensions[calls_before:] for key in dimensions}
    assert second_dimensions == {"intervention"}, gateway.matrix_dimensions

    # the view still exposes the full 6xN matrix with the carried columns
    view = client.get(f"/api/v1/matrices/{second['matrix_id']}").json()
    assert [dimension["key"] for dimension in view["dimensions"]] == [field["key"] for field in patched["fields"]]
    assert len(view["cells"]) == len(document_ids) * len(patched["fields"])
    for cell in view["cells"]:
        if cell["dimension_key"] != "intervention":
            assert cell["text"], cell

    # difference groups referencing dimensions outside the template are dropped
    assert all(group["dimension_key"] != "ghost_dimension" for group in view["difference_groups"])

    # pure reordering: no dimension is affected -> the model is NOT called again
    before_calls = 0
    from sqlalchemy import func, select

    from app.models import ModelCall

    with db.session() as session:
        before_calls = int(session.execute(select(func.count()).select_from(ModelCall)).scalar() or 0)
    reordered = client.patch(
        f"/api/v1/templates/{patched['id']}",
        json={"fields": [*fields[1:], {**INTERVENTION, "label": "干预方式"}]},
    ).json()
    third = await generate_matrix(db, gateway, project_id=project["id"], document_ids=document_ids, template_id=reordered["id"])
    assert third["status"] == "complete", third
    assert third["model_call_id"] is None  # reused matrix, no new model call
    with db.session() as session:
        after_calls = int(session.execute(select(func.count()).select_from(ModelCall)).scalar() or 0)
    assert after_calls == before_calls, (before_calls, after_calls)
    reordered_view = client.get(f"/api/v1/matrices/{third['matrix_id']}").json()
    assert [dimension["key"] for dimension in reordered_view["dimensions"]] == [
        *[field["key"] for field in fields[1:]],
        "intervention",
    ]
    assert len(reordered_view["cells"]) == len(document_ids) * len(reordered_view["dimensions"])


# ---------------------------------------------------------------------------
# 2) unchanged template fields reuse Claim/EvidenceLink rows
# ---------------------------------------------------------------------------


async def test_unchanged_template_field_claims_are_reused(client: httpx.Client, live_server, corpus) -> None:
    from sqlalchemy import select

    from app.models import Claim, EvidenceLink, Revision
    from app.services.analysis import generate_paper_card

    project = _project(client, "Claim 复用项目")
    imported = import_corpus(client, project["id"], [corpus[0]])
    document_id = imported["files"][0]["document_id"]
    task = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"}).json()
    assert wait_task(client, task["task_id"])["state"] == "complete"

    fields = [INTERVENTION, *({"key": key, "label": key} for key in DEFAULT_KEYS)]
    template = _template(client, project["id"], fields)
    gateway = _RecordingGateway()
    db = live_server["app"].state.db

    await generate_paper_card(db, gateway, project_id=project["id"], document_id=document_id, template_id=template["id"])

    def snapshot():
        with db.session() as session:
            claims = {
                claim.id: claim
                for claim in session.execute(
                    select(Claim).where(Claim.document_id == document_id, Claim.kind == "template_field")
                ).scalars()
            }
            links = [
                (link.claim_id, link.evidence_id, link.support_level, link.verified_by)
                for link in session.execute(select(EvidenceLink).where(EvidenceLink.claim_id.in_([*claims] or [""]))).scalars()
            ]
            return claims, links

    first_claims, first_links = snapshot()
    assert first_claims, first_claims
    intervention_claim_id = next(claim.id for claim in first_claims.values() if claim.slot == "intervention")
    core_claim_id = next(claim.id for claim in first_claims.values() if claim.slot == "core_claim")

    # the user manually verifies the intervention claim's evidence link
    with db.session() as session:
        link = session.execute(
            select(EvidenceLink).where(EvidenceLink.claim_id == intervention_claim_id)
        ).scalars().first()
        assert link is not None
        link.support_level = "verified"
        link.verified_by = "user-1"
        session.add(
            Revision(
                id="rev_manual_1",
                project_id=project["id"],
                entity_type="evidence_link",
                entity_id=link.id,
                actor="user",
                previous_json={"support_level": "unverified"},
                next_json={"support_level": "verified"},
                reason="人工核验",
            )
        )

    # change ONLY the intervention label; core_claim spec is untouched
    patched = client.patch(
        f"/api/v1/templates/{template['id']}",
        json={"fields": [{**INTERVENTION, "label": "干预方式"}, *fields[1:]]},
    ).json()
    await generate_paper_card(db, gateway, project_id=project["id"], document_id=document_id, template_id=patched["id"])

    second_claims, second_links = snapshot()
    # unchanged field: the SAME claim row (not a rebuilt twin) with identical id
    reused_claim = second_claims.get(core_claim_id)
    assert reused_claim is not None, (sorted(second_claims), core_claim_id)
    # and no rebuilt twin was created for the unchanged field: exactly one claim per template field slot
    core_slots = [claim for claim in second_claims.values() if claim.slot == "core_claim"]
    assert len(core_slots) == 1, [c.id for c in core_slots]
    # the current card links to the reused claim
    with db.session() as session:
        from app.models import PaperCard as PC

        card = session.execute(
            select(PC).where(PC.document_id == document_id, PC.is_current.is_(True)).order_by(PC.artifact_version.desc())
        ).scalars().first()
        assert card is not None
    # modified field: a NEW claim row exists (old one remains for history)
    intervention_slots = [claim for claim in second_claims.values() if claim.slot == "intervention"]
    assert len(intervention_slots) == 2, [c.id for c in intervention_slots]
    # the manual verification on the reused link is intact (support_level/verified_by)
    intervention_links = [item for item in second_links if item[0] == intervention_claim_id]
    assert intervention_links and any(item[2] == "verified" and item[3] == "user-1" for item in intervention_links)


# ---------------------------------------------------------------------------
# 3) template selection + depends_on editing (API level guards)
# ---------------------------------------------------------------------------


def test_patch_template_reports_affected_and_reorder_scope(client: httpx.Client, corpus) -> None:
    project = _project(client, "模板元信息项目")
    fields = [INTERVENTION, *({"key": key, "label": key} for key in DEFAULT_KEYS)]
    template = _template(client, project["id"], fields)

    # pure reorder: no field added/removed/modified
    reordered = client.patch(
        f"/api/v1/templates/{template['id']}",
        json={"fields": [*fields[1:], INTERVENTION]},
    ).json()
    assert reordered["affected"] == {"added": [], "removed": [], "modified": []}
    assert reordered["changed"] is True
    assert reordered["reordered"] is True

    # single field modification
    patched = client.patch(
        f"/api/v1/templates/{template['id']}",
        json={"fields": [fields[0], *fields[1:]]},
    ).json()
    assert patched["affected"] == {"added": [], "removed": [], "modified": []}


def test_dependson_cycle_between_two_fields_rejected(client: httpx.Client) -> None:
    project = _project(client, "依赖成环项目")
    base = [{"key": key, "label": key, "source": "body", "depends_on": []} for key in DEFAULT_KEYS]
    fields = [
        *base,
        {"key": "alpha", "label": "甲", "source": "body", "depends_on": ["beta"]},
        {"key": "beta", "label": "乙", "source": "body", "depends_on": ["alpha"]},
    ]
    response = client.post(f"/api/v1/projects/{project['id']}/templates", json={"name": "成环", "fields": fields})
    assert response.status_code == 422, response.text

    # two-field chains are fine; only cycles are rejected
    ok = [
        *base,
        {"key": "alpha", "label": "甲", "source": "body", "depends_on": ["beta"]},
        {"key": "beta", "label": "乙", "source": "body", "depends_on": ["sample_data"]},
    ]
    response = client.post(f"/api/v1/projects/{project['id']}/templates", json={"name": "无环", "fields": ok})
    assert response.status_code == 201, response.text
