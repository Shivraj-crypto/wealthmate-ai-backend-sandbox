from apscheduler.executors.pool import ThreadPoolExecutor
from apscheduler.schedulers.background import BackgroundScheduler

from .services.derivative_ingestion import ingest_nse_derivatives, ingest_yahoo_derivatives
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

    scheduler.start()
    print("Scheduler started")


def stop_scheduler():
    scheduler.shutdown()
    print("Scheduler stopped")
