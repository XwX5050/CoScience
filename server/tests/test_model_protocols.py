from __future__ import annotations

import json
import pathlib
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app.config import Settings
from app.llm.adapters import AnthropicAdapter, OpenAICompatAdapter, OpenAIResponsesAdapter
from app.llm.gateway import ModelGateway


class ProtocolHandler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        length = int(self.headers.get("content-length", "0"))
        self.server.last_request = {
            "path": self.path,
            "headers": {key.lower(): value for key, value in self.headers.items()},
            "json": json.loads(self.rfile.read(length)),
        }
        payload = json.dumps(self.server.response_payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *_args) -> None:
        pass


@pytest.fixture
def live_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), ProtocolHandler)
    server.last_request = None
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    server.url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def settings_for(tmp_path: pathlib.Path, server, protocol: str) -> Settings:
    return Settings(
        mode="live",
        llm_protocol=protocol,
        llm_base_url=server.url + ("/v1" if protocol != "anthropic" else ""),
        llm_api_key="secret-key",
        llm_model="test-model",
        llm_headers={"x-opencode-session": "conversation-7"},
        llm_reasoning_effort="high",
        data_dir=tmp_path,
        log_dir=tmp_path / "logs",
    )


def messages() -> list[dict[str, str]]:
    return [{"role": "system", "content": "system-rule"}, {"role": "user", "content": "user-question"}]


@pytest.mark.asyncio
async def test_openai_chat_uses_completions_and_custom_headers(tmp_path, live_server):
    live_server.response_payload = {
        "id": "chat-1",
        "model": "test-model",
        "choices": [{"message": {"content": '{"ok":true}'}}],
        "usage": {"prompt_tokens": 11, "completion_tokens": 7},
    }
    settings = settings_for(tmp_path, live_server, "openai-chat")
    response = await OpenAICompatAdapter(settings, "", mode="live", base_url=settings.llm_base_url).complete(
        messages(), settings.llm_model, temperature=0.0, max_tokens=1000, timeout=2,
    )
    request = live_server.last_request
    assert request["path"] == "/v1/chat/completions"
    assert request["headers"]["authorization"] == "Bearer secret-key"
    assert request["headers"]["x-opencode-session"] == "conversation-7"
    assert request["json"]["reasoning_effort"] == "high"
    assert response.content == '{"ok":true}'
    assert response.tokens_in == 11
    assert response.tokens_out == 7


@pytest.mark.asyncio
async def test_openai_responses_maps_system_input_and_json_format(tmp_path, live_server):
    live_server.response_payload = {
        "id": "response-1",
        "model": "test-model",
        "output": [{"type": "message", "content": [{"type": "output_text", "text": '{"ok":true}'}]}],
        "usage": {"input_tokens": 13, "output_tokens": 5},
    }
    settings = settings_for(tmp_path, live_server, "openai-responses")
    response = await OpenAIResponsesAdapter(settings, "", mode="live", base_url=settings.llm_base_url).complete(
        messages(), settings.llm_model, temperature=0.0, max_tokens=1000, timeout=2,
    )
    request = live_server.last_request
    assert request["path"] == "/v1/responses"
    assert request["json"]["instructions"] == "system-rule"
    assert request["json"]["input"][0]["content"][0] == {"type": "input_text", "text": "user-question"}
    assert request["json"]["text"] == {"format": {"type": "json_object"}}
    assert request["json"]["reasoning"] == {"effort": "high"}
    assert response.content == '{"ok":true}'
    assert response.tokens_in == 13
    assert response.tokens_out == 5


@pytest.mark.asyncio
async def test_anthropic_maps_messages_system_auth_and_thinking(tmp_path, live_server):
    live_server.response_payload = {
        "id": "message-1",
        "model": "test-model",
        "content": [{"type": "text", "text": '{"ok":true}'}],
        "usage": {"input_tokens": 17, "output_tokens": 3},
    }
    settings = settings_for(tmp_path, live_server, "anthropic")
    response = await AnthropicAdapter(settings, "", mode="live", base_url=settings.llm_base_url).complete(
        messages(), settings.llm_model, temperature=0.0, max_tokens=10000, timeout=2,
    )
    request = live_server.last_request
    assert request["path"] == "/v1/messages"
    assert request["headers"]["x-api-key"] == "secret-key"
    assert request["headers"]["anthropic-version"] == "2023-06-01"
    assert request["headers"]["x-opencode-session"] == "conversation-7"
    assert request["json"]["system"] == "system-rule"
    assert request["json"]["messages"] == [{"role": "user", "content": "user-question"}]
    assert request["json"]["thinking"] == {"type": "enabled", "budget_tokens": 8000}
    assert response.content == '{"ok":true}'
    assert response.tokens_in == 17
    assert response.tokens_out == 3


@pytest.mark.asyncio
async def test_gateway_selects_the_configured_protocol(tmp_path, live_server):
    live_server.response_payload = {
        "id": "message-2",
        "model": "test-model",
        "content": [{"type": "text", "text": '{"ok":true}'}],
        "usage": {},
    }
    settings = settings_for(tmp_path, live_server, "anthropic")
    gateway = object.__new__(ModelGateway)
    gateway.settings = settings
    gateway.token = ""
    response = await gateway._request(messages(), mode="live", base_url=settings.llm_base_url, stage="paper_card", fault=None, timeout=2)
    assert live_server.last_request["path"] == "/v1/messages"
    assert response.content == '{"ok":true}'
