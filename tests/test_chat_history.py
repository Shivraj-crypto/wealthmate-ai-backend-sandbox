from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app import personal_routes as routes
from app.services.ai_chat import ChatRequest, conversation


@pytest.mark.parametrize("operation", ["list", "read", "save"])
def test_chat_history_requires_purple(monkeypatch, operation):
    monkeypatch.setattr(routes, "entitlement", lambda *_: {"plan": None})
    monkeypatch.setattr(routes, "lock_user", Mock())
    db, user = Mock(), SimpleNamespace(id=uuid4())
    with pytest.raises(HTTPException) as error:
        if operation == "list":
            routes.list_records("chats", db, user)
        elif operation == "read":
            routes.get_record("chats", "test-chat", db, user)
        else:
            routes.write_record(db, user, "chats", "test-chat", {"messages": []}, merge=False)
    assert error.value.status_code == 403
    db.get.assert_not_called()
    db.scalars.assert_not_called()
    db.commit.assert_not_called()


def test_chat_cap_blocks_new_records_and_allows_edits_at_capacity(monkeypatch):
    monkeypatch.setattr(routes, "entitlement", lambda *_: {"plan": "monthly"})
    lock = Mock()
    monkeypatch.setattr(routes, "lock_user", lock)
    db, user = Mock(), SimpleNamespace(id=uuid4())
    db.scalar.side_effect = [None, 20, "existing-chat", None, 19]
    with pytest.raises(HTTPException) as error:
        routes.write_record(db, user, "chats", "new-chat", {"messages": []}, merge=False)
    assert error.value.status_code == 409
    db.commit.assert_not_called()

    saved_at = datetime.now(timezone.utc)
    db.scalars.return_value.one.return_value = SimpleNamespace(
        record_id="existing-chat", data={"messages": []}, created_at=saved_at, updated_at=saved_at,
    )
    assert routes.write_record(db, user, "chats", "existing-chat", {"messages": []}, merge=True)["id"] == "existing-chat"
    db.scalars.return_value.one.return_value.record_id = "new-chat"
    assert routes.write_record(db, user, "chats", "new-chat", {"messages": []}, merge=False)["id"] == "new-chat"
    assert db.commit.call_count == 2
    assert lock.call_count == 3


def test_chat_list_is_capped_without_affecting_other_record_collections(monkeypatch):
    entitlement = Mock(return_value={"plan": "yearly"})
    monkeypatch.setattr(routes, "entitlement", entitlement)
    db, user = Mock(), SimpleNamespace(id=uuid4())
    db.scalars.return_value = []
    routes.list_records("chats", db, user)
    assert "LIMIT 20" in str(db.scalars.call_args.args[0].compile(compile_kwargs={"literal_binds": True}))
    routes.list_records("notes", db, user)
    assert "LIMIT 1000" in str(db.scalars.call_args.args[0].compile(compile_kwargs={"literal_binds": True}))
    entitlement.assert_called_once_with(db, user.id)


def test_history_character_budget_keeps_recent_context_and_full_current_message():
    current = "New question. " * 500
    request = ChatRequest(message=current, history=[
        {"role": "user", "content": "older question " * 700},
        {"role": "assistant", "content": "a" * 3000},
        {"role": "user", "content": "b" * 700},
        {"role": "assistant", "content": "c" * 800},
    ])
    assert [len(turn.content) for turn in request.history] == [2500, 700, 800]
    assert conversation(request)[-1]["content"] == current.strip()
