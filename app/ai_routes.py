"""Authenticated model generation for the mobile app."""

from math import ceil

from fastapi import APIRouter, HTTPException, Response
from fastapi.responses import StreamingResponse

from .account_routes import Database, account
from .auth import VerifiedUID
from .personal_routes import usage_snapshot
from .services.ai_chat import ChatReply, ChatRequest, GenerationError, generate_reply
from .services.ai_stream import stream_events

router = APIRouter(prefix="/ai", tags=["ai"])


def reserve_chat_prompt(db, uid):
    usage = usage_snapshot(db, account(db, uid), consume=True)
    if usage["allowed"]:
        return
    seconds = max(1, ceil(usage["remainingMs"] / 1000))
    hours, minutes = divmod(ceil(seconds / 60), 60)
    time_left = " ".join(f"{value}{unit}" for value, unit in ((hours, "h"), (minutes, "m")) if value)
    detail = f"{usage['plan'].title()} chat limit reached. Resets in {time_left}."
    raise HTTPException(429, detail, headers={"Retry-After": str(seconds), "Cache-Control": "private, no-store"})


@router.post("/chat", response_model=ChatReply)
def chat(request: ChatRequest, response: Response, uid: VerifiedUID, db: Database):
    response.headers["Cache-Control"] = "private, no-store"
    if request.purpose in {"chat", "research"}:
        reserve_chat_prompt(db, uid)
    try:
        return generate_reply(request)
    except GenerationError as error:
        headers = {"Retry-After": str(error.retry_after)} if error.retry_after is not None else None
        raise HTTPException(error.status, error.detail, headers=headers) from error


@router.post("/chat/stream", response_class=StreamingResponse)
def chat_stream(request: ChatRequest, uid: VerifiedUID, db: Database):
    if request.purpose != "chat":
        raise HTTPException(422, "Use the chat endpoint for structured requests.")
    reserve_chat_prompt(db, uid)
    return StreamingResponse(
        stream_events(request),
        media_type="text/event-stream",
        headers={"Cache-Control": "private, no-cache, no-store", "X-Accel-Buffering": "no"},
    )
