#!/usr/bin/env python3
"""Real open-paper retrieval acceptance (query expansion + RRF, Mock rewriter).

This measures retrieval hit only. It does not claim real-model answer quality,
300-second performance, or a real-model smoke test.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import re
import shutil
import socket
import sys
import tempfile
import threading
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server"))

# The sidecar is loopback-only; a system HTTP proxy would intercept the probe
# and every API call and turn them into 502s.  Same guard as tests/conftest.py.
os.environ["NO_PROXY"] = ",".join(filter(None, [os.environ.get("NO_PROXY"), "127.0.0.1,localhost"]))
os.environ["no_proxy"] = os.environ["NO_PROXY"]

import httpx  # noqa: E402
import uvicorn  # noqa: E402

from app.config import Settings  # noqa: E402
from app.main import create_app  # noqa: E402
from app.security import read_handshake  # noqa: E402

OPEN = ROOT / "fixtures/open-papers"


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def normalise(text: str) -> str:
    return "".join(ch.lower() for ch in text if ch.isalnum())


def wait_task(client: httpx.Client, task_id: str, timeout: float = 120) -> dict:
    deadline = time.time() + timeout
    last = {}
    while time.time() < deadline:
        last = client.get(f"/api/v1/tasks/{task_id}").json()
        if last.get("state") in {"complete", "partial", "failed", "cancelled"}:
            return last
        time.sleep(0.2)
    return last


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default="artifacts/retrieval-acceptance.json")
    args = parser.parse_args()
    data_dir = pathlib.Path(tempfile.mkdtemp(prefix="coscience-retrieval-"))
    port = free_port()
    settings = Settings(
        port=port,
        data_dir=data_dir,
        mode="mock",
        log_dir=data_dir / "logs",
        llm_base_url=f"http://127.0.0.1:{port}/mock/v1",
        llm_timeout_seconds=30,
        embedding_model_dir=ROOT / "server/runtime/models",
        vector_search=__import__("os").environ.get("COSCIENCE_VECTOR_SEARCH") == "1",
    )
    app = create_app(settings)
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", lifespan="on")
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    for _ in range(200):
        try:
            if httpx.get(f"{base}/health", timeout=1).status_code == 200:
                break
        except httpx.HTTPError:
            time.sleep(0.1)
    handshake = read_handshake(settings.handshake_path)
    assert handshake is not None
    acceptance = json.loads((OPEN / "acceptance.json").read_text(encoding="utf-8"))
    cases = acceptance["detail_questions"]
    results = []
    with httpx.Client(base_url=base, headers={"X-CoScience-Token": handshake.token}, timeout=180) as client:
        project = client.post("/api/v1/projects", json={"name": "retrieval-acceptance", "research_direction": "反馈"}).json()
        imported = client.post(
            f"/api/v1/projects/{project['id']}/imports",
            files=[("files", (path.name, path.read_bytes(), "application/pdf")) for path in sorted(OPEN.glob("P*_*.pdf"))],
        ).json()
        for item in imported["files"]:
            task = client.post(f"/api/v1/documents/{item['document_id']}/reprocess", json={"stage": "parse"}).json()
            state = wait_task(client, task["task_id"])["state"]
            if state != "complete":
                raise SystemExit(f"parse failed for {item['filename']}: {state}")
        documents = {item["paper_no"]: item for item in client.get(f"/api/v1/projects/{project['id']}/documents").json()["items"]}
        for case in cases:
            question = case["question"]
            response = client.get(
                f"/api/v1/evidence?project_id={project['id']}&document_id={documents[case['paper_no']]['id']}&query={question}&limit=12"
            )
            payload = response.json()
            expected = normalise(case["expected_source_fragment"])
            rank = next((i for i, item in enumerate(payload.get("results", []), start=1) if expected in normalise(item["quote"])), None)
            hit = payload.get("results", [])[rank - 1] if rank else None
            results.append(
                {
                    "paper_no": case["paper_no"],
                    "question": question,
                    "expected_value_in_query": case["expected_value"] in question,
                    "rank": rank,
                    "hit": rank is not None and rank <= 12,
                    "page_number": hit.get("page_number") if hit else None,
                    "quote": hit.get("quote", "")[:160] if hit else None,
                    "strategy": payload.get("strategy"),
                    "keywords": payload.get("keywords"),
                    "rewrite_source": payload.get("rewrite_source"),
                    "degraded_reason": payload.get("degraded_reason"),
                    "vector_ready": payload.get("vector_ready"),
                }
            )
    server.should_exit = True
    thread.join(timeout=10)
    shutil.rmtree(data_dir, ignore_errors=True)
    passed = sum(1 for item in results if item["hit"])
    report = {
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z"),
        "mode": "mock",
        "real_model_verified": False,
        "vector_enabled": settings.vector_search,
        "fixture": "fixtures/open-papers/acceptance.json",
        "cases": results,
        "summary": {"passed": passed, "total": len(results), "hit_at_12": f"{passed}/{len(results)}"},
        "note": "仅证明本地检索在 Mock 重写下命中预期原文，不代表真实模型回答正确或 300 秒性能。",
    }
    out = ROOT / args.out
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"written": str(out.relative_to(ROOT)), "hit_at_12": report["summary"]["hit_at_12"]}, ensure_ascii=False))
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
