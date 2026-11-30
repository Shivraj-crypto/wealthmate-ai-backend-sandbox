"""Quote windows for exchange-traded catalog assets."""

import logging
from datetime import timedelta
from functools import lru_cache

import exchange_calendars


logger = logging.getLogger(__name__)
AFTER_CLOSE_DELAY = timedelta(minutes=20)
SESSION_CATEGORIES = frozenset({"STOCK", "ETF", "INDEX"})
EXCHANGES = {
    "ASX": "XASX", "BME": "XMAD", "BMFBOVESPA": "BVMF",
    "HKEX": "XHKG", "KRX": "XKRX", "LSE": "XLON", "MIL": "XMIL",
    "OMXCOP": "XCSE", "OMXHEX": "XHEL", "OMXSTO": "XSTO", "OSL": "XOSL",
    "SGX": "XSES", "SIX": "XSWX", "SSE": "XSHG", "TSE": "XTKS",
    "TSX": "XTSE", "TWSE": "XTAI", "XETR": "XETR",
    # The package does not ship a separate NSE calendar. Both Indian
    # cash exchanges use these regular trading hours and common holidays.
    "BSE": "XBOM", "NSE": "XBOM",
}
EURONEXT = {".PA": "XPAR", ".AS": "XAMS", ".BR": "XBRU"}


@lru_cache(maxsize=64)
def _session_window(calendar_code, minute):
    try:
        calendar = exchange_calendars.get_calendar(calendar_code, side="left")
        local_date = minute.astimezone(calendar.tz).date()
        session = calendar.date_to_session(local_date, direction="previous")
        close = calendar.session_close(session).to_pydatetime()
        if session.date() == local_date and calendar.is_open_on_minute(minute):
            return True, None
        if minute >= close + AFTER_CLOSE_DELAY:
            return False, close
        return False, None
    except (KeyError, ValueError) as exc:
        logger.warning("Calendar %s unavailable; keeping normal quote polling: %s", calendar_code, exc)
        return True, None


def quote_window(market, exchange, category, symbol, now):
    """Return whether to poll normally, and the last close if its final poll is due."""
    if category not in SESSION_CATEGORIES:
        return True, None
    if exchange == "EURONEXT":
        calendar_code = EURONEXT.get(symbol[-3:])
    elif market == "US":
        calendar_code = "XNYS"
    else:
        calendar_code = EXCHANGES.get(exchange)
    if calendar_code is None:
        return True, None
    return _session_window(calendar_code, now.replace(second=0, microsecond=0))
