import logging
import os
from datetime import datetime, timezone
from threading import Event, Thread

from apscheduler.executors.pool import ThreadPoolExecutor
from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from .database import engine

from .services.bond_ingestion import MARKETS as BOND_MARKETS, ingest_bond_prices
from .services.derivative_ingestion import ingest_yahoo_derivatives
from .services.history_ingestion import ingest_mfapi_history, ingest_yahoo_history
from .services.market_price_ingestion import NEW_YORK
from .services.mutual_fund_ingestion import INDIA, ingest_latest_navs
from .services.stock_ingestion import ingest_bulk_prices


logger = logging.getLogger(__name__)
INGESTION_LOCK_ID = 1447842381
LOCK_CHECK_SECONDS = 5


def _build_scheduler():
    scheduler = BackgroundScheduler(executors={
        "yahoo": ThreadPoolExecutor(1),
        "quotes": ThreadPoolExecutor(1),
    })
    scheduler.add_job(
        ingest_bulk_prices,
        "interval",
        minutes=1,
        kwargs={"market_hours": True},
        next_run_time=datetime.now(timezone.utc),
        id="current_prices",
        replace_existing=True,
        max_instances=1,
        executor="quotes",
        coalesce=True,
        misfire_grace_time=55,
    )

    scheduler.add_job(
        ingest_latest_navs,
        "cron",
        day_of_week="tue-sat",
        hour=2,
        timezone=INDIA,
        id="india_fund_navs",
        replace_existing=True,
    )

    scheduler.add_job(
        ingest_yahoo_derivatives,
        "cron",
        day_of_week="mon-fri",
        hour=21,
        timezone=NEW_YORK,
        id="us_derivatives",
        executor="yahoo",
        misfire_grace_time=1800,
        replace_existing=True,
    )

    for interval, minutes, limit in (("5m", 15, 75), ("1d", 30, 50)):
        scheduler.add_job(
            ingest_yahoo_history,
            "interval",
            kwargs={"interval": interval, "limit": limit},
            minutes=minutes,
            id=f"catalog_history_{interval}",
            replace_existing=True,
            max_instances=1,
            executor="yahoo",
            coalesce=True,
            misfire_grace_time=1800,
        )

    scheduler.add_job(
        ingest_mfapi_history,
        "cron",
        day_of_week="tue-sat",
        hour=3,
        timezone=INDIA,
        id="india_fund_history",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    for name, market in BOND_MARKETS.items():
        if os.getenv(market.path_env):
            scheduler.add_job(
                ingest_bond_prices,
                "cron",
                args=(name,),
                day_of_week="tue-sat",
                hour=6,
                timezone=market.zone,
                id=f"{name}_bond_prices",
                max_instances=1,
                replace_existing=True,
                coalesce=True,
            )

    return scheduler


def _run_scheduler(stop):
    args = {"key": INGESTION_LOCK_ID}
    while not stop.is_set():
        try:
            with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
                if connection.scalar(text("SELECT pg_try_advisory_lock(:key)"), args):
                    scheduler = None
                    try:
                        if stop.is_set():
                            return
                        scheduler = _build_scheduler()
                        scheduler.start()
                        logger.info("Ingestion scheduler started")
                        while not stop.wait(LOCK_CHECK_SECONDS):
                            connection.execute(text("SELECT 1"))
                    finally:
                        try:
                            if scheduler is not None and scheduler.running:
                                scheduler.shutdown(wait=True)
                                logger.info("Ingestion scheduler stopped")
                        finally:
                            try:
                                if not connection.invalidated:
                                    connection.execute(text("SELECT pg_advisory_unlock(:key)"), args)
                            except SQLAlchemyError:
                                connection.invalidate()
                                raise
        except SQLAlchemyError:
            logger.warning("Ingestion scheduler lost its database connection; retrying", exc_info=True)
        stop.wait(LOCK_CHECK_SECONDS)


def start_scheduler():
    stop = Event()
    worker = Thread(target=_run_scheduler, args=(stop,), name="ingestion-scheduler", daemon=True)
    worker.start()
    return stop, worker


def stop_scheduler(handle):
    stop, worker = handle
    stop.set()
    worker.join()
