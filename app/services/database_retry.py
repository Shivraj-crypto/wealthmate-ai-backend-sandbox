"""Retry write transactions that PostgreSQL rolls back during a deadlock."""

import logging
from functools import wraps
from time import sleep

from sqlalchemy.exc import DBAPIError


logger = logging.getLogger(__name__)


def retry_deadlocked_write(write):
    @wraps(write)
    def run(*args, **kwargs):
        for attempt in range(3):
            try:
                return write(*args, **kwargs)
            except DBAPIError as exc:
                if getattr(exc.orig, "pgcode", None) != "40P01":
                    raise
                if attempt == 2:
                    raise RuntimeError(f"{write.__name__} could not commit after three PostgreSQL deadlocks") from None
                logger.warning("Retrying %s after a PostgreSQL deadlock", write.__name__)
                sleep(0.1 * (attempt + 1))

    return run
