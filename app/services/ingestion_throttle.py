"""Coordinate Yahoo rate limits across the quote and history jobs."""

import logging
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

from sqlalchemy.dialects.postgresql import insert

from ..database import SessionLocal
from ..models import IngestionProviderState


logger = logging.getLogger(__name__)
YAHOO = "YAHOO"
INITIAL_BACKOFF = 300
MAX_BACKOFF = 3600
BACKOFF_RESET = timedelta(hours=2)


def retry_after_deadline(error, now):
    deadlines = []
    while error is not None:
        response = getattr(error, "response", None)
        headers = getattr(response, "headers", {})
        retry_after = headers.get("Retry-After")
        if retry_after:
            try:
                if retry_after.isascii() and retry_after.isdigit():
                    deadline = now + timedelta(seconds=int(retry_after))
                else:
                    deadline = parsedate_to_datetime(retry_after)
                    if deadline.tzinfo is None:
                        deadline = deadline.replace(tzinfo=timezone.utc)
                deadlines.append(deadline)
            except (ValueError, TypeError, OverflowError):
                pass
        error = getattr(error, "__cause__", None)
    return max(deadlines, default=now)


def yahoo_paused():
    with SessionLocal() as db:
        state = db.get(IngestionProviderState, YAHOO)
        return bool(state and state.paused_until and state.paused_until > datetime.now(timezone.utc))


def pause_yahoo(error):
    now = datetime.now(timezone.utc)
    retry_until = retry_after_deadline(error, now)
    with SessionLocal.begin() as db:
        db.execute(insert(IngestionProviderState).values(provider=YAHOO).on_conflict_do_nothing())
        state = db.get(IngestionProviderState, YAHOO, with_for_update=True)
        if state.paused_until and state.paused_until > now:
            # Concurrent requests from the same burst should not double the backoff.
            state.paused_until = max(state.paused_until, retry_until)
        else:
            backoff = INITIAL_BACKOFF
            if state.last_rate_limited_at and now - state.last_rate_limited_at < BACKOFF_RESET:
                backoff = min(max(backoff, state.backoff_seconds * 2), MAX_BACKOFF)
            state.backoff_seconds = backoff
            state.paused_until = max(now + timedelta(seconds=backoff), retry_until)

        state.last_rate_limited_at = max(state.last_rate_limited_at or now, now)
        state.rate_limit_count += 1
        paused_until = state.paused_until
    logger.warning("Yahoo rate limit detected. Quote and chart jobs paused until %s", paused_until.isoformat())
    return paused_until
