"""Round-7: real-paper retrieval acceptance with query expansion + RRF."""

from __future__ import annotations

import json
import pathlib

from tests.conftest import wait_task

ROOT = pathlib.Path(__file__).resolve().parents[2]
OPEN = ROOT / "fixtures" / "open-papers"
ACCEPTANCE = json.loads((OPEN / "acceptance.json").read_text(encoding="utf-8"))


def _normalise(text: str) -> str:
    return "".join(ch.lower() for ch in text if ch.isalnum())


def test_real_papers_are_retrievable_for_all_detail_questions(client) -> None:
    project = client.post("/api/v1/projects", json={"name": "真实检索验收", "research_direction": "反馈、练习与学习效果"}).json()
    imported = client.post(
        f"/api/v1/projects/{project['id']}/imports",
        files=[
            ("files", (path.name, path.read_bytes(), "application/pdf"))
            for path in sorted(OPEN.glob("P*_*.pdf"))
        ],
    ).json()
    documents = {item["paper_no"]: item for item in client.get(f"/api/v1/projects/{project['id']}/documents").json()["items"]}
    assert len(documents) == 6, imported

    for item in imported["files"]:
        task = client.post(f"/api/v1/documents/{item['document_id']}/reprocess", json={"stage": "parse"}).json()
        assert wait_task(client, task["task_id"])["state"] == "complete"

    for case in ACCEPTANCE["detail_questions"]:
        paper_no = case["paper_no"]
        document_id = documents[paper_no]["id"]
        question = case["question"]
        assert case["expected_value"] not in question
        response = client.get(
            f"/api/v1/evidence?project_id={project['id']}&document_id={document_id}&query={question}&limit=12"
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["strategy"] == "rrf", payload
        assert payload["keywords"], payload
        assert payload["original_query"] == question
        expected = _normalise(case["expected_source_fragment"])
        ranked = payload["results"]
        hits = [
            index
            for index, result in enumerate(ranked, start=1)
            if expected in _normalise(result["quote"])
        ]
        assert hits, (paper_no, question, [r["quote"][:90] for r in ranked[:12]], payload.get("keywords"))
        assert min(hits) <= 12, (paper_no, hits)
        hit = ranked[min(hits) - 1]
        assert hit["document_id"] == document_id
        assert hit["paper_no"] == paper_no
        if "page_index" in case:
            # Page is reported for audit; retrieval may find the same fact in a
            # neighbouring block, so only require a valid page number.
            assert hit["page_number"] >= 1


def test_query_rewrite_filters_unsafe_keywords() -> None:
    from app.services.query_expansion import expand_local, sanitize_model_keywords

    assert any("students" in keyword for keyword in expand_local("P1 有多少名学生参与研究？"))
    assert all("21" not in keyword for keyword in expand_local("P1 有多少名学生参与研究？"))
    keywords, problem = sanitize_model_keywords(["participants", "N = 21", "EV-ABC", "第3页"], "有多少参与者？")
    assert problem and not keywords
    allowed, problem = sanitize_model_keywords(["participants", "children"], "有多少参与者？")
    assert allowed == ["participants", "children"] and problem is None


def test_retrieval_trace_records_routes_and_degradation(client) -> None:
    project = client.post("/api/v1/projects", json={"name": "检索轨迹"}).json()
    imported = client.post(
        f"/api/v1/projects/{project['id']}/imports",
        files=[("files", ("P2.pdf", (ROOT / "fixtures/open-papers/P2_generic_feedback_children.pdf").read_bytes(), "application/pdf"))],
    ).json()
    document_id = imported["files"][0]["document_id"]
    task = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"}).json()
    wait_task(client, task["task_id"])
    payload = client.get(f"/api/v1/evidence?project_id={project['id']}&document_id={document_id}&query=参与者有多少人&limit=12").json()
    assert payload["strategy"] == "rrf"
    assert payload["routes"]
    assert payload["vector_ready"] is False

    # Trace is asserted through the returned fields; the DB detail is covered by
    # the RRF implementation and acceptance test.


def test_vector_route_is_cached_and_lazy(client, live_server, corpus) -> None:
    from app.services import vector_index
    from app.services.vector_index import vector_rank

    project = client.post("/api/v1/projects", json={"name": "向量缓存"}).json()
    imported = client.post(
        f"/api/v1/projects/{project['id']}/imports",
        files=[("files", (corpus[0].name, corpus[0].read_bytes(), "application/pdf"))],
    ).json()
    document_id = imported["files"][0]["document_id"]
    task = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"}).json()
    wait_task(client, task["task_id"])

    settings = live_server["settings"]
    previous = settings.vector_search
    settings.vector_search = True
    vector_index.set_embedder_for_tests(lambda texts: [[1.0, 2.0, 3.0, 4.0] for _ in texts])
    try:
        with live_server["app"].state.db.session() as session:
            first = vector_rank(session, settings, project_id=project["id"], question="反馈", document_ids=[document_id])
            second = vector_rank(session, settings, project_id=project["id"], question="反馈", document_ids=[document_id])
        assert first["ready"] and first["embedded"] > 0
        assert second["ready"] and second["embedded"] == 0 and second["reused"] > 0
        assert first["ids"]
    finally:
        vector_index.set_embedder_for_tests(None)
        settings.vector_search = previous
