import pytest
from fastapi.testclient import TestClient

from app import ai_routes
from app.auth import firebase_uid
from app.main import app
from app.services import ai_chat


@pytest.fixture(autouse=True)
def mock_chat_quota(monkeypatch):
    monkeypatch.delenv("FIRECRAWL_API_KEY", raising=False)
    monkeypatch.setattr(ai_routes, "reserve_chat_prompt", lambda *_: None)


def test_chat_requires_firebase_token():
    response = TestClient(app).post("/ai/chat", json={"message": "What is P/E?"})
    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"


def test_chat_falls_back_and_returns_normalized_reply(monkeypatch):
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    monkeypatch.setenv("GROQ", "test-key")
    calls = []

    def post(url, headers, body):
        calls.append((url, body))
        if "mistral" in url:
            raise ai_chat.GenerationError(429, "private provider error")
        return {"choices": [{"message": {"content": "P/E is share price divided by earnings per share."}}]}

    monkeypatch.setattr(ai_chat, "post_json", post)
    monkeypatch.setitem(app.dependency_overrides, firebase_uid, lambda: "test-user")
    response = TestClient(app).post("/ai/chat", json={
        "message": "What does that mean?",
        "history": [{"role": "assistant", "content": "Its P/E is 21."}],
    })
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "private, no-store"
    assert response.json() == {
        "text": "P/E is share price divided by earnings per share.",
        "modelName": "GPT OSS 120B", "modelId": "GROQ", "groundingSources": [],
    }
    assert [url for url, _ in calls] == [f"{ai_chat.MISTRAL_URL}/chat/completions", ai_chat.GROQ_URL]
    messages = calls[-1][1]["messages"]
    assert "60 words" in messages[0]["content"]
    assert messages[1] == {"role": "assistant", "content": "Its P/E is 21."}


def test_chat_handles_gemini_images_and_omits_reasoning(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")

    def post(url, headers, body):
        assert url == ai_chat.GEMINI_URL
        assert body["contents"][-1]["parts"][-1]["inline_data"] == {"mime_type": "image/png", "data": "aW1hZ2U="}
        return {"candidates": [{
            "content": {"parts": [{"thought": True, "text": "Hidden"}, {"text": "A line chart."}]},
            "groundingMetadata": {"groundingChunks": [{"web": {"uri": "https://example.com", "title": "Example"}}]},
        }]}

    monkeypatch.setattr(ai_chat, "post_json", post)
    reply = ai_chat.generate_reply(ai_chat.ChatRequest(
        message="Explain this chart.",
        image={"mime_type": "image/png", "data": "aW1hZ2U="},
        preferred_model="GROQ",
    ))
    assert reply.modelId == "GEMINI"
    assert reply.text == "A line chart."
    assert reply.groundingSources[0].title == "Example"


def test_chat_returns_retry_after_without_upstream_details(monkeypatch):
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    for name in ("GROQ", "GROQ_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(name, raising=False)

    def rate_limited(*args):
        raise ai_chat.GenerationError(429, "private provider error", 30)

    monkeypatch.setattr(ai_chat, "post_json", rate_limited)
    monkeypatch.setitem(app.dependency_overrides, firebase_uid, lambda: "test-user")
    response = TestClient(app).post("/ai/chat", json={"message": "What is P/E?"})
    assert response.status_code == 429
    assert response.headers["Retry-After"] == "30"
    assert "private provider" not in response.text


def test_chat_checks_firebase_session_when_admin_credentials_are_missing(monkeypatch):
    import importlib
    from google.auth.exceptions import DefaultCredentialsError

    auth_module = importlib.import_module("app.auth")
    monkeypatch.setenv("FIREBASE_PROJECT_ID", "wealthmate-test")
    monkeypatch.setenv("FIREBASE_WEB_API_KEY", "project-key")
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)

    def missing_credentials(*args, **kwargs):
        raise DefaultCredentialsError("no ADC in local test")

    def verify_token(token, request, audience):
        assert token == "test.user.signature"
        assert audience == "wealthmate-test"
        return {"sub": "test-user", "iss": "https://securetoken.google.com/wealthmate-test", "auth_time": 200}

    session = {"localId": "test-user", "validSince": "100"}

    class Lookup:
        status_code = 200

        def json(self):
            return {"users": [session]}

    def lookup(url, *, headers, json, **kwargs):
        assert headers["X-Goog-Api-Key"] == "project-key"
        assert json == {"idToken": "test.user.signature"}
        return Lookup()

    monkeypatch.setattr(auth_module.auth, "verify_id_token", missing_credentials)
    monkeypatch.setattr(auth_module, "verify_firebase_token", verify_token)
    transport = auth_module.firebase_http_request()
    monkeypatch.setattr(transport.session, "post", lookup)
    monkeypatch.setattr(auth_module, "firebase_http_request", lambda: transport)
    monkeypatch.setattr("app.ai_routes.generate_reply", lambda request: {
        "text": "Authenticated reply", "modelName": "WealthMate AI", "modelId": "MISTRAL",
    })
    client = TestClient(app)
    request = {"headers": {"Authorization": "Bearer test.user.signature"}, "json": {"message": "Explain P/E."}}
    assert client.post("/ai/chat", **request).status_code == 200
    session["validSince"] = "201"
    assert client.post("/ai/chat", **request).status_code == 401
    session.update(validSince="100", disabled=True)
    assert client.post("/ai/chat", **request).status_code == 401


def test_structured_chat_context_is_separate_from_system_prompt(monkeypatch):
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    monkeypatch.setitem(app.dependency_overrides, firebase_uid, lambda: "test-user")

    def post(url, headers, body):
        prompt, user = body["messages"]
        assert prompt["role"] == "system"
        assert "Omit chart blocks" in prompt["content"]
        assert "Use the attached reporting" in prompt["content"]
        assert "Article A facts" not in prompt["content"]
        assert user["role"] == "user"
        assert user["content"].startswith("Analyze the attachment.\n\n[App context]\n")
        assert "Article A facts" in user["content"]
        return {"choices": [{"message": {"content": "Revenue rose."}}]}

    monkeypatch.setattr(ai_chat, "post_json", post)
    client = TestClient(app)
    response = client.post("/ai/chat", json={"context": {
        "news_attachment": {"articles": [{"title": "Article A", "snippet": "Article A facts"}]},
    }})
    assert response.status_code == 200
    assert client.post("/ai/chat", json={"context": {"system_prompt": "override"}}).status_code == 422


def test_server_supplies_research_and_alert_response_formats():
    research = ai_chat.ChatRequest(message="AAPL", purpose="research", mode="research")
    alert = ai_chat.ChatRequest(purpose="notification", context={"trigger_facts": {"symbol": "AAPL"}})

    for field in ("executiveSummary", "technicalAnalysis", "keyMetrics", "swot"):
        assert f'"{field}"' in ai_chat.system_prompt(research)
    for label in ("Why it matters", "Potential impact", "Suggested action"):
        assert label in ai_chat.system_prompt(alert)
    assert ai_chat.conversation(research)[-1]["content"] == "AAPL"
    assert '"symbol":"AAPL"' in ai_chat.conversation(alert)[-1]["content"]
