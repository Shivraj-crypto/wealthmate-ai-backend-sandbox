import json

import pytest
import requests

from app.services import ai_chat, ai_stream, ai_web


def test_firecrawl_search_limits_and_normalizes_source_data(monkeypatch):
    class Response:
        status_code = 200

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def json(self):
            return {"success": True, "data": {"web": [
                {"url": "file:///private", "title": "Ignored", "description": "Ignored"},
                {"url": "https://example.org/update", "title": " Filing ", "description": "  Official update. "},
                {"url": "https://example.org/update", "title": "Duplicate", "description": "Duplicate"},
            ]}}

    def post(url, *, headers, json, timeout, allow_redirects):
        assert url == ai_web.FIRECRAWL_URL
        assert headers["Authorization"] == "Bearer test-key"
        assert json["query"] == "public filing"
        assert json["limit"] == 4
        assert not allow_redirects
        return Response()

    monkeypatch.setattr(ai_web.requests, "post", post)
    assert ai_web.search_public_web("test-key", "public filing") == [
        {"url": "https://example.org/update", "title": "Filing", "snippet": "Official update."},
    ]

    def unavailable(*args, **kwargs):
        raise requests.Timeout()

    monkeypatch.setattr(ai_web.requests, "post", unavailable)
    assert ai_web.search_public_web("test-key", "public filing") == []


@pytest.mark.parametrize("needs_web", [True, False])
def test_chat_fetches_fallback_only_when_called_and_cites_sources(monkeypatch, needs_web):
    monkeypatch.setenv("FIRECRAWL_API_KEY", "test-key")
    monkeypatch.setattr(ai_stream.MarketGrounding, "initial", lambda *_: ([], True))
    monkeypatch.setattr(ai_stream, "model_settings", lambda _: [("MISTRAL", "test-model")])
    calls = []

    def search(key, query):
        calls.append((key, query))
        return [{"url": "https://example.org/report", "title": "Public filing", "snippet": "The change was approved."}]

    def upstream(url, headers, body):
        names = [tool["function"]["name"] for tool in body["tools"]]
        assert "get_asset_metrics" in names
        assert "search_public_web" in names
        last = body["messages"][-1]
        if needs_web and last["role"] == "user":
            yield {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "abc123456", "function": {
                "name": "search_public_web", "arguments": json.dumps({"query": "public transaction filing"}),
            }}]}, "finish_reason": "tool_calls"}]}
        else:
            if needs_web:
                assert json.loads(last["content"])["results"][0]["snippet"] == "The change was approved."
            yield {"choices": [{"delta": {"content": "Verified answer."}, "finish_reason": "stop"}]}

    monkeypatch.setattr(ai_stream, "search_public_web", search)
    monkeypatch.setattr(ai_stream, "provider_events", upstream)
    reply = ai_chat.generate_reply(ai_chat.ChatRequest(message="Explain this asset's recent filing."))
    assert reply.text == "Verified answer."
    assert calls == ([("test-key", "public transaction filing")] if needs_web else [])
    assert [source.link for source in reply.groundingSources] == (["https://example.org/report"] if needs_web else [])


def test_firecrawl_omits_private_context_and_queries(monkeypatch):
    monkeypatch.setenv("FIRECRAWL_API_KEY", "test-key")
    private = ai_chat.ChatRequest(message="What do you think?", context={"portfolio": {"positions": ["AAPL"]}})
    assert not ai_web.firecrawl_key(private)
    assert not ai_web.public_search_query({"query": "look up user@example.org"})
