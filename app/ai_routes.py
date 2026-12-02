"""Authenticated model generation for the mobile app."""

from fastapi import APIRouter, HTTPException, Response

from .auth import VerifiedUID
from .services.ai_chat import ChatReply, ChatRequest, GenerationError, generate_reply

router = APIRouter(prefix="/ai", tags=["ai"])


@router.post("/chat", response_model=ChatReply)
def chat(request: ChatRequest, response: Response, _uid: VerifiedUID):
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return generate_reply(request)
    except GenerationError as error:
        headers = {"Retry-After": str(error.retry_after)} if error.retry_after is not None else None
        raise HTTPException(error.status, error.detail, headers=headers) from error
