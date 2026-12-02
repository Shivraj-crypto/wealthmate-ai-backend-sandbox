import logging
import os
from json import JSONDecodeError, loads
from typing import Annotated, Literal
from urllib.parse import urlparse

import requests
from pydantic import BaseModel, ConfigDict, Field, JsonValue, StringConstraints, model_validator

from .ai_prompts import system_prompt

logger = logging.getLogger(__name__)

Model = Literal["MISTRAL", "GROQ", "GEMINI"]
MODELS = ("MISTRAL", "GROQ", "GEMINI")
MODEL_NAMES = {"MISTRAL": "WealthMate AI", "GROQ": "GPT OSS 120B", "GEMINI": "Gemini 3 Flash"}
TOKEN_LIMITS = {"normal": 240, "think_deep": 1200, "search_internet": 240, "research": 3000}
MISTRAL_URL = "https://api.mistral.ai/v1"
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/gemini-3-flash-preview:generateContent"
TIMEOUT = (4, 16)

ChatText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=12000)]


class Turn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["user", "assistant"]
    content: ChatText


class ImageAttachment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mime_type: Literal["image/jpeg", "image/png", "image/webp", "image/heic", "image/heif", "image/gif"]
    data: Annotated[str, StringConstraints(min_length=4, max_length=8_000_000, pattern=r"^[A-Za-z0-9+/]+={0,2}$")]


class ChatContext(BaseModel):
    model_config = ConfigDict(extra="forbid")
    currency: Annotated[str, StringConstraints(max_length=12)] | None = None
    topics: list[Literal["stocks", "portfolio", "news", "finance"]] = Field(default_factory=list, max_length=4)
    quotes: list[dict[str, JsonValue]] = Field(default_factory=list, max_length=40)
    unavailable_symbols: list[str] = Field(default_factory=list, max_length=40)
    suggested_symbols: list[str] = Field(default_factory=list, max_length=8)
    reporting: list[dict[str, JsonValue]] = Field(default_factory=list, max_length=8)
    web_results: list[dict[str, JsonValue]] = Field(default_factory=list, max_length=5)
    news_attachment: dict[str, JsonValue] | None = None
    asset_attachment: dict[str, JsonValue] | None = None
    calculator: dict[str, JsonValue] | None = None
    portfolio: dict[str, JsonValue] | None = None
    trade: dict[str, JsonValue] | None = None
    research_quote: dict[str, JsonValue] | None = None
    trigger_facts: JsonValue | None = None

    @model_validator(mode="after")
    def limit_context(self):
        if len(self.model_dump_json()) > 64000:
            raise ValueError("Chat context is too large.")
        return self


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message: Annotated[str, StringConstraints(strip_whitespace=True, max_length=12000)] = ""
    history: list[Turn] = Field(default_factory=list, max_length=6)
    context: ChatContext | Annotated[str, StringConstraints(max_length=32000)] | None = None
    mode: Literal["normal", "think_deep", "search_internet", "research"] = "normal"
    purpose: Literal["chat", "ticker", "research", "notification"] = "chat"
    preferred_model: Model | None = None
    image: ImageAttachment | None = None
    web_search: bool = False
    data_chart: bool = False

    @model_validator(mode="after")
    def validate_request_type(self):
        if (self.mode == "research") != (self.purpose == "research"):
            raise ValueError("Research mode requires a research request.")
        if self.image is not None and self.purpose != "chat":
            raise ValueError("Image attachments are supported in chat.")
        if not self.message:
            attached = isinstance(self.context, ChatContext) and (
                self.context.news_attachment or self.context.asset_attachment or self.context.calculator
            )
            if self.purpose == "notification" and isinstance(self.context, ChatContext):
                return self
            if self.purpose != "chat" or not (self.image or attached):
                raise ValueError("Enter a message or attach context.")
        return self


class Source(BaseModel):
    title: str
    link: str
    source: str


class ChatReply(BaseModel):
    text: str
    modelId: Model
    modelName: str
    groundingSources: list[Source] = Field(default_factory=list)


class GenerationError(Exception):
    def __init__(self, status: int, detail: str, retry_after: int | None = None):
        super().__init__(detail)
        self.status = status
        self.detail = detail
        self.retry_after = retry_after


def conversation(request):
    turns = [turn.model_dump() for turn in request.history]
    message = request.message
    if not message:
        message = {
            "notification": "Explain this alert.",
            "chat": "Explain the attached image." if request.image else "Analyze the attachment.",
        }[request.purpose]
    context = request.context
    if isinstance(context, ChatContext):
        details = context.model_dump_json(exclude_defaults=True, exclude_none=True)
    else:
        details = context.strip() if context else ""
    if details and details != "{}":
        message += "\n\n[App context]\n" + details
    if turns and turns[-1]["role"] == "user":
        turns[-1]["content"] += "\n\n" + message
    else:
        turns.append({"role": "user", "content": message})
    return turns


def post_json(url, headers, body):
    response = requests.post(url, headers=headers, json=body, timeout=TIMEOUT, allow_redirects=False)
    if not response.ok or response.is_redirect:
        retry_after = response.headers.get("Retry-After", "")
        raise GenerationError(
            response.status_code, "Provider request failed",
            int(retry_after) if retry_after.isascii() and retry_after.isdecimal() and len(retry_after) <= 6 else None,
        )
    return response.json()


def text_parts(content):
    if isinstance(content, str):
        if content.strip().startswith("[{"):
            try:
                chunks = loads(content)
            except JSONDecodeError:
                return content
            if isinstance(chunks, list) and all(isinstance(chunk, dict) and "type" in chunk for chunk in chunks):
                return text_parts(chunks)
        return content
    if isinstance(content, list):
        return "\n".join(
            part["text"] for part in content
            if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str)
        )
    return ""


def source_links(chunks):
    sources = []
    seen = set()
    for chunk in chunks:
        title, link = chunk.get("title"), chunk.get("uri") or chunk.get("url")
        if not isinstance(link, str) or link in seen:
            continue
        try:
            parsed = urlparse(link)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                continue
        except ValueError:
            continue
        seen.add(link)
        name = title if isinstance(title, str) and title.strip() else parsed.hostname
        sources.append(Source(title=name, link=link, source=name))
        if len(sources) == 8:
            break
    return sources


def choice_text(data):
    return text_parts(data["choices"][0]["message"]["content"])


def mistral(request, key, prompt, turns):
    headers = {"Authorization": f"Bearer {key}"}
    agent = os.getenv("MISTRAL_AGENT_ID", "").strip()
    limit = TOKEN_LIMITS[request.mode]
    if request.web_search and agent and request.purpose == "chat":
        inputs = [*turns[:-1], {**turns[-1], "content": prompt + "\n\n" + turns[-1]["content"]}]
        data = post_json(f"{MISTRAL_URL}/conversations", headers, {
            "agent_id": agent, "inputs": inputs, "store": False, "completion_args": {"max_tokens": limit},
        })
        output = [entry for entry in data["outputs"] if entry.get("type") == "message.output" and entry.get("role") == "assistant"]
        content = output[-1]["content"] if output else ""
        references = [
            part for part in content if isinstance(part, dict) and part.get("type") == "tool_reference"
        ] if isinstance(content, list) else []
        return text_parts(content), source_links(references)

    data = post_json(f"{MISTRAL_URL}/chat/completions", headers, {
        "model": "mistral-large-latest" if request.purpose != "chat" else "mistral-medium-latest",
        "messages": [{"role": "system", "content": prompt}, *turns],
        "max_tokens": limit,
        **({"response_format": {"type": "json_object"}} if request.purpose == "research" else {}),
    })
    return choice_text(data), []


def groq(request, key, prompt, turns):
    data = post_json(GROQ_URL, {"Authorization": f"Bearer {key}"}, {
        "model": "openai/gpt-oss-120b",
        "messages": [{"role": "system", "content": prompt}, *turns],
        "reasoning_effort": "medium" if request.mode == "think_deep" else "low",
        "max_completion_tokens": TOKEN_LIMITS[request.mode] + 768,
        **({"tools": [{"type": "browser_search"}]} if request.web_search else {}),
    })
    return choice_text(data), []


def gemini(request, key, prompt, turns):
    contents = [
        {"role": "user" if turn["role"] == "user" else "model", "parts": [{"text": turn["content"]}]}
        for turn in turns
    ]
    if request.image:
        contents[-1]["parts"].append({"inline_data": request.image.model_dump()})
    config = {
        "maxOutputTokens": TOKEN_LIMITS[request.mode] + (1024 if request.mode == "think_deep" else 0),
        "thinkingConfig": {"thinkingLevel": "LOW" if request.mode == "think_deep" else "MINIMAL"},
    }
    if request.purpose == "research" and not request.web_search:
        config["responseMimeType"] = "application/json"
    data = post_json(GEMINI_URL, {"x-goog-api-key": key}, {
        "contents": contents,
        "systemInstruction": {"parts": [{"text": prompt}]},
        "generationConfig": config,
        **({"tools": [{"google_search": {}}]} if request.web_search else {}),
    })
    candidate = data["candidates"][0]
    text = "".join(
        part.get("text", "") for part in candidate["content"]["parts"] if not part.get("thought")
    )
    sources = source_links(
        chunk["web"] for chunk in candidate.get("groundingMetadata", {}).get("groundingChunks", [])
        if isinstance(chunk.get("web"), dict)
    )
    return text, sources


def valid_output(text, purpose):
    if not text.strip():
        return None
    if purpose == "research":
        text = text.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
        if not isinstance(loads(text), dict):
            return None
    return text.strip()


def generate_reply(request: ChatRequest) -> ChatReply:
    settings = {
        "MISTRAL": (os.getenv("MISTRAL_API_KEY", "").strip(), mistral),
        "GROQ": (os.getenv("GROQ", "").strip() or os.getenv("GROQ_API_KEY", "").strip(), groq),
        "GEMINI": (os.getenv("GEMINI_API_KEY", "").strip(), gemini),
    }
    order = ("GEMINI",) if request.image else tuple(dict.fromkeys(
        provider for provider in (request.preferred_model, *MODELS) if provider
    ))
    # Prefer a tool-enabled provider when the user explicitly asks for a live search.
    if request.mode == "search_internet" and not os.getenv("MISTRAL_AGENT_ID", "").strip():
        order = tuple(sorted(order, key=lambda provider: provider == "MISTRAL"))
    turns, prompt = conversation(request), system_prompt(request)
    failures = []
    for provider in order:
        key, generate = settings[provider]
        if not key:
            continue
        try:
            text, sources = generate(request, key, prompt, turns)
            text = valid_output(text, request.purpose)
            if text:
                return ChatReply(text=text, modelId=provider, modelName=MODEL_NAMES[provider], groundingSources=sources)
            failures.append(GenerationError(502, "Provider returned an empty response"))
        except GenerationError as error:
            failures.append(error)
        except requests.Timeout:
            failures.append(GenerationError(504, "Provider timed out"))
        except (requests.RequestException, KeyError, ValueError, TypeError, IndexError, AttributeError):
            failures.append(GenerationError(502, "Provider returned an invalid response"))
        logger.warning("AI provider %s failed with status %s", provider, failures[-1].status)

    if not failures:
        raise GenerationError(503, "Image analysis is unavailable." if request.image else "Chat is unavailable.")
    limits = [error for error in failures if error.status == 429]
    if limits:
        delay = min((error.retry_after for error in limits if error.retry_after is not None), default=None)
        raise GenerationError(429, "AI is rate-limited right now. Please try again shortly.", delay)
    if all(error.status == 504 for error in failures):
        raise GenerationError(504, "The AI request timed out. Please try again.")
    raise GenerationError(503, "AI could not reply right now. Please try again.")
