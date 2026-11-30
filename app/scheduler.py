import os

from apscheduler.executors.pool import ThreadPoolExecutor
from apscheduler.schedulers.background import BackgroundScheduler

from .services.bond_ingestion import MARKETS as BOND_MARKETS, ingest_bond_prices
from .services.derivative_ingestion import ingest_nse_derivatives, ingest_yahoo_derivatives
from .services.history_ingestion import ingest_mfapi_history, ingest_yahoo_history
from .services.market_price_ingestion import NEW_YORK
from .services.mutual_fund_ingestion import INDIA, ingest_latest_navs
from .services.stock_ingestion import ingest_current_prices, ingest_historical_prices


scheduler = BackgroundScheduler(executors={"yahoo": ThreadPoolExecutor(1)})


def start_scheduler():
    scheduler.add_job(
        ingest_current_prices,
        "interval",
        minutes=30,
        id="current_prices",
        replace_existing=True,
        max_instances=1,
        executor="yahoo",
        misfire_grace_time=1800,
    )

    scheduler.add_job(
        ingest_historical_prices,
        "interval",
        days=1,
        id="historical_prices",
        executor="yahoo",
        misfire_grace_time=1800,
        replace_existing=True,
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

    scheduler.add_job(
        ingest_nse_derivatives,
        "cron",
        day_of_week="mon-fri",
        hour=18,
        minute=30,
        timezone=INDIA,
        id="india_derivatives",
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
        ingest_yahoo_history,
        "interval",
        kwargs={"interval": "1d", "limit": 25, "options_only": True},
        hours=1,
        id="us_option_history",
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

    scheduler.start()
    print("Scheduler started")


def stop_scheduler():
    scheduler.shutdown()
    print("Scheduler stopped")
