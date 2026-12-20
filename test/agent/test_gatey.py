"""Calling Anthropic's models through Gatey: the address, Opey's own OBP token on each request, and no Anthropic key."""
import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from langchain_core.messages import HumanMessage

from agent.utils import gatey, model_availability
from agent.utils.model_factory import ModelFactory
from auth.service_token import service_token_provider
from service import llm_credentials

OPEY_OBP_TOKEN = "opey-obp-token"


class FakeGatey(BaseHTTPRequestHandler):
    """Answers the Messages API as Gatey would, and remembers what each request carried."""
    seen: list = []

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
        # Opey uses Anthropic's beta Messages API, which adds ?beta=true; the beta features travel in the anthropic-beta header
        FakeGatey.seen.append({"path": self.path.split("?")[0], "authorization": self.headers.get("Authorization"), "model": body.get("model")})
        answer = {"id": "msg_1", "type": "message", "role": "assistant", "model": body.get("model"),
                  "content": [{"type": "text", "text": "Gatey works."}], "stop_reason": "end_turn",
                  "stop_sequence": None, "usage": {"input_tokens": 5, "output_tokens": 3}}
        data = json.dumps(answer).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@pytest.fixture
def fake_gatey(monkeypatch):
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeGatey)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    FakeGatey.seen = []
    monkeypatch.setenv("GATEY_URL", f"http://127.0.0.1:{server.server_address[1]}/")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(service_token_provider, "get_token_blocking", lambda: OPEY_OBP_TOKEN)

    async def get_token():
        return OPEY_OBP_TOKEN

    monkeypatch.setattr(service_token_provider, "get_token", get_token)
    yield server
    server.shutdown()


def test_without_gatey_url_opey_calls_anthropic_directly(monkeypatch):
    monkeypatch.delenv("GATEY_URL", raising=False)
    assert gatey.gatey_url() is None


def test_the_base_url_gives_gateys_messages_path(fake_gatey):
    assert gatey.anthropic_base_url() == f"http://127.0.0.1:{fake_gatey.server_address[1]}/gatey"


def test_a_model_call_goes_to_gatey_with_opeys_obp_token_and_no_anthropic_key(fake_gatey):
    model = ModelFactory()._create_model("claude-haiku-5.5")
    answer = model.invoke([HumanMessage(content="Hello")])
    assert answer.content == "Gatey works."
    assert FakeGatey.seen[-1] == {"path": "/gatey/v1/messages", "authorization": f"Bearer {OPEY_OBP_TOKEN}", "model": "claude-haiku-5-5"}


def test_an_async_model_call_also_carries_opeys_obp_token(fake_gatey):
    model = ModelFactory()._create_model("claude-haiku-5.5")
    asyncio.run(model.ainvoke([HumanMessage(content="Hello")]))
    assert FakeGatey.seen[-1]["authorization"] == f"Bearer {OPEY_OBP_TOKEN}"


def test_without_a_token_the_call_fails_saying_why(fake_gatey, monkeypatch):
    monkeypatch.setattr(service_token_provider, "get_token_blocking", lambda: None)
    with pytest.raises(gatey.GateyTokenMissing):
        gatey.GateyAuth().sync_auth_flow(__import__("httpx2").Request("POST", "http://x")).__next__()


def test_through_gatey_no_anthropic_key_is_needed_and_no_model_is_ruled_out(fake_gatey, monkeypatch):
    monkeypatch.setattr(service_token_provider, "is_configured", lambda: True)
    model_availability.forget()
    assert ModelFactory()._unavailable_reason("claude-haiku-5.5") is None
    assert "through Gatey" in model_availability.why_unknown("anthropic")


def test_through_gatey_a_model_is_unavailable_without_opeys_oidc_client(fake_gatey, monkeypatch):
    monkeypatch.setattr(service_token_provider, "is_configured", lambda: False)
    assert "no OBP token" in ModelFactory()._unavailable_reason("claude-haiku-5.5")


def test_the_status_asks_gatey_rather_than_checking_an_anthropic_key(fake_gatey, monkeypatch):
    monkeypatch.setenv("MODEL_PROVIDER", "anthropic")
    llm_credentials._gatey_verified.clear()

    async def check():
        return True, "Opey may use Gatey"

    monkeypatch.setattr(llm_credentials, "check_gatey", check)
    assert asyncio.run(llm_credentials.llm_status()) == {"up": True, "provider": "anthropic through Gatey", "detail": "Opey may use Gatey"}
    llm_credentials._gatey_verified.clear()
