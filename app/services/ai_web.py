"""Bounded public web search for WealthMate chat."""

import logging
import os
import re
from urllib.parse import urlparse

import requests

logger = logging.getLogger(__name__)
FIRECRAWL_URL = "https://api.firecrawl.dev/v2/search"
RESULT_LIMIT = 4
PRIVATE_QUERY = re.compile(r"@|\b\d{8,}\b|\b(?:password|api key|account number|social security)\b", re.I)
WEB_TOOL = {
    "name": "search_public_web",
    "description": "Find public sources when WealthMate data and the supplied context do not answer a factual question.",
    "parameters": {
        "type": "object",
        "properties": {"query": {"type": "string", "description": "Short standalone public search terms without personal data."}},
        "required": ["query"],
    },
}


def firecrawl_key(request):
    context = request.context
    if request.purpose != "chat" or not request.message or request.image or isinstance(context, str):
        return ""
    if context and (context.portfolio or context.trade or context.calculator or context.trigger_facts):
        return ""
    if context and context.news_attachment and request.mode != "search_internet":
        return ""
    return os.getenv("FIRECRAWL_API_KEY", "").strip()


def public_search_query(arguments):
    raw = arguments.get("query") if isinstance(arguments, dict) else None
    query = " ".join(raw.split()) if isinstance(raw, str) else ""
    return query if 2 <= len(query) <= 240 and not PRIVATE_QUERY.search(query) else ""


def search_public_web(key, query):
    try:
        with requests.post(
            FIRECRAWL_URL,
            headers={"Authorization": f"Bearer {key}"},
            json={"query": query, "limit": RESULT_LIMIT, "sources": [{"type": "web"}], "timeout": 7000},
            timeout=(3, 8), allow_redirects=False,
        ) as response:
            if response.status_code != 200:
                logger.warning("Firecrawl search returned HTTP %s", response.status_code)
                return []
            payload = response.json()
        data = payload.get("data") if isinstance(payload, dict) and payload.get("success") is True else None
        results = data.get("web") if isinstance(data, dict) else None
    except (requests.RequestException, ValueError):
        logger.warning("Firecrawl search failed")
        return []

    sources = {}
    for result in results if isinstance(results, list) else []:
        url = result.get("url") if isinstance(result, dict) else None
        if not isinstance(url, str) or len(url) > 2048 or url in sources:
            continue
        try:
            parsed = urlparse(url)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
                continue
        except ValueError:
            continue
        title, snippet = result.get("title"), result.get("description")
        if not isinstance(snippet, str) or not snippet.strip():
            continue
        sources[url] = {
            "url": url, "title": title.strip()[:200] if isinstance(title, str) and title.strip() else parsed.hostname,
            "snippet": snippet.strip()[:1200],
        }
        if len(sources) == RESULT_LIMIT:
            break
    return list(sources.values())
