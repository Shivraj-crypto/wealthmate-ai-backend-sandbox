from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app import ai_routes, personal_routes
from app.auth import firebase_uid
from app.main import app


class UsageDB:
    def __init__(self):
        self.row = None

    def get(self, model, key):
        return self.row

    def add(self, row):
        self.row = row

    def commit(self):
        pass


@pytest.mark.parametrize("plan, store_plan, limit, hours", [
    ("free", None, 5, 48), ("purple", "monthly", 10, 24),
])
def test_chat_quota_and_reset(monkeypatch, plan, store_plan, limit, hours):
    now = datetime(2026, 12, 4, tzinfo=timezone.utc)
    monkeypatch.setattr(personal_routes, "datetime", SimpleNamespace(now=lambda _: now))
    monkeypatch.setattr(personal_routes, "entitlement", lambda *_: {"plan": store_plan})
    monkeypatch.setattr(personal_routes, "lock_user", lambda *_: None)
    db, user = UsageDB(), SimpleNamespace(id=uuid4())

    assert personal_routes.usage_snapshot(db, user)["remainingMessages"] == limit
    for count in range(1, limit + 1):
        result = personal_routes.usage_snapshot(db, user, consume=True)
        assert result["allowed"] and result["remainingMessages"] == limit - count
        assert (result["plan"], result["limit"], result["windowHours"]) == (plan, limit, hours)
    result = personal_routes.usage_snapshot(db, user, consume=True)
    assert not result["allowed"] and result["remainingMs"] == hours * 3600000
    assert db.row.count == limit

    now += timedelta(hours=hours, microseconds=-1000)
    assert not personal_routes.usage_snapshot(db, user)["allowed"]
    now += timedelta(microseconds=1000)
    assert personal_routes.usage_snapshot(db, user)["remainingMessages"] == limit
    assert personal_routes.usage_snapshot(db, user, consume=True)["remainingMessages"] == limit - 1
    assert db.row.window_start == now


@pytest.mark.parametrize("path, payload", [
    ("/ai/chat", {"message": "Explain volume."}),
    ("/ai/chat", {"message": "AAPL", "purpose": "research", "mode": "research"}),
    ("/ai/chat/stream", {"message": "Explain volume."}),
])
def test_quota_rejects_generation_before_calling_a_model(monkeypatch, path, payload):
    monkeypatch.setitem(app.dependency_overrides, firebase_uid, lambda: "test-user")
    monkeypatch.setattr(ai_routes, "account", lambda *_: SimpleNamespace(id=uuid4()))
    monkeypatch.setattr(ai_routes, "usage_snapshot", lambda *_, consume: {
        "allowed": False, "plan": "purple", "remainingMs": 180000,
    })

    def unexpected_provider(*_):
        pytest.fail("An exhausted account reached model generation")

    monkeypatch.setattr(ai_routes, "generate_reply", unexpected_provider)
    monkeypatch.setattr(ai_routes, "stream_events", unexpected_provider)
    response = TestClient(app).post(path, json=payload)
    assert response.status_code == 429
    assert response.headers["Retry-After"] == "180"
    assert response.json()["detail"] == "Purple chat limit reached. Resets in 3m."


def test_legacy_preflight_reports_projected_usage_without_consuming(monkeypatch):
    db = UsageDB()
    monkeypatch.setattr(personal_routes, "entitlement", lambda *_: {"plan": None})
    user = SimpleNamespace(id=uuid4())
    assert personal_routes.check_legacy_usage(db, user)["remainingMessages"] == 4
    assert db.row is None
