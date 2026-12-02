"""Translate provider streams into the authenticated mobile chat event format."""

import logging
import re
from json import dumps, loads
from uuid import uuid4

import requests

from .ai_chat import (
    MODEL_NAMES, PROVIDER_ERRORS, TIMEOUT, ChatReply, GenerationError, check_response,
    final_error, gemini_sources, model_settings, prepare_turn, provider_error, provider_request,
    source_links, text_parts,
)
from .ai_market import MarketGrounding

logger = logging.getLogger(__name__)
MAX_TOOL_ROUNDS = 2
NEWS_INTENT = re.compile(r"\b(news|headlines?|reports?|why|what happened|what's happening)\b", re.IGNORECASE)


def event(kind, data):
    return f"event: {kind}\ndata: {dumps(data, ensure_ascii=False)}\n\n"


def provider_events(url, headers, body):
    with requests.post(url, headers={**headers, "Accept": "text/event-stream"}, json=body,
                       timeout=TIMEOUT, allow_redirects=False, stream=True) as response:
        check_response(response)
        data = []
        for line in response.iter_lines(chunk_size=64):
            if line.startswith(b"data:"):
                data.append(line[5:].lstrip())
            elif not line and data:
                yield decode_event(data)
                data.clear()
        if data:
            yield decode_event(data)


def decode_event(lines):
    raw = b"\n".join(lines)
    if raw == b"[DONE]":
        return None
    payload = loads(raw)
    if not isinstance(payload, dict) or payload.get("error"):
        raise GenerationError(502, "Provider stream failed")
    return payload


def openai_round(url, headers, body):
    calls = {}
    finished = False
    for packet in provider_events(url, headers, body):
        if packet is None:
            finished = True
            break
        choices = packet.get("choices") or []
        if not choices:
            continue
        choice = choices[0]
        delta = choice.get("delta") or {}
        for call in delta.get("tool_calls") or []:
            index = call.get("index", 0)
            if index not in calls and len(calls) >= 5:
                raise GenerationError(502, "Too many market tool calls")
            previous = calls.setdefault(index, {"type": "function", "function": {"name": "", "arguments": ""}})
            if call.get("id"):
                previous["id"] = call["id"]
            function = call.get("function") or {}
            previous["function"]["name"] += function.get("name") or ""
            previous["function"]["arguments"] += function.get("arguments") or ""
        content = text_parts(delta.get("content"))
        if content and not calls:
            yield content
        if choice.get("finish_reason"):
            finished = True
    if not finished:
        raise GenerationError(502, "Provider stream ended early")
    return [calls[index] for index in sorted(calls)], []


def gemini_round(url, headers, body):
    parts = []
    sources = []
    finished = False
    for packet in provider_events(url, headers, body):
        if packet is None:
            finished = True
            break
        for candidate in (packet.get("candidates") or [])[:1]:
            for part in (candidate.get("content") or {}).get("parts") or []:
                parts.append(part)
                if part.get("text") and not part.get("thought") and not part.get("functionCall"):
                    yield part["text"]
            sources.extend(gemini_sources(candidate))
            if candidate.get("finishReason"):
                finished = True
    if not finished:
        raise GenerationError(502, "Provider stream ended early")
    return (parts if any(part.get("functionCall") for part in parts) else []), sources


def agent_round(url, headers, body):
    sources = []
    has_text = False
    finished = False
    for packet in provider_events(url, headers, body):
        if packet is None:
            finished = True
            break
        kind = packet.get("type") or ""
        if kind == "conversation.response.done":
            finished = True
        elif kind.endswith(".error"):
            raise GenerationError(502, "Provider stream failed")
        elif kind in {"message.output.delta", "message.output"} and packet.get("role") == "assistant":
            content = packet.get("content")
            if isinstance(content, list):
                sources.extend(source_links(
                    part for part in content if isinstance(part, dict) and part.get("type") == "tool_reference"
                ))
            text = text_parts(content)
            if text and (kind == "message.output.delta" or not has_text):
                has_text = True
                yield text
    if not finished:
        raise GenerationError(502, "Provider stream ended early")
    return [], sources


def append_tool_results(provider, body, calls, market):
    if provider == "GEMINI":
        responses = []
        function_parts = [part for part in calls if part.get("functionCall")]
        if len(function_parts) > 5:
            raise GenerationError(502, "Too many market tool calls")
        for part in function_parts:
            call = part["functionCall"]
            name = call.get("name", "")
            response = {"name": name, "response": {"market_data": market.call(name, call.get("args"))}}
            if call.get("id"):
                response["id"] = call["id"]
            responses.append({"functionResponse": response})
        body["contents"].extend([{"role": "model", "parts": calls}, {"role": "user", "parts": responses}])
        return

    tool_messages = []
    for call in calls:
        call.setdefault("id", uuid4().hex[:9])
        function = call["function"]
        name = function["name"]
        try:
            args = loads(function["arguments"] or "{}")
        except ValueError:
            args = None
        tool_messages.append({"role": "tool", "name": name, "tool_call_id": call["id"],
                              "content": dumps(market.call(name, args), ensure_ascii=False)})
    body["messages"].extend([{"role": "assistant", "tool_calls": calls}, *tool_messages])


def provider_deltas(provider, key, request, prompt, turns, tools, market):
    url, headers, body = provider_request(provider, request, key, prompt, turns, tools=tools, stream=True)
    adapter = gemini_round if provider == "GEMINI" else agent_round if url.endswith("/conversations") else openai_round
    any_text = False
    sources = []
    for round_index in range(MAX_TOOL_ROUNDS + 1):
        iterator = adapter(url, headers, body)
        # A provider stream is always closed when a mobile client leaves.
        try:
            while True:
                text = next(iterator)
                any_text = any_text or bool(text.strip())
                yield text
        except StopIteration as result:
            calls, citations = result.value
        finally:
            iterator.close()
        sources.extend(citations)
        if not calls:
            return sources
        if not tools or any_text or round_index == MAX_TOOL_ROUNDS:
            raise GenerationError(502, "Market tool round did not finish")
        append_tool_results(provider, body, calls, market)
        if round_index == MAX_TOOL_ROUNDS - 1:
            if provider == "GEMINI":
                body["toolConfig"] = {"functionCallingConfig": {"mode": "NONE"}}
            else:
                body["tool_choice"] = "none"


def stream_events(request):
    yield event("status", {"message": "Preparing your reply"})
    market = MarketGrounding()
    turns, prompt, tools = prepare_turn(request, market)
    if tools:
        prompt += ("\nUse supplied database figures when present. Call a market tool when the user requests "
                   "asset-specific figures or news missing from the supplied data. Compare assets with separate currencies.")
        yield event("status", {"message": "Checking market data"})
    failures = []
    for provider, key in model_settings(request):
        parts = []
        iterator = provider_deltas(provider, key, request, prompt, turns, tools, market)
        try:
            while True:
                delta = next(iterator)
                if not delta or (not parts and not delta.strip()):
                    continue
                parts.append(delta)
                yield event("delta", {"text": delta})
        except StopIteration as result:
            if parts:
                sources = list(result.value)
                if NEWS_INTENT.search(request.message):
                    sources.extend(source_links({"title": item["title"], "url": item["link"]}
                                                for item in market.articles.values()))
                sources = list({source.link: source for source in sources}.values())[:8]
                reply = ChatReply(text="".join(parts).strip(), modelId=provider,
                                  modelName=MODEL_NAMES[provider], groundingSources=sources)
                yield event("done", reply.model_dump())
                return
            failures.append(GenerationError(502, "Provider returned an empty response"))
        except PROVIDER_ERRORS as error:
            failures.append(provider_error(error))
            if parts:
                yield event("error", {"status": 502, "detail": "The response was interrupted."})
                return
        finally:
            iterator.close()
        logger.warning("AI streaming provider %s failed with status %s", provider, failures[-1].status)
    error = final_error(request, failures)
    yield event("error", {"status": error.status, "detail": error.detail, "retry_after": error.retry_after})
