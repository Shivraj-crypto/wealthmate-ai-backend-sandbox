"""Fetch listed U.S. option chains on demand and cache snapshots briefly."""

import logging
from collections import OrderedDict
from datetime import date, datetime, timezone
from threading import Lock
from time import monotonic

from fastapi import HTTPException
from yfinance import Ticker
from yfinance.exceptions import YFException, YFRateLimitError

from .derivative_ingestion import FAMILY_PREFIX, US_OPTION_UNDERLYINGS
from .ingestion_throttle import pause_yahoo, yahoo_paused
from .market_price_ingestion import price_value
from .yahoo_service import YAHOO_HISTORY_SESSION, YahooQuoteRateLimit


logger = logging.getLogger(__name__)
OPTION_SYMBOLS = {
    f"{FAMILY_PREFIX}{root}-OPTIONS": "^SPX" if root == "SPX" else symbol
    for root, symbol in US_OPTION_UNDERLYINGS.items()
}
CACHE_SECONDS = 300
MAX_EXPIRIES_CACHED = 12
_locks = {symbol: Lock() for symbol in OPTION_SYMBOLS.values()}
_cache = {symbol: OrderedDict() for symbol in OPTION_SYMBOLS.values()}


def _price(raw):
    price = price_value(str(raw)) if raw is not None else None
    return float(price) if price is not None else None


def _contracts(frame):
    if frame is None:
        return []
    contracts = []
    for row in frame.itertuples(index=False):
        strike = _price(row.strike)
        if strike is None or not isinstance(row.contractSymbol, str) or not row.contractSymbol:
            continue
        contracts.append({
            "symbol": row.contractSymbol,
            "strike": strike,
            "last": _price(row.lastPrice),
            "bid": _price(row.bid),
            "ask": _price(row.ask),
        })
    return sorted(contracts, key=lambda row: row["strike"])


def _fetch(symbol: str, expiry: date | None):
    ticker = Ticker(symbol, session=YAHOO_HISTORY_SESSION)
    requested = expiry.isoformat() if expiry is not None else None
    if requested is not None:
        available = ticker.options
        if not available:
            raise ValueError("Yahoo returned no option expiries")
        if requested not in available:
            raise HTTPException(404, "Option expiry not available")
        chain = ticker.option_chain(requested)
    else:
        chain = ticker.option_chain()

    calls = _contracts(chain.calls)
    puts = _contracts(chain.puts)
    if not (calls or puts):
        raise ValueError("Yahoo returned an empty option chain")
    expiries = sorted(ticker.options)
    if not expiries:
        raise ValueError("Yahoo returned no option expiries")

    underlying = chain.underlying or {}
    if underlying.get("symbol") not in (None, symbol):
        raise ValueError("Yahoo returned a different option underlying")
    return {
        "underlying_symbol": symbol,
        "underlying_price": _price(underlying.get("regularMarketPrice")),
        "currency": underlying.get("currency") or "USD",
        "expiry": requested or expiries[0],
        "expiries": expiries,
        "fetched_at": datetime.now(timezone.utc),
        "calls": calls,
        "puts": puts,
    }


def get_option_chain(symbol: str, expiry: date | None):
    cache = _cache[symbol]
    with _locks[symbol]:
        cached = cache.get(expiry)
        if cached is not None and monotonic() < cached[0]:
            cache.move_to_end(expiry)
            return cached[1]
        if yahoo_paused():
            raise HTTPException(503, "Options data temporarily unavailable")

        try:
            snapshot = _fetch(symbol, expiry)
        except (YFRateLimitError, YahooQuoteRateLimit) as exc:
            pause_yahoo(exc)
            raise HTTPException(503, "Options data temporarily unavailable") from exc
        except (YFException, OSError, ValueError, TypeError, KeyError) as exc:
            logger.warning("Options chain unavailable for %s: %s", symbol, exc)
            raise HTTPException(503, "Options data temporarily unavailable") from exc

        cache[expiry] = (monotonic() + CACHE_SECONDS, snapshot)
        cache.move_to_end(expiry)
        if len(cache) > MAX_EXPIRIES_CACHED:
            cache.popitem(last=False)
        return snapshot
