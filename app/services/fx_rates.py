"""Cache the app's USD/INR conversion rates in the market backend."""

from math import isfinite
from threading import Lock
from time import monotonic

from curl_cffi.requests.exceptions import RequestException

from .ingestion_throttle import pause_yahoo, yahoo_paused
from .yahoo_service import YahooQuoteRateLimit, get_bulk_quotes

_lock = Lock()
_rates = None
_next_poll = 0.0


def get_fx_rates():
    global _rates, _next_poll
    with _lock:
        now = monotonic()
        if now < _next_poll or yahoo_paused():
            return _rates
        _next_poll = now + 60
        try:
            quote = get_bulk_quotes(["INR=X"]).get("INR=X", {})
            rate = float(quote["regularMarketPrice"])
        except YahooQuoteRateLimit as error:
            pause_yahoo(error)
            return _rates
        except (KeyError, TypeError, ValueError, RuntimeError, OSError, RequestException):
            return _rates
        if isfinite(rate) and rate > 0:
            _rates = {"USD-INR": rate, "INR-USD": 1 / rate}
            _next_poll = now + 1800
        return _rates
