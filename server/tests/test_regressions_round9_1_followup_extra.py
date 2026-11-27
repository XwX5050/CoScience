"""Extra coverage requested by the R9.1 review: a partial dimension rerun must
keep difference groups of unchanged dimensions instead of dropping them."""

from __future__ import annotations

import httpx

from app.services.analysis import generate_matrix, generate_paper_card
from tests.conftest import import_corpus, wait_task
from tests.test_regressions_round9_1 import _project, _RecordingGateway, _template


class _PerDimensionDifferenceGateway(_RecordingGateway):
    """Emits one genuine difference group per requested dimension (like a model
    that only reasons about the dimensions it was asked for)."""

    async def complete_json(self, *, stage, payload, alias_map, project_id, **kwargs):
        raw = await super().complete_json(stage=stage, payload=payload, alias_map=alias_map, project_id=project_id, **kwargs)
        if stage != "matrix":
            return raw
        groups = []
        for dimension in payload.get("dimensions", []):
            sides = [
                {
                    "document_id": document["document_id"],
                    "position": f"{document['paper_no']} 在 {dimension['key']} 的立场",
                    "evidence_ids": [document["evidence"][0]["alias"]],
                }
                for document in payload["documents"]
            ]
            groups.append(
                {
                    "dimension_key": dimension["key"],
                    "relation": "genuine_difference",
                    "comparability": "comparable",
                    "rationale": f"{dimension['label']} 的两篇立场不同。",
                    "sides": sides,
                }
            )
        raw["difference_groups"] = groups
        return raw


async def test_partial_dimension_rerun_keeps_unchanged_difference_groups(client: httpx.Client, live_server, corpus) -> None:
    project = _project(client, "局部重跑差异保留")
    imported = import_corpus(client, project["id"], corpus[:2])
    document_ids = [item["document_id"] for item in imported["files"]]
    for document_id in document_ids:
        task = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"}).json()
        assert wait_task(client, task["task_id"])["state"] == "complete"

    fields = [
        {"key": "core_claim", "label": "核心论点", "source": "body", "depends_on": []},
        {"key": "limitation", "label": "研究局限", "source": "body", "depends_on": []},
        {"key": "intervention", "label": "干预措施", "source": "body", "depends_on": []},
    ]
    template = _template(client, project["id"], fields)
    gateway = _PerDimensionDifferenceGateway()
    db = live_server["app"].state.db
    for document_id in document_ids:
        await generate_paper_card(db, gateway, project_id=project["id"], document_id=document_id, template_id=template["id"])

    first = await generate_matrix(db, gateway, project_id=project["id"], document_ids=document_ids, template_id=template["id"])
    original = client.get(f"/api/v1/matrices/{first['matrix_id']}").json()["difference_groups"]
    assert {group["dimension_key"] for group in original} == {"core_claim", "limitation", "intervention"}
    carried_before = {
        group["dimension_key"]: group for group in original if group["dimension_key"] in {"core_claim", "limitation"}
    }

    # change ONLY intervention -> the model is asked for that column only
    patched = client.patch(
        f"/api/v1/templates/{template['id']}",
        json={"fields": [fields[0], fields[1], {**fields[2], "label": "干预方式"}]},
    ).json()
    second = await generate_matrix(db, gateway, project_id=project["id"], document_ids=document_ids, template_id=patched["id"])
    assert gateway.matrix_calls == 2
    assert gateway.matrix_dimensions[-1] == ["intervention"]

    current = client.get(f"/api/v1/matrices/{second['matrix_id']}").json()["difference_groups"]
    by_dimension = {group["dimension_key"]: group for group in current}
    assert set(by_dimension) == {"core_claim", "limitation", "intervention"}, current
    for key in ("core_claim", "limitation"):
        assert len(by_dimension[key]["sides"]) == 2, by_dimension[key]
        assert by_dimension[key]["relation"] == carried_before[key]["relation"]
        assert by_dimension[key]["comparability"] == carried_before[key]["comparability"]
        assert by_dimension[key]["rationale"] == carried_before[key]["rationale"]
        assert by_dimension[key]["sides"] == carried_before[key]["sides"]
        assert all(side["evidence_ids"] for side in by_dimension[key]["sides"])
