"""Round-8 boundary regressions (user-supplied counterexamples).

1) expand_local must not apply Chinese bigram splitting to English text and
   must keep exact English terms.
2) Numbers already present in the user's question must survive as independent
   retrieval terms; only model-invented numbers stay forbidden.
3) The embedding loader must pass local_files_only=True, must retry once the
   model directory is prepared, and must degrade to keywords when it is missing.
4) vector_rank must leave the async event loop responsive (health endpoint)
   both on the evidence route and inside a chat turn, with a slow embedder.
"""

from __future__ import annotations

import pathlib
import sys
import threading
import time
import types

import httpx

from tests.conftest import import_corpus, wait_task

# ---------------------------------------------------------------------------
# shared helpers
# ---------------------------------------------------------------------------


def _reset_vector_state(module) -> None:
    """Reset loader globals without depending on new module helpers."""
    with module._lock:
        module._model = None
        module._model_error = None
        module._model_error_dir = None
        module._model_error_kind = None
        module._model_error_at = None


def _slow_embedder(seconds: float):
    def embed(texts: list[str]) -> list[list[float]]:
        time.sleep(seconds)
        return [[0.25] * 8 for _ in texts]

    return embed


def _import_parsed_project(client: httpx.Client, corpus) -> dict:
    project = client.post("/api/v1/projects", json={"name": "边界补丁轮", "research_direction": "反馈与学习效果"}).json()
    imported = import_corpus(client, project["id"], [corpus[0]])
    document_id = imported["files"][0]["document_id"]
    task = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"}).json()
    assert wait_task(client, task["task_id"])["state"] == "complete"
    return {"project_id": project["id"], "document_id": document_id}


# ---------------------------------------------------------------------------
# counterexample 1: English must not be bigram split
# ---------------------------------------------------------------------------


def test_expand_local_keeps_english_whole_and_exact() -> None:
    from app.services.query_expansion import expand_local

    keywords = expand_local("those participants")
    assert "those" in keywords, keywords
    assert "participants" in keywords, keywords
    for fragment in ("th", "ho", "os", "se"):
        assert fragment not in keywords, keywords
    # No keyword may be a bigram slice of a longer Latin word from the question.
    slices = {word[index : index + 2] for word in ("those", "participants") for index in range(len(word) - 1)}
    assert not (set(keywords) & slices), (sorted(set(keywords) & slices), keywords)


def test_expand_local_mixed_language_keeps_english_tokens() -> None:
    from app.services.query_expansion import expand_local

    keywords = expand_local("II-deferred 组的 participants 反馈如何？")
    assert "II-deferred" in keywords, keywords
    assert "participants" in keywords, keywords
    assert all(keyword not in {"de", "fe", "ee", "db", "ac", "ce"} for keyword in keywords), keywords


# ---------------------------------------------------------------------------
# counterexample 2: numbers from the question must be kept
# ---------------------------------------------------------------------------


def test_expand_local_preserves_numbers_from_question() -> None:
    from app.services.query_expansion import expand_local

    question = "P1 的 128 名学生和 P2 的 96 名学生有何差异？"
    keywords = expand_local(question)
    assert "128" in keywords, keywords
    assert "96" in keywords, keywords
    # numbers that the question does not contain stay forbidden
    assert all("21" not in keyword for keyword in keywords), keywords


def test_sanitize_model_keywords_still_rejects_new_numbers() -> None:
    from app.services.query_expansion import sanitize_model_keywords

    question = "P1 的 128 名学生和 P2 的 96 名学生有何差异？"
    keywords, problem = sanitize_model_keywords(["128", "96"], question)
    assert problem is None and keywords == ["128", "96"]
    keywords, problem = sanitize_model_keywords(["256"], question)
    assert problem and not keywords


# ---------------------------------------------------------------------------
# counterexample 3: offline embedding loader with retry + keyword fallback
# ---------------------------------------------------------------------------


class _StubTextEmbedding:
    instances: list[_StubTextEmbedding] = []

    def __init__(self, *, model_name: str, cache_dir: str, threads: int | None = None, **kwargs: object) -> None:
        self.init_kwargs = {"model_name": model_name, "cache_dir": cache_dir, **kwargs}
        type(self).instances.append(self)
        if local_files_only := kwargs.get("local_files_only"):
            if local_files_only is not True:
                raise AssertionError("TextEmbedding must be constructed with local_files_only=True")
        else:
            raise AssertionError("TextEmbedding must be constructed with local_files_only=True")
        if not pathlib.Path(cache_dir).exists():
            raise FileNotFoundError(f"model cache not prepared: {cache_dir}")

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [[0.5] * 8 for _ in texts]


def test_embedding_loader_is_offline_and_retries_after_dir_prepared(tmp_path: pathlib.Path, monkeypatch) -> None:
    from app.config import Settings
    from app.services import vector_index

    _reset_vector_state(vector_index)
    _StubTextEmbedding.instances = []
    model_dir = tmp_path / "models"
    settings = Settings(
        data_dir=tmp_path / "data",
        log_dir=tmp_path / "logs",
        mode="mock",
        embedding_model_dir=model_dir,
    )
    monkeypatch.setitem(sys.modules, "fastembed", types.SimpleNamespace(TextEmbedding=_StubTextEmbedding))
    try:
        # 1) directory missing -> clean failure and the loader must not even try
        #    to construct the model (no accidental network/download attempt).
        try:
            vector_index._embed(["q"], settings)
            raise AssertionError("missing model directory must raise")
        except RuntimeError:
            pass
        assert _StubTextEmbedding.instances == []

        # 2) directory still missing -> still a clean failure.
        try:
            vector_index._embed(["q"], settings)
            raise AssertionError("missing model directory must raise")
        except RuntimeError:
            pass
        assert _StubTextEmbedding.instances == []

        # 3) the user prepares the directory -> the next call retries and
        #    succeeds without a process restart.
        model_dir.mkdir(parents=True)
        vectors = vector_index._embed(["样本"], settings)
        assert vectors and len(vectors[0]) == 8
        assert len(_StubTextEmbedding.instances) == 1
        stub = _StubTextEmbedding.instances[0]
        assert stub.init_kwargs["local_files_only"] is True
        assert stub.init_kwargs["model_name"] == vector_index.MODEL_NAME

        # 4) loaded model is reused; no repeated construction.
        vector_index._embed(["另一句"], settings)
        assert len(_StubTextEmbedding.instances) == 1
    finally:
        _reset_vector_state(vector_index)


def test_vector_rank_reports_missing_model_and_leaves_keyword_route(live_server) -> None:
    from app.services import vector_index
    from app.services.vector_index import vector_rank

    settings = live_server["settings"]
    previous_flag, previous_dir = settings.vector_search, settings.embedding_model_dir
    settings.vector_search = True
    settings.embedding_model_dir = pathlib.Path("/nonexistent/coscience-models")
    _reset_vector_state(vector_index)
    try:
        with live_server["app"].state.db.session() as session:
            result = vector_rank(session, settings, project_id="p_missing", question="参与者有多少人")
        assert result["ready"] is False
        assert result["ids"] == []
        assert result["reason"] == "embedding model directory not found", result
    finally:
        settings.vector_search, settings.embedding_model_dir = previous_flag, previous_dir
        _reset_vector_state(vector_index)


# ---------------------------------------------------------------------------
# counterexample 4: vector_rank must not block the event loop
# ---------------------------------------------------------------------------


def test_evidence_vector_rank_keeps_health_responsive(client: httpx.Client, live_server, corpus) -> None:
    from app.services import vector_index

    parsed = _import_parsed_project(client, corpus)
    settings = live_server["settings"]
    previous = settings.vector_search
    settings.vector_search = True
    calls = {"count": 0}

    def counting_slow_embed(texts: list[str]) -> list[list[float]]:
        calls["count"] += 1
        return _slow_embedder(0.8)(texts)

    vector_index.set_embedder_for_tests(counting_slow_embed)
    try:
        # Earlier tests in the full suite may already cover these quote hashes
        # in the shared cache; clear the derived vector table so the evidence
        # batch embedding definitely runs in addition to the query embedding.
        from sqlalchemy import delete

        from app.models import EvidenceVector

        with live_server["app"].state.db.session() as session:
            session.execute(delete(EvidenceVector))

        outcome: dict = {}

        def run_evidence() -> None:
            started = time.monotonic()
            response = client.get(
                f"/api/v1/evidence?project_id={parsed['project_id']}&query=参与者有多少人&limit=12"
            )
            outcome["status"] = response.status_code
            outcome["payload"] = response.json()
            outcome["elapsed"] = time.monotonic() - started

        worker = threading.Thread(target=run_evidence)
        worker.start()
        latencies: list[float] = []
        for _ in range(6):
            time.sleep(0.1)
            ping_started = time.monotonic()
            response = client.get("/health")
            assert response.status_code == 200
            latencies.append(time.monotonic() - ping_started)
        worker.join(timeout=30)

        assert outcome["status"] == 200, outcome
        assert outcome["payload"]["vector_ready"] is True, outcome["payload"]
        assert calls["count"] >= 2, calls  # evidence batch + query embedding ran
        assert outcome["elapsed"] >= 1.5, outcome  # the slow embedder really ran
        assert max(latencies) < 0.35, latencies
    finally:
        vector_index.set_embedder_for_tests(None)
        settings.vector_search = previous


def test_chat_turn_vector_rank_keeps_health_responsive(client: httpx.Client, live_server, corpus) -> None:
    from app.services import vector_index

    # Use a different paper than the evidence test above so its quotes are not
    # already covered by the global quote-hash cache: the turn must really
    # embed evidence (first slow call) plus the question (second slow call).
    project = client.post("/api/v1/projects", json={"name": "边界补丁轮-会话", "research_direction": "反馈与学习效果"}).json()
    imported = import_corpus(client, project["id"], [corpus[1]])
    document_id = imported["files"][0]["document_id"]
    task = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"}).json()
    assert wait_task(client, task["task_id"])["state"] == "complete"
    settings = live_server["settings"]
    previous = settings.vector_search
    settings.vector_search = True
    embed_calls = {"count": 0}

    def counting_embed(texts: list[str]) -> list[list[float]]:
        embed_calls["count"] += 1
        return _slow_embedder(0.8)(texts)

    vector_index.set_embedder_for_tests(counting_embed)
    try:
        # A pre-fix turn blocks the loop *before* the 202 response can even be
        # flushed, so a ping loop that starts after the POST would miss the
        # whole window. Sample /health continuously from a dedicated thread
        # that starts before the turn is created.
        latencies: list[float] = []
        stop = threading.Event()

        def pinger() -> None:
            while not stop.is_set():
                ping_started = time.monotonic()
                response = client.get("/health")
                assert response.status_code == 200
                latencies.append(time.monotonic() - ping_started)
                time.sleep(0.03)

        sampler = threading.Thread(target=pinger)
        sampler.start()
        message: dict | None = None
        try:
            conversation = client.post(
                "/api/v1/conversations", json={"global": True, "project_id": project["id"]}
            ).json()
            turn = client.post(
                f"/api/v1/conversations/{conversation['id']}/turns",
                json={"question": "P1 有多少名学生参与研究？", "project_id": project["id"], "scope": {}},
            )
            assert turn.status_code == 202, turn.text
            run_id = turn.json()["run_id"]

            deadline = time.time() + 30
            while time.time() < deadline:
                items = client.get(f"/api/v1/conversations/{conversation['id']}/messages?limit=300").json()["items"]
                for candidate in reversed(items):
                    if candidate["run_id"] == run_id and candidate["role"] == "assistant":
                        message = candidate
                if message and message["status"] in ("complete", "failed", "cancelled"):
                    break
                time.sleep(0.05)
        finally:
            stop.set()
            sampler.join(timeout=10)

        assert message is not None and message["status"] == "complete", message
        content = message.get("content") or {}
        assert content.get("query_expansion", {}).get("vector_ready") is True, content.get("query_expansion")
        citations = [block for block in content.get("blocks", []) if block.get("type") == "citation"]
        assert citations and all(block["evidence_ids"] for block in citations), message
        assert embed_calls["count"] >= 2, embed_calls  # evidence batch + question
        assert max(latencies) < 0.35, latencies
    finally:
        vector_index.set_embedder_for_tests(None)
        settings.vector_search = previous
