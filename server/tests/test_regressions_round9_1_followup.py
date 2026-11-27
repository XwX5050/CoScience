from __future__ import annotations

import httpx
from sqlalchemy import select

from app.models import Claim, EvidenceLink, PaperCard
from app.services.analysis import generate_matrix, generate_paper_card
from tests.conftest import import_corpus, wait_task
from tests.test_regressions_round9_1 import INTERVENTION, _project, _RecordingGateway, _template


class _DifferenceGateway(_RecordingGateway):
    async def complete_json(self, *, stage, payload, alias_map, project_id, **kwargs):
        raw = await super().complete_json(stage=stage, payload=payload, alias_map=alias_map, project_id=project_id, **kwargs)
        if stage == "paper_card":
            raw["template_fields"] = []
        if stage == "matrix":
            documents = payload["documents"]
            raw["difference_groups"] = [
                {
                    "dimension_key": "core_claim",
                    "relation": "genuine_difference",
                    "comparability": "comparable",
                    "rationale": "两篇论文对核心结论的适用范围不同。",
                    "sides": [
                        {
                            "document_id": document["document_id"],
                            "position": f"论文 {document['paper_no']} 的立场",
                            "evidence_ids": [document["evidence"][0]["alias"]],
                        }
                        for document in documents
                    ],
                }
            ]
        return raw


class _CardGateway(_RecordingGateway):
    async def complete_json(self, *, stage, payload, alias_map, project_id, **kwargs):
        raw = await super().complete_json(stage=stage, payload=payload, alias_map=alias_map, project_id=project_id, **kwargs)
        if stage == "paper_card":
            evidence_id = payload["evidence"][0]["alias"]
            raw["template_fields"] = [
                {
                    "key": key,
                    "text": f"{key} 的原始提取结果。",
                    "evidence_ids": [evidence_id],
                    "statement_type": "direct",
                }
                for key in payload["template"]["affected_fields"]
            ]
        return raw


def _parsed_documents(client: httpx.Client, project_id: str, corpus, count: int) -> list[str]:
    imported = import_corpus(client, project_id, corpus[:count])
    document_ids = [item["document_id"] for item in imported["files"]]
    for document_id in document_ids:
        task = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"}).json()
        assert wait_task(client, task["task_id"])["state"] == "complete"
    return document_ids


async def test_pure_template_reorder_preserves_difference_sides_and_evidence(client: httpx.Client, live_server, corpus) -> None:
    project = _project(client, "纯排序保留差异项目")
    document_ids = _parsed_documents(client, project["id"], corpus, 2)
    fields = [{"key": "core_claim", "label": "核心论点"}, {"key": "limitation", "label": "研究局限"}]
    template = _template(client, project["id"], fields)
    gateway = _DifferenceGateway()
    db = live_server["app"].state.db
    for document_id in document_ids:
        await generate_paper_card(db, gateway, project_id=project["id"], document_id=document_id, template_id=template["id"])

    first = await generate_matrix(db, gateway, project_id=project["id"], document_ids=document_ids, template_id=template["id"])
    original = client.get(f"/api/v1/matrices/{first['matrix_id']}").json()["difference_groups"]
    assert len(original) == 1
    assert len(original[0]["sides"]) == 2
    assert all(side["evidence_ids"] for side in original[0]["sides"])

    reordered = client.patch(f"/api/v1/templates/{template['id']}", json={"fields": list(reversed(fields))}).json()
    second = await generate_matrix(db, gateway, project_id=project["id"], document_ids=document_ids, template_id=reordered["id"])
    assert gateway.matrix_calls == 1
    current = client.get(f"/api/v1/matrices/{second['matrix_id']}").json()["difference_groups"]
    assert current == [
        {
            **original[0],
            "id": current[0]["id"] if current else None,
            "sides": original[0]["sides"],
        }
    ]


async def test_reused_claim_keeps_provenance_and_manual_verification_across_versions(client: httpx.Client, live_server, corpus) -> None:
    project = _project(client, "复用Claim保持溯源项目")
    document_id = _parsed_documents(client, project["id"], corpus, 1)[0]
    fields = [
        {"key": "sample_data", "label": "样本与数据", "source": "body", "depends_on": []},
        INTERVENTION,
        {"key": "core_claim", "label": "核心论点", "source": "body", "depends_on": []},
    ]
    template = _template(client, project["id"], fields)
    gateway = _CardGateway()
    db = live_server["app"].state.db
    await generate_paper_card(
        db, gateway, project_id=project["id"], document_id=document_id, template_id=template["id"], run_id="run-original"
    )
    with db.session() as session:
        original = session.execute(
            select(Claim).where(Claim.document_id == document_id, Claim.kind == "template_field", Claim.slot == "core_claim")
        ).scalar_one()
        original_id = original.id
        original_artifact_id = original.artifact_id
        original_run_id = original.run_id
        original_text = original.text
        link = session.execute(select(EvidenceLink).where(EvidenceLink.claim_id == original_id)).scalar_one()
        link.support_level = "verified"
        link.verified_by = "user-1"
        original_link = (link.id, link.evidence_id, link.relation, link.origin)

    previous = template
    for version in (2, 3):
        patched = client.patch(
            f"/api/v1/templates/{previous['id']}",
            json={"fields": [fields[0], {**INTERVENTION, "label": f"干预方式v{version}"}, fields[2]]},
        ).json()
        result = await generate_paper_card(
            db,
            gateway,
            project_id=project["id"],
            document_id=document_id,
            template_id=patched["id"],
            run_id=f"run-v{version}",
        )
        assert result["card"]["template"]["reused_claim_ids"]["core_claim"] == original_id
        with db.session() as session:
            claims = list(
                session.execute(
                    select(Claim).where(Claim.document_id == document_id, Claim.kind == "template_field", Claim.slot == "core_claim")
                ).scalars()
            )
            assert len(claims) == 1
            reused = claims[0]
            assert (reused.id, reused.artifact_id, reused.run_id, reused.text) == (
                original_id,
                original_artifact_id,
                original_run_id,
                original_text,
            )
            link = session.execute(select(EvidenceLink).where(EvidenceLink.claim_id == original_id)).scalar_one()
            assert (link.id, link.evidence_id, link.relation, link.origin) == original_link
            assert (link.support_level, link.verified_by) == ("verified", "user-1")
        previous = patched


async def test_card_persists_claim_ids_for_new_template_fields(client: httpx.Client, live_server, corpus) -> None:
    project = _project(client, "新字段Claim映射落盘项目")
    document_id = _parsed_documents(client, project["id"], corpus, 1)[0]
    fields = [
        {"key": "sample_data", "label": "样本与数据", "source": "body", "depends_on": []},
        INTERVENTION,
        {"key": "core_claim", "label": "核心论点", "source": "body", "depends_on": []},
    ]
    template = _template(client, project["id"], fields)
    gateway = _CardGateway()
    db = live_server["app"].state.db
    await generate_paper_card(db, gateway, project_id=project["id"], document_id=document_id, template_id=template["id"])

    with db.session() as session:
        card = session.execute(select(PaperCard).where(PaperCard.document_id == document_id, PaperCard.is_current.is_(True))).scalar_one()
        claim_ids = card.fields_json["template"]["reused_claim_ids"]
        assert set(claim_ids) == {field["key"] for field in fields}
        for key, claim_id in claim_ids.items():
            claim = session.get(Claim, claim_id)
            assert claim is not None
            assert (claim.artifact_id, claim.slot) == (card.id, key)
