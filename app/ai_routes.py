"""Authenticated model generation for the mobile app."""

from fastapi import APIRouter, HTTPException, Response
from fastapi.responses import StreamingResponse

from .auth import VerifiedUID
from .services.ai_chat import ChatReply, ChatRequest, GenerationError, generate_reply
from .services.ai_stream import stream_events

router = APIRouter(prefix="/ai", tags=["ai"])


@router.post("/chat", response_model=ChatReply)
def chat(request: ChatRequest, response: Response, _uid: VerifiedUID):
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return generate_reply(request)
    except GenerationError as error:
        headers = {"Retry-After": str(error.retry_after)} if error.retry_after is not None else None
        raise HTTPException(error.status, error.detail, headers=headers) from error


@router.post("/chat/stream", response_class=StreamingResponse)
def chat_stream(request: ChatRequest, _uid: VerifiedUID):
    if request.purpose != "chat":
        raise HTTPException(422, "Use the chat endpoint for structured requests.")
    return StreamingResponse(
        stream_events(request),
        media_type="text/event-stream",
        headers={"Cache-Control": "private, no-cache, no-store", "X-Accel-Buffering": "no"},
    )
