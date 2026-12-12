"""Stage C/D integration: six-paper run, matrix, differences, grounded Q&A."""

from __future__ import annotations

import pathlib
import time
from typing import Any

import httpx
import pytest

from tests.conftest import import_corpus, wait_task


def _new_project(client: httpx.Client, name: str) -> dict[str, Any]:
    response = client.post(
        "/api/v1/projects",
        json={
            "name": name,
            "research_direction": "教育技术中的反馈机制与学习效果",
            "research_question": "不同反馈层级如何影响学习效果与迁移？",
            "purpose": "文献综述与研究设计",
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


@pytest.fixture(scope="module")
def reviewed(client: httpx.Client, corpus: list[pathlib.Path]) -> dict[str, Any]:
    project = _new_project(client, "六篇精读集成项目")
    imported = import_corpus(client, project["id"], corpus)
    assert imported["imported"] == 6, imported
    doc_ids = [f["document_id"] for f in imported["files"]]
    response = client.post(
        f"/api/v1/projects/{project['id']}/analyze",
        json={"document_ids": doc_ids, "deadline_seconds": 300},
        headers={"Idempotency-Key": "review-six-papers"},
    )
    assert response.status_code == 202, response.text
    task = wait_task(client, response.json()["task_id"], timeout=240)
    detail = client.get(f"/api/v1/projects/{project['id']}").json()
    return {"project": project, "documents": doc_ids, "task": task, "detail": detail, "imported": imported}


def test_all_six_documents_complete(reviewed: dict[str, Any]) -> None:
    assert reviewed["task"]["state"] == "complete", reviewed["task"]
    steps = reviewed["task"]["steps"]
    assert len([s for s in steps if s["stage"] == "card" and s["state"] == "succeeded"]) == 6
    assert all(s["state"] == "succeeded" for s in steps)


def test_thirty_summary_sentences_with_strict_slots(client: httpx.Client, reviewed: dict[str, Any]) -> None:
    total = 0
    for document_id in reviewed["documents"]:
        detail = client.get(f"/api/v1/documents/{document_id}").json()
        summary = detail["summary"]
        assert len(summary) == 5, (detail["paper_no"], summary)
        assert [s["slot"] for s in summary] == ["problem", "method", "data", "result", "conclusion_limit"]
        card = detail["card"]
        assert card["document_id"] == document_id
        assert len(card["summary_sentences"]) == 5
        total += len(summary)
    assert total == 30


def test_matrix_is_complete_6x8_with_two_sided_differences(client: httpx.Client, reviewed: dict[str, Any]) -> None:
    matrix_ref = reviewed["detail"]["matrix"]
    assert matrix_ref is not None
    matrix = client.get(f"/api/v1/matrices/{matrix_ref['id']}").json()
    assert matrix["status"] == "complete", matrix["status"]
    assert len(matrix["documents"]) == 6
    dims = [d["key"] for d in matrix["dimensions"]]
    assert dims == [
        "research_question",
        "core_claim",
        "theory_method",
        "sample_data",
        "key_evidence",
        "main_conclusion",
        "applicability",
        "limitation",
    ]
    assert len(matrix["cells"]) == 48
    combos = {(c["document_id"], c["dimension_key"]) for c in matrix["cells"]}
    assert len(combos) == 48
    for cell in matrix["cells"]:
        assert cell["stance"] in {"reported", "not_reported", "insufficient_evidence"}
        if cell["stance"] == "reported":
            assert cell["text"].strip()

    groups = matrix["difference_groups"]
    assert len(groups) >= 2
    for group in groups:
        assert group["relation"] in {"genuine_difference", "conflict", "complementary", "consistent"}
        assert len(group["sides"]) == 2, group
        left, right = group["sides"]
        assert left["document_id"] != right["document_id"]
        for side in (left, right):
            assert side["evidence_ids"], side
            for evidence_id in side["evidence_ids"]:
                assert evidence_id.startswith("EV-")


def test_evidence_detail_maps_page_and_quote(client: httpx.Client, reviewed: dict[str, Any]) -> None:
    listing = client.get(f"/api/v1/evidence?project_id={reviewed['project']['id']}&document_id={reviewed['documents'][1]}&limit=5").json()
    assert listing["results"]
    item = listing["results"][0]
    detail = client.get(f"/api/v1/evidence/{item['evidence_id']}").json()
    assert detail["document_id"] == reviewed["documents"][1]
    assert detail["page_index"] == item["page_index"]
    assert detail["page_number"] == item["page_index"] + 1
    assert detail["quote"].strip()
    assert all(0.0 <= v <= 1.0 for v in detail["bbox"])

    page = client.get(f"/api/v1/documents/{detail['document_id']}/pages/{detail['page_index']}").json()
    assert any(block["text"].strip() == detail["quote"].strip() for block in page["blocks"])


def _ask(client: httpx.Client, project_id: str, question: str, scope: dict[str, Any] | None = None) -> dict[str, Any]:
    conversation = client.post("/api/v1/conversations", json={"global": True, "project_id": project_id}).json()
    turn = client.post(
        f"/api/v1/conversations/{conversation['id']}/turns",
        json={"question": question, "project_id": project_id, "scope": scope or {}},
    )
    assert turn.status_code == 202, turn.text
    deadline = time.time() + 60
    while time.time() < deadline:
        messages = client.get(f"/api/v1/conversations/{conversation['id']}/messages?limit=300").json()["items"]
        for message in reversed(messages):
            if message["run_id"] == turn.json()["run_id"] and message["role"] == "assistant" and message["status"] in ("complete", "failed", "cancelled"):
                return message
        time.sleep(0.15)
    raise AssertionError("assistant message did not complete")


def test_detail_question_locates_correct_paper(client: httpx.Client, reviewed: dict[str, Any]) -> None:
    message = _ask(client, reviewed["project"]["id"], "P2 的样本量是多少？")
    content = message["content"]
    assert message["status"] == "complete", content
    assert "96" in content["text"], content["text"]
    assert content["used_document_ids"] == [reviewed["documents"][1]]
    assert content["used_paper_nos"] == ["P2"]
    citations = [block for block in content["blocks"] if block["type"] == "citation"]
    assert citations
    for block in citations:
        for evidence_id in block["evidence_ids"]:
            detail = client.get(f"/api/v1/evidence/{evidence_id}").json()
            assert detail["document_id"] == reviewed["documents"][1]
            assert detail["page_index"] >= 0


def test_question_scope_isolation(client: httpx.Client, reviewed: dict[str, Any], corpus: list[pathlib.Path]) -> None:
    other = _new_project(client, "范围隔离项目")
    imported = import_corpus(client, other["id"], [corpus[2]])
    other_doc = imported["files"][0]["document_id"]
    message = _ask(client, other["id"], "P2 的样本量是多少？", scope={"document_ids": [other_doc]})
    content = message["content"]
    # P2 does not exist in this project; the answer must not import another project's paper.
    assert set(content["used_document_ids"]) <= {other_doc}
    assert "96" not in content["text"]


def test_cross_project_evidence_rejected(client: httpx.Client, reviewed: dict[str, Any], corpus: list[pathlib.Path]) -> None:
    # Attempt to use another project's document in a turn scope.
    from app.security import read_handshake  # noqa: F401  (documents the auth path)

    other = _new_project(client, "跨项目非法引用")
    imported = import_corpus(client, other["id"], [corpus[3]])
    other_doc = imported["files"][0]["document_id"]
    message = _ask(client, reviewed["project"]["id"], "请解释反馈层级", scope={"document_ids": [other_doc]})
    content = message["content"]
    assert content["used_document_ids"] in ([], [other_doc]) or other_doc not in content.get("used_document_ids", [])
    assert other_doc not in content["used_document_ids"]


async def test_model_cannot_inject_quote_or_page(
    client: httpx.Client, live_server, reviewed: dict[str, Any]
) -> None:
    from app.errors import CoScienceError

    message = _ask(client, reviewed["project"]["id"], "P4 的延迟迁移结果如何？", scope={"fault": "fake_quote"})
    content = message["content"]
    assert message["status"] == "failed", content
    assert content["answer_status"] == "failed"
    assert "模型编造的引文" not in content["text"]
    for block in content["blocks"]:
        assert block.get("page") is None
        assert block.get("quote") is None
    assert any(
        block.get("type") == "error" and block.get("code") == "MODEL_SCHEMA_VIOLATION"
        for block in content["blocks"]
    ), content

    # The new contract keeps model-authored quote/page fields out of the answer
    # by rejecting them at L2; the violations must name both fields.
    gateway = live_server["app"].state.gateway
    with pytest.raises(CoScienceError) as caught:
        await gateway.run_agent(
            "chat",
            {
                "question": "P4 的延迟迁移结果如何？",
                "evidence": [
                    {
                        "alias": "E1",
                        "document_id": reviewed["documents"][3],
                        "text": "结果显示延迟迁移效果有所衰减。",
                    }
                ],
            },
            alias_map={"E1": "EV-contract-fake-quote"},
            project_id=reviewed["project"]["id"],
            stream=True,
            fault="fake_quote",
        )
    assert caught.value.code == "MODEL_SCHEMA_VIOLATION"
    rejected = {
        field
        for violation in caught.value.detail.get("violations", [])
        for field in violation.get("fields", [])
    }
    assert {"quote", "page"} <= rejected, caught.value.detail


def test_understanding_diagnosis_finds_real_omission(client: httpx.Client, reviewed: dict[str, Any]) -> None:
    conversation = client.post("/api/v1/conversations", json={"global": True, "project_id": reviewed["project"]["id"]}).json()
    turn = client.post(
        f"/api/v1/conversations/{conversation['id']}/turns",
        json={
            "question": "我认为这篇论文只研究了即时反馈，结论是反馈总是有效。",
            "kind": "understanding",
            "project_id": reviewed["project"]["id"],
            "scope": {"document_ids": [reviewed["documents"][1]], "query": "反馈层级 局限 边界"},
        },
    )
    assert turn.status_code == 202, turn.text
    deadline = time.time() + 60
    message = None
    while time.time() < deadline:
        messages = client.get(f"/api/v1/conversations/{conversation['id']}/messages?limit=300").json()["items"]
        for item in reversed(messages):
            if item["run_id"] == turn.json()["run_id"] and item["role"] == "assistant" and item["status"] in ("complete", "failed"):
                message = item
                break
        if message:
            break
        time.sleep(0.15)
    assert message is not None and message["status"] == "complete", message
    content = message["content"]
    assert content["omissions"], content
    for omission in content["omissions"]:
        assert omission["evidence_ids"]
        detail = client.get(f"/api/v1/evidence/{omission['evidence_ids'][0]}").json()
        assert detail["document_id"] == reviewed["documents"][1]


def test_perfect_understanding_does_not_fabricate_omissions(client: httpx.Client, reviewed: dict[str, Any]) -> None:
    document_id = reviewed["documents"][1]
    evidence = client.get(f"/api/v1/evidence?project_id={reviewed['project']['id']}&document_id={document_id}&limit=12").json()["results"]
    assert evidence
    answer = "我的理解是：" + "；".join(item["quote"][:40] for item in evidence)

    conversation = client.post("/api/v1/conversations", json={"global": True, "project_id": reviewed["project"]["id"]}).json()
    turn = client.post(
        f"/api/v1/conversations/{conversation['id']}/turns",
        json={
            "question": answer,
            "kind": "understanding",
            "project_id": reviewed["project"]["id"],
            "scope": {"document_ids": [document_id], "query": "反馈 方法 数据 结果 局限"},
        },
    )
    assert turn.status_code == 202, turn.text
    deadline = time.time() + 60
    message = None
    while time.time() < deadline:
        messages = client.get(f"/api/v1/conversations/{conversation['id']}/messages?limit=300").json()["items"]
        for item in reversed(messages):
            if item["run_id"] == turn.json()["run_id"] and item["role"] == "assistant" and item["status"] in ("complete", "failed"):
                message = item
                break
        if message:
            break
        time.sleep(0.15)
    assert message is not None and message["status"] == "complete", message
    content = message["content"]
    assert content["omissions"] == [], content
    assert "没有发现可核验的真实遗漏" in content["text"]
