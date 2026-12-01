"""Fetch one news page at a time from Massive and Marketaux."""

import os
from dataclasses import dataclass
from datetime import timedelta

import requests


NEWS_FEED_SIZE = 100


@dataclass(frozen=True)
class NewsProvider:
    name: str
    market: str
    page_size: int
    request_limit: int
    request_window: timedelta
    cooldown: timedelta
    refresh_minutes: int

    @property
    def token(self):
        return os.getenv(f"{self.name}_API_KEY") or (
            os.getenv("MARKETAUX_API_TOKEN") if self.name == "MARKETAUX" else None
        )


PROVIDERS = {
    "massive": NewsProvider("MASSIVE", "US", NEWS_FEED_SIZE, 1, timedelta(minutes=1), timedelta(minutes=5), 60),
    "marketaux": NewsProvider("MARKETAUX", "IN", 3, 100, timedelta(hours=24), timedelta(minutes=2), 30),
}


class NewsProviderError(RuntimeError):
    def __init__(self, message, response=None, *, retryable=False):
        super().__init__(message)
        self.response = response
        self.retryable = retryable


def fetch_news_page(client, provider, token, page, cutoff):
    if provider.market == "US":
        url = "https://api.massive.com/v2/reference/news"
        params = {"sort": "published_utc", "order": "desc", "limit": provider.page_size}
        headers = {"Authorization": f"Bearer {token}"}
        results_key = "results"
    else:
        url = "https://api.marketaux.com/v1/news/all"
        params = {
            "api_token": token,
            "countries": "in",
            "language": "en",
            "filter_entities": "true",
            "must_have_entities": "true",
            "limit": provider.page_size,
            "page": page,
            "published_before": cutoff.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        headers = {}
        results_key = "data"
    try:
        response = client.get(
            url, params=params, headers={"Accept": "application/json", **headers},
            timeout=15, allow_redirects=False,
        )
    except requests.Timeout:
        # A request exception can include Marketaux's query-string credential.
        raise NewsProviderError("request timed out", retryable=True) from None
    except requests.exceptions.SSLError:
        raise NewsProviderError("TLS handshake failed") from None
    except requests.ConnectionError:
        raise NewsProviderError("connection failed", retryable=True) from None
    except requests.RequestException:
        raise NewsProviderError("request failed") from None
    if response.status_code != 200:
        raise NewsProviderError(f"HTTP {response.status_code}", response, retryable=500 <= response.status_code < 600)
    try:
        body = response.json()
    except ValueError:
        raise NewsProviderError("invalid JSON response") from None
    if not isinstance(body, dict):
        raise NewsProviderError("invalid response")
    if results_key not in body and provider.market == "US" and body.get("count") == 0:
        return []
    rows = body.get(results_key)
    if not isinstance(rows, list):
        raise NewsProviderError("article list missing in the response")
    return rows
