import json

import pytest
from fastapi.testclient import TestClient

from app import ai_routes
from app.auth import firebase_uid
from app.main import app
from app.services import ai_stream


def frames(response):
    return [(lines[0][7:], json.loads(lines[1][6:]))
            for packet in response.text.strip().split("\n\n") if (lines := packet.splitlines())]


@pytest.fixture(autouse=True)
def mock_chat_quota(monkeypatch):
    monkeypatch.delenv("FIRECRAWL_API_KEY", raising=False)
    monkeypatch.setattr(ai_routes, "reserve_chat_prompt", lambda *_: None)


def test_stream_requires_firebase_token():
    client = TestClient(app)
    assert client.post("/ai/chat/stream", json={"message": "Price of NVDA?"}).status_code == 401


def test_stream_uses_database_snapshot_and_omits_client_quote(monkeypatch):
    def snapshot(self, request):
        assert request.asset_symbol == "NVDA"
        return [{"symbol": "NVDA", "price": 123.45, "currency": "USD", "headlines": [
            {"title": "News headline", "link": "https://news.example/article"},
        ]}], True

    def provider(url, headers, body):
        assert body["stream"] is True
        system, message = body["messages"]
        assert "WealthMate database figures" in system["content"]
        assert "123.45" in system["content"]
        assert "News headline" not in system["content"]
        assert "News headline" in message["content"]
        assert "999999" not in message["content"]
        for text in ("USD ", "123.45"):
            yield {"choices": [{"delta": {"content": text}}]}
        yield None

    monkeypatch.setattr(ai_stream.MarketGrounding, "initial", snapshot)
    monkeypatch.setattr(ai_stream, "provider_events", provider)
    monkeypatch.setattr(ai_stream, "model_settings", lambda _: [("GROQ", "test-key")])
    monkeypatch.setitem(app.dependency_overrides, firebase_uid, lambda: "test-user")
    response = TestClient(app).post("/ai/chat/stream", json={
        "message": "Price?", "asset_symbol": "NVDA",
        "context": {"quotes": [{"symbol": "NVDA", "price": 999999}]},
    })
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["x-accel-buffering"] == "no"
    events = frames(response)
    assert [body["text"] for kind, body in events if kind == "delta"] == ["USD ", "123.45"]
    assert events[-1][0] == "done"
    assert events[-1][1]["text"] == "USD 123.45"


@pytest.mark.parametrize("provider", ["MISTRAL", "GEMINI"])
def test_stream_resolves_provider_tools_before_delivering_answer(monkeypatch, provider):
    calls = []

    def market_tool(self, name, args):
        calls.append((name, args))
        return {"symbol": "RELIANCE.NS", "price": 100, "currency": "INR"}

    def upstream(url, headers, body):
        if provider == "GEMINI":
            if len(body["contents"]) == 1:
                assert len(body["tools"][0]["functionDeclarations"]) == 3
                yield {"candidates": [{"content": {"parts": [
                    {"text": "hidden", "thought": True},
                    {"functionCall": {"name": "get_asset_metrics", "args": {"symbol": "RELIANCE.NS"}},
                     "thoughtSignature": "signed"},
                ]}, "finishReason": "STOP"}]}
            else:
                model_turn, tool_turn = body["contents"][-2:]
                assert model_turn["parts"][-1]["thoughtSignature"] == "signed"
                assert tool_turn["parts"][0]["functionResponse"]["response"]["market_data"]["price"] == 100
                yield {"candidates": [{"content": {"parts": [{"text": "INR 100"}]}, "finishReason": "STOP"}]}
        elif len(body["messages"]) == 2:
            assert len(body["tools"]) == 3
            yield {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "abc123456",
                "function": {"name": "get_asset_metrics", "arguments": '{"symbol":'},
            }]}}]}
            yield {"choices": [{"delta": {"tool_calls": [{"index": 0,
                "function": {"arguments": '"RELIANCE.NS"}'},
            }]}, "finish_reason": "tool_calls"}]}
        else:
            assert body["messages"][-1]["tool_call_id"] == "abc123456"
            assert json.loads(body["messages"][-1]["content"])["price"] == 100
            yield {"choices": [{"delta": {"content": "INR 100"}, "finish_reason": "stop"}]}

    monkeypatch.setattr(ai_stream.MarketGrounding, "initial", lambda *args: ([], True))
    monkeypatch.setattr(ai_stream.MarketGrounding, "call", market_tool)
    monkeypatch.setattr(ai_stream, "provider_events", upstream)
    monkeypatch.setattr(ai_stream, "model_settings", lambda _: [(provider, "test-key")])
    monkeypatch.setitem(app.dependency_overrides, firebase_uid, lambda: "test-user")
    response = TestClient(app).post("/ai/chat/stream", json={"message": "Current Reliance Industries quote?"})
    assert calls == [("get_asset_metrics", {"symbol": "RELIANCE.NS"})]
    events = frames(response)
    assert [body["text"] for kind, body in events if kind == "delta"] == ["INR 100"]
    assert events[-1][1]["modelId"] == provider
