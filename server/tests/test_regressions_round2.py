"""Round-2 regression tests: geometry, matrix integrity, cancellation, CORS, live isolation.

These tests were written before the fixes and initially failed (see
artifacts/logs run records). They must keep failing if the underlying contract
regresses.
"""

from __future__ import annotations

import json
import pathlib
import time
from typing import Any

import httpx
import pytest

from app.parsing.pdf import parse_pdf_file, transform_bbox
from tests.conftest import import_corpus, wait_task


# --------------------------------------------------------------------------
# 1. PDF geometry
# --------------------------------------------------------------------------
def test_current_fixture_title_is_at_page_top(corpus: list[pathlib.Path]) -> None:
    parsed = parse_pdf_file(str(corpus[0]))
    title_blocks = [b for page in parsed["pages"] for b in page["blocks"] if "Immediate Feedback and Learning Outcomes" in b["text"]]
    assert title_blocks, "title block not found"
    bbox = title_blocks[0]["bbox"]
    assert bbox[1] < 0.15, f"title should sit at the top of the page, got y0={bbox[1]:.3f}"
    assert bbox[3] < 0.3


def test_transform_bbox_uses_pdfplumber_top_origin_contract() -> None:
    # pdfplumber already reports top-origin coordinates; no Y flip is allowed.
    assert transform_bbox((50.0, 44.0, 152.0, 64.0), 595.0, 842.0) == pytest.approx([0.084034, 0.052257, 0.255462, 0.076010], abs=1e-5)


def _rotated_pdf(tmp_path: pathlib.Path, rotation: int) -> pathlib.Path:
    from pypdf import PdfReader, PdfWriter
    from pypdf.generic import NameObject, NumberObject
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas

    base = tmp_path / "base.pdf"
    width, height = A4
    c = canvas.Canvas(str(base), pagesize=A4)
    c.setFont("Helvetica", 18)
    c.drawString(40, height - 50, "ROTATED-TITLE-MARKER")
    c.setFont("Helvetica", 10)
    c.drawString(40, height - 90, "body text for geometry checks")
    c.showPage()
    c.save()

    reader = PdfReader(str(base))
    page = reader.pages[0]
    page[NameObject("/Rotate")] = NumberObject(rotation)
    writer = PdfWriter()
    writer.add_page(page)
    target = tmp_path / f"rotated_{rotation}.pdf"
    with target.open("wb") as handle:
        writer.write(handle)
    return target


@pytest.mark.parametrize(
    "rotation,expected",
    [
        (90, {"x": (0.55, 1.0), "y": (0.0, 0.45)}),
        (180, {"x": (0.55, 1.0), "y": (0.55, 1.0)}),
        (270, {"x": (0.0, 0.45), "y": (0.55, 1.0)}),
    ],
)
def test_rotated_pages_are_normalised_before_parsing(tmp_path: pathlib.Path, rotation: int, expected: dict[str, tuple[float, float]]) -> None:
    pdf = _rotated_pdf(tmp_path, rotation)
    parsed = parse_pdf_file(str(pdf))
    page = parsed["pages"][0]
    if rotation in (90, 270):
        assert page["width"] > page["height"], "display dimensions must be swapped for 90/270"
    block = next(b for b in page["blocks"] if all(ch in b["text"] for ch in "MARKER"))
    x0, y0, x1, y1 = block["bbox"]
    center_x, center_y = (x0 + x1) / 2, (y0 + y1) / 2
    assert expected["x"][0] <= center_x <= expected["x"][1], (rotation, block["bbox"])
    assert expected["y"][0] <= center_y <= expected["y"][1], (rotation, block["bbox"])


def test_watermark_text_is_not_indexed(tmp_path: pathlib.Path) -> None:
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas

    target = tmp_path / "watermark.pdf"
    c = canvas.Canvas(str(target), pagesize=A4)
    c.setFont("Helvetica", 14)
    c.drawString(60, 780, "A real paper paragraph about feedback levels.")
    c.setFont("Helvetica", 6)
    c.drawString(400, 30, "AIGC:39f2c02b-b546-454b")
    c.drawString(420, 20, "生成时间: 2026-11-23 第 1 页")
    c.showPage()
    c.save()

    parsed = parse_pdf_file(str(target))
    blocks = [b for page in parsed["pages"] for b in page["blocks"]]
    assert any("feedback levels" in b["text"] and b["indexed"] for b in blocks)
    # Raw page text is kept for audit, but watermark lines never become indexable blocks.
    assert any("AIGC" in page["text"] for page in parsed["pages"])
    watermarks = [b for b in blocks if "AIGC" in b["text"] or "生成时间" in b["text"]]
    assert all(not b["indexed"] for b in watermarks)


# --------------------------------------------------------------------------
# 2. Matrix integrity
# --------------------------------------------------------------------------
def _project_with_docs(client: httpx.Client, corpus: list[pathlib.Path], name: str, count: int = 3) -> tuple[str, list[str]]:
    project = client.post("/api/v1/projects", json={"name": name, "research_direction": "反馈机制"}).json()
    imported = import_corpus(client, project["id"], corpus[:count])
    return project["id"], [item["document_id"] for item in imported["files"]]


def _current_matrix(client: httpx.Client, project_id: str) -> dict[str, Any] | None:
    project = client.get(f"/api/v1/projects/{project_id}").json()
    reference = project.get("matrix")
    if not reference:
        return None
    return client.get(f"/api/v1/matrices/{reference['id']}").json()


def test_reported_cells_have_evidence_links_owned_by_the_cell_document(client: httpx.Client, corpus: list[pathlib.Path]) -> None:
    project_id, docs = _project_with_docs(client, corpus, "矩阵证据链接", 3)
    response = client.post(f"/api/v1/projects/{project_id}/analyze", json={"document_ids": docs})
    task = wait_task(client, response.json()["task_id"])
    assert task["state"] in ("complete", "partial"), task
    matrix = _current_matrix(client, project_id)
    assert matrix is not None
    reported = [cell for cell in matrix["cells"] if cell["stance"] == "reported"]
    assert reported
    for cell in reported:
        assert cell["evidence_ids"], f"cell {cell['dimension_key']} of {cell['document_id']} has no evidence links"
        for evidence_id in cell["evidence_ids"]:
            detail = client.get(f"/api/v1/evidence/{evidence_id}").json()
            assert detail["document_id"] == cell["document_id"]


def test_difference_side_evidence_must_belong_to_that_side(client: httpx.Client, corpus: list[pathlib.Path]) -> None:
    project_id, docs = _project_with_docs(client, corpus, "差异侧证据归属", 3)
    response = client.post(
        f"/api/v1/projects/{project_id}/analyze",
        json={"document_ids": docs, "faults": {"matrix": "cross_side_evidence"}},
    )
    task = wait_task(client, response.json()["task_id"])
    assert task["state"] in ("complete", "partial", "failed"), task
    matrix = _current_matrix(client, project_id)
    assert matrix is not None
    for group in matrix["difference_groups"]:
        for side in group["sides"]:
            for evidence_id in side["evidence_ids"]:
                detail = client.get(f"/api/v1/evidence/{evidence_id}").json()
                assert detail["document_id"] == side["document_id"], group


def test_consistent_groups_do_not_count_as_real_differences(client: httpx.Client, corpus: list[pathlib.Path]) -> None:
    project_id, docs = _project_with_docs(client, corpus, "一致不算差异", 3)
    response = client.post(
        f"/api/v1/projects/{project_id}/analyze",
        json={"document_ids": docs, "faults": {"matrix": "only_consistent"}},
    )
    task = wait_task(client, response.json()["task_id"])
    # A structurally complete package may finish; consistent/complementary
    # groups must never be rendered or counted as genuine differences.
    assert task["state"] == "complete", task
    matrix = _current_matrix(client, project_id)
    assert matrix is not None
    real = [g for g in matrix["difference_groups"] if g["relation"] in {"genuine_difference", "conflict"}]
    assert real == []


def test_single_document_analysis_completes_without_matrix(client: httpx.Client, corpus: list[pathlib.Path]) -> None:
    project_id, docs = _project_with_docs(client, corpus, "单篇任务", 1)
    response = client.post(f"/api/v1/projects/{project_id}/analyze", json={"document_ids": docs})
    task = wait_task(client, response.json()["task_id"])
    assert task["state"] == "complete", task
    stages = {step["stage"] for step in task["steps"]}
    assert "matrix" not in stages
    assert {"parse", "card", "verify"} <= stages


def test_card_rerun_invalidates_matrix_and_verify(client: httpx.Client, corpus: list[pathlib.Path]) -> None:
    project_id, docs = _project_with_docs(client, corpus, "卡片重跑失效", 3)
    first = client.post(f"/api/v1/projects/{project_id}/analyze", json={"document_ids": docs}).json()
    wait_task(client, first["task_id"])
    assert _current_matrix(client, project_id) is not None

    reprocess = client.post(f"/api/v1/documents/{docs[0]}/reprocess", json={"stage": "card"})
    assert reprocess.status_code == 202, reprocess.text
    wait_task(client, reprocess.json()["task_id"])
    assert _current_matrix(client, project_id) is None, "old matrix must not stay current after a card changes"

    second = client.post(f"/api/v1/projects/{project_id}/analyze", json={"document_ids": docs}).json()
    task = wait_task(client, second["task_id"])
    assert task["state"] == "complete", task
    assert _current_matrix(client, project_id) is not None


# --------------------------------------------------------------------------
# 3. CORS for the desktop webview
# --------------------------------------------------------------------------
@pytest.mark.parametrize("origin", ["tauri://localhost", "http://tauri.localhost"])
def test_tauri_preflight_is_not_blocked_by_handshake(live_server, origin: str) -> None:
    response = httpx.options(
        f"{live_server['base']}/api/v1/projects",
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type,x-coscience-token",
        },
        timeout=5,
    )
    assert response.status_code in (200, 204), response.text
    assert response.headers.get("access-control-allow-origin") == origin
    allow_headers = response.headers.get("access-control-allow-headers", "").lower()
    assert "x-coscience-token" in allow_headers


def test_tauri_origin_gets_cors_headers_on_real_requests(live_server) -> None:
    response = httpx.get(
        f"{live_server['base']}/api/v1/bootstrap",
        headers={"Origin": "tauri://localhost", "X-CoScience-Token": live_server["token"]},
        timeout=5,
    )
    assert response.status_code == 200
    assert response.headers.get("access-control-allow-origin") == "tauri://localhost"


# --------------------------------------------------------------------------
# 4. live / mock isolation
# --------------------------------------------------------------------------
def test_live_mode_never_rewrites_base_url_to_mock() -> None:
    from app.config import Settings
    from app.db import Database
    from app.llm.gateway import ModelGateway

    settings = Settings(
        mode="live",
        llm_base_url="http://127.0.0.1:9999/v1",
        llm_api_key="test-key",
        llm_model="real-model",
        data_dir=pathlib.Path("/tmp/coscience-live-unit"),
        port=8765,
    )
    db = Database(settings)
    gateway = ModelGateway(settings, db, "token")
    mode, base_url = gateway.resolve_target()
    assert mode == "live"
    assert base_url == "http://127.0.0.1:9999/v1"
    assert "/mock/" not in base_url
    assert settings.live_configured is True

    # Runtime switch is honoured because the adapter is built per call.
    settings.mode = "mock"
    assert gateway.resolve_target()[0] == "mock"
    settings.mode = "live"
    assert gateway.resolve_target()[0] == "live"


def test_live_configuration_rejects_mock_endpoint() -> None:
    from app.config import Settings

    settings = Settings(
        mode="live",
        llm_base_url="http://127.0.0.1:8765/mock/v1",
        llm_api_key="test-key",
        llm_model="real-model",
        data_dir=pathlib.Path("/tmp/coscience-live-unit2"),
    )
    assert settings.live_configured is False


def test_benchmark_refuses_live_against_mock_endpoint(tmp_path: pathlib.Path) -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location("benchmark_module", pathlib.Path(__file__).resolve().parents[2] / "scripts" / "benchmark.py")
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    from app.config import Settings

    mock_settings = Settings(
        mode="live",
        llm_base_url="http://127.0.0.1:8765/mock/v1",
        llm_api_key="fake",
        llm_model="fake",
        data_dir=tmp_path,
    )
    problem = module.live_prerequisite_problem(mock_settings)
    assert problem, "benchmark must refuse a mock endpoint in live mode"


# --------------------------------------------------------------------------
# 5. cancellation / deadline / startup recovery
# --------------------------------------------------------------------------
def _ask(client: httpx.Client, project_id: str, question: str, scope: dict[str, Any] | None = None) -> dict[str, Any]:
    conversation = client.post("/api/v1/conversations", json={"global": True, "project_id": project_id}).json()
    turn = client.post(
        f"/api/v1/conversations/{conversation['id']}/turns",
        json={"question": question, "project_id": project_id, "scope": scope or {}},
    )
    assert turn.status_code == 202, turn.text
    return {"conversation_id": conversation["id"], **turn.json()}


def _assistant_messages(client: httpx.Client, conversation_id: str) -> list[dict[str, Any]]:
    return client.get(f"/api/v1/conversations/{conversation_id}/messages?limit=200").json()["items"]


def test_cancel_turn_interrupts_inflight_request(client: httpx.Client, corpus: list[pathlib.Path]) -> None:
    project_id, docs = _project_with_docs(client, corpus, "取消在途问答", 1)
    analyze = client.post(f"/api/v1/projects/{project_id}/analyze", json={"document_ids": docs}).json()
    wait_task(client, analyze["task_id"])

    asked = _ask(client, project_id, "P1 的主要结论是什么？", scope={"fault": "timeout"})
    time.sleep(0.4)
    cancel = client.post(f"/api/v1/turns/{asked['turn_id']}/cancel")
    assert cancel.status_code == 200, cancel.text
    assert cancel.json()["status"] == "cancelled"
    deadline = time.time() + 20
    message = None
    while time.time() < deadline:
        for item in _assistant_messages(client, asked["conversation_id"]):
            if item["run_id"] == asked["run_id"] and item["role"] == "assistant":
                message = item
                break
        if message and message["status"] != "streaming":
            break
        time.sleep(0.2)
    assert message is not None
    assert message["status"] == "cancelled"
    time.sleep(4)  # longer than the mock timeout: it must not resurrect as complete
    for item in _assistant_messages(client, asked["conversation_id"]):
        if item["run_id"] == asked["run_id"] and item["role"] == "assistant":
            assert item["status"] == "cancelled"
            assert "已停止" in json.dumps(item["content"], ensure_ascii=False)


def test_cancel_task_stops_steps_and_keeps_cancelled_state(client: httpx.Client, corpus: list[pathlib.Path]) -> None:
    project_id, docs = _project_with_docs(client, corpus, "取消任务", 2)
    response = client.post(
        f"/api/v1/projects/{project_id}/analyze",
        json={"document_ids": docs, "faults": {docs[0]: "delay2x", docs[1]: "delay2x"}},
    )
    task_id = response.json()["task_id"]
    time.sleep(0.3)
    client.post(f"/api/v1/tasks/{task_id}/cancel")
    time.sleep(3)
    task = client.get(f"/api/v1/tasks/{task_id}").json()
    assert task["state"] == "cancelled"
    assert all(step["state"] != "running" for step in task["steps"])


def test_startup_marks_orphaned_streaming_messages(live_server) -> None:
    from app.ids import new_id
    from app.models import Conversation, Message, Turn

    db = live_server["app"].state.db
    conversation_id = new_id("cnv")
    message_id = new_id("msg")
    turn_id = new_id("trn")
    with db.session() as session:
        session.add(Conversation(id=conversation_id, title="遗留流式消息"))
        session.add(
            Message(
                id=message_id,
                conversation_id=conversation_id,
                seq=1,
                role="assistant",
                status="streaming",
                content_json={"blocks": [{"type": "run_status", "state": "running"}]},
            )
        )
        session.add(
            Turn(
                id=turn_id,
                conversation_id=conversation_id,
                run_id=new_id("run"),
                kind="question",
                status="running",
                input_json={"question": "x"},
            )
        )
    live_server["app"].state.runner.recover()
    with db.session() as session:
        assert session.get(Message, message_id).status == "interrupted"
        assert session.get(Turn, turn_id).status == "interrupted"


def test_deadline_caps_request_with_remaining_budget(client: httpx.Client, corpus: list[pathlib.Path]) -> None:
    project_id, docs = _project_with_docs(client, corpus, "剩余预算超时", 1)
    started = time.time()
    response = client.post(
        f"/api/v1/projects/{project_id}/analyze",
        json={"document_ids": docs, "deadline_seconds": 2, "faults": {docs[0]: "timeout"}},
    )
    task = wait_task(client, response.json()["task_id"], timeout=30)
    elapsed = time.time() - started
    assert task["state"] != "complete"
    codes = {step["error_code"] for step in task["steps"] if step["error_code"]}
    assert codes & {"MODEL_TIMEOUT", "DEADLINE_EXCEEDED"}, codes
    # The stub sleeps 3s; a 2s budget must cut the request short.
    assert elapsed < 3.0, elapsed


async def test_live_adapter_uses_bearer_on_loopback_endpoint(tmp_path: pathlib.Path) -> None:
    """A local (non-mock) live endpoint must still receive Authorization: Bearer."""
    import http.server
    import json
    import threading

    from app.config import Settings
    from app.db import Database, ensure_fts
    from app.llm.gateway import ModelGateway

    captured: dict[str, str | None] = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 - stdlib API
            captured["authorization"] = self.headers.get("Authorization")
            captured["token"] = self.headers.get("X-CoScience-Token")
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            body = json.dumps(
                {
                    "id": "local-live",
                    "model": "local-live-model",
                    "choices": [{"message": {"content": "{\"schema_version\": \"1.0\"}"}}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1},
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: Any) -> None:  # noqa: D401 - silence
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        settings = Settings(
            mode="live",
            llm_base_url=f"http://127.0.0.1:{port}/v1",
            llm_api_key="secret-key",
            llm_model="local-live-model",
            data_dir=tmp_path / "live-data",
            port=port,
            log_dir=tmp_path / "logs",
        )
        database = Database(settings)
        database.migrate()
        ensure_fts(database.engine)
        gateway = ModelGateway(settings, database, "handshake-token")
        result = await gateway.complete_json(
            stage="chat",
            payload={"question": "x"},
            alias_map={},
            project_id="prj_live_unit",
        )
        assert result["schema_version"] == "1.0"
        assert captured["authorization"] == "Bearer secret-key"
        assert captured["token"] is None
    finally:
        server.shutdown()
        thread.join(timeout=5)
