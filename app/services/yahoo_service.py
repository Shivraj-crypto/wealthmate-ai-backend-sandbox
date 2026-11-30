import re

from datetime import datetime, timezone

from fastapi import HTTPException
from yahooquery import Ticker


YAHOO_SYMBOL = re.compile(
    r"[A-Z.-]+|[A-Z0-9-]+(?:[.-][A-Z0-9-]+)*\.[A-Z]+|\^[A-Z0-9]+(?:-[A-Z0-9]+)*|[A-Z0-9]+[A-Z0-9.-]*=F"
)
MAX_QUOTE_BATCH = 25
BULK_QUOTE_BATCH = 250


class YahooQuoteRateLimit(RuntimeError):
    pass


def normalize_symbols(symbols):

    if isinstance(symbols, str):
        symbols = symbols.split(",")

    cleaned_symbols = []

    for symbol in symbols:
        symbol = symbol.strip()

        if symbol:
            symbol = symbol.upper()

            if symbol not in cleaned_symbols:
                cleaned_symbols.append(symbol)

    if not cleaned_symbols:
        raise HTTPException(400, "No symbols provided")

    if len(cleaned_symbols) > MAX_QUOTE_BATCH:
        raise HTTPException(400, f"Too many symbols (max {MAX_QUOTE_BATCH})")

    for symbol in cleaned_symbols:
        if not YAHOO_SYMBOL.fullmatch(symbol):
            raise HTTPException(
                400,
                f"Invalid symbol format: {symbol}"
            )

    return cleaned_symbols


def format_quote(quote):
    raw_fields = (
        "regularMarketPrice", "regularMarketChangePercent", "regularMarketTime",
    )
    result = {key: quote.get(key) for key in ("symbol", "shortName", "currency", "marketState", "quoteType")}
    for key in raw_fields:
        value = quote.get(key)
        result[key] = value.get("raw") if isinstance(value, dict) else value
    return result


def _is_rate_limited(response):
    if isinstance(response, dict):
        response = response.get("error")
    if response is None:
        return False
    message = str(response).casefold()
    return "too many requests" in message or "http 429" in message or "rate limit" in message


def get_formatted_quotes(symbols):
    symbols = normalize_symbols(symbols)
    # Keep provider timestamps as epochs instead of yahooquery's local time strings.
    try:
        data = Ticker(symbols, formatted=True, timeout=10).price
    except Exception as exc:
        if getattr(getattr(exc, "response", None), "status_code", None) == 429 or _is_rate_limited(exc):
            raise YahooQuoteRateLimit("Yahoo quote rate limit reached") from exc
        raise

    if _is_rate_limited(data):
        raise YahooQuoteRateLimit("Yahoo quote rate limit reached")
    if not isinstance(data, dict):
        return []

    results = []
    for symbol in symbols:
        quote = data.get(symbol)
        if _is_rate_limited(quote):
            raise YahooQuoteRateLimit("Yahoo quote rate limit reached")
        if isinstance(quote, dict) and quote.get("symbol") == symbol:
            results.append(format_quote(quote))
    return results


def get_bulk_quotes(symbols):
    """Use the provider's multi-symbol quote endpoint."""
    symbols = list(dict.fromkeys(symbols))
    if not symbols:
        return {}
    if len(symbols) > BULK_QUOTE_BATCH:
        raise ValueError("Yahoo quote batch is too large")
    try:
        data = Ticker(symbols, formatted=False, timeout=10).quotes
    except Exception as exc:
        if getattr(getattr(exc, "response", None), "status_code", None) == 429 or _is_rate_limited(exc):
            raise YahooQuoteRateLimit("Yahoo quote rate limit reached") from exc
        raise
    if _is_rate_limited(data) or (
        isinstance(data, dict) and any(_is_rate_limited(data.get(symbol)) for symbol in symbols)
    ):
        raise YahooQuoteRateLimit("Yahoo quote rate limit reached")
    if not isinstance(data, dict) or not any(symbol in data for symbol in symbols):
        raise ValueError("Yahoo returned no matching quote data")
    return {
        symbol: {**data[symbol], "symbol": symbol}
        for symbol in symbols if isinstance(data.get(symbol), dict) and "regularMarketPrice" in data[symbol]
    }


def get_historical_prices(symbols, period="1d", interval="5m"):

    symbols = normalize_symbols(symbols)

    ticker = Ticker(symbols)

    data = ticker.history(
        period=period,
        interval=interval
    )

    if data is None or data.empty:
        return []

    results = []

    for _, row in data.iterrows():

        symbol = row.name[0]
        recorded_at = row.name[1]

        if hasattr(recorded_at, "to_pydatetime"):
            recorded_at = recorded_at.to_pydatetime()

        if not isinstance(recorded_at, datetime):
            recorded_at = datetime.combine(
                recorded_at,
                datetime.min.time()
            )

        if recorded_at.tzinfo is None:
            recorded_at = recorded_at.replace(
                tzinfo=timezone.utc
            )

        results.append({
            "symbol": symbol,
            "price": float(row["close"]),
            "recorded_at": recorded_at,
            "interval": interval
        })

    return results