"""Backfill and refresh chart history for each supported catalog feed."""

import argparse
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Event
from time import sleep
from urllib.error import HTTPError, URLError

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from ..database import SessionLocal
from ..fixed_income import TREASURY_YIELDS
from ..models import Asset, AssetHistory, AssetProviderSymbol, FnoFamily, HistorySync
from .asset_history import INTRADAY_INTERVAL_MINUTES, daily_point, save_history
from .database_retry import retry_deadlocked_write
from .ingestion_throttle import pause_yahoo, yahoo_paused
from .market_price_ingestion import INDIA, decimal_value, price_value, request_json
from .market_sessions import SESSION_CATEGORIES
from .mutual_fund_ingestion import MFAPI_URL
from .stock_ingestion import (
    BATCH_COOLDOWN_SECONDS, REQUEST_SPACING_SECONDS, YAHOO_HISTORY_PERIODS,
    _yfinance_mappings, yahoo_bar_price, yahoo_price_divisor,
)
from .yahoo_service import MAX_QUOTE_BATCH, YAHOO_HISTORY_SESSION, YahooQuoteRateLimit, is_yahoo_transport_failure


logger = logging.getLogger(__name__)
HISTORY_DOWNLOAD_WORKERS = 4
HISTORY_REQUEST_SPACING_SECONDS = 0.25


def _thin_recent_sessions(db):
    now = datetime.now(timezone.utc)
    history = AssetHistory
    cutoff = now - timedelta(hours=36)
    latest_session = (
        select(history.asset_id.label("asset_id"), func.max(history.session_date).label("session_date"))
        .where(history.provider == "YAHOO", history.interval == "5m", history.recorded_at >= cutoff)
        .group_by(history.asset_id).subquery()
    )
    return dict(db.execute(
        select(history.asset_id, func.max(history.observed_at))
        .join(latest_session, (history.asset_id == latest_session.c.asset_id)
              & (history.session_date == latest_session.c.session_date))
        .join(Asset, history.asset_id == Asset.id)
        .where(
            history.provider == "YAHOO", history.interval == "5m",
            Asset.category.in_(SESSION_CATEGORIES),
        )
        .group_by(history.asset_id)
        .having(func.count() < 2, func.bool_and(history.provisional))
    ).all())


def _targets(provider, interval, public_ids, limit, *, unchecked_only=False):
    mapping = AssetProviderSymbol
    with SessionLocal() as db:
        if provider == "YAHOO":
            query = _yfinance_mappings(Asset, mapping.provider_symbol).order_by(mapping.is_primary.desc(), mapping.id)
            if interval == "5m":
                query = query.where(Asset.category != "MUTUAL_FUND")
            references = (
                select(Asset, FnoFamily.reference_symbol)
                .join(FnoFamily, FnoFamily.family_asset_id == Asset.id)
                .where(Asset.market == "US", Asset.is_listed.is_(True), FnoFamily.reference_symbol.is_not(None))
            )
            queries = [query, references]
        else:
            queries = [
                select(Asset, mapping.provider_symbol)
                .join(mapping, mapping.asset_id == Asset.id)
                .where(
                    Asset.category == "MUTUAL_FUND", Asset.market == "IN", Asset.currency == "INR",
                    mapping.provider == provider, mapping.is_active.is_(True), mapping.is_primary.is_(True),
                )
            ]
        targets = {}
        for query in queries:
            if public_ids:
                query = query.where(Asset.public_id.in_(public_ids))
            for asset, symbol in db.execute(query):
                targets.setdefault(asset.id, (asset, symbol))
        checks = {
            check.asset_id: check for check in db.scalars(
                select(HistorySync).where(HistorySync.provider == provider, HistorySync.interval == interval)
            )
        }
        thin = _thin_recent_sessions(db) if provider == "YAHOO" and interval == "5m" and limit and not public_ids else {}
    empty = datetime.min.replace(tzinfo=timezone.utc)
    ordered = [
        (asset, symbol, check if check and check.provider_symbol == symbol else None)
        for asset, symbol in targets.values() for check in (checks.get(asset.id),)
    ]
    if provider == "MFAPI" and not public_ids:
        ordered = [item for item in ordered if item[2] is None or not item[2].backfilled]
    if unchecked_only:
        ordered = [item for item in ordered if item[2] is None]
    def priority(item):
        asset, _, check = item
        checked_at = check.checked_at if check else empty
        thin_since = thin.get(asset.id, empty)
        return (thin_since <= checked_at, checked_at, asset.id)

    ordered.sort(key=priority)
    return ordered[:limit]


@retry_deadlocked_write
def _record(asset, provider, symbol, interval, points, observed_at, complete):
    with SessionLocal.begin() as db:
        # Acquire the parent lock before touching any sync state or candle rows.
        if db.scalar(select(Asset.id).where(Asset.id == asset.id).with_for_update(read=True, key_share=True)) is None:
            return 0
        state = insert(HistorySync).values(
            asset_id=asset.id, provider=provider, interval=interval,
            provider_symbol=symbol, checked_at=observed_at, backfilled=bool(points) and complete,
        )
        update = state.excluded
        current = db.execute(state.on_conflict_do_update(
            index_elements=[HistorySync.asset_id, HistorySync.provider, HistorySync.interval],
            set_={
                "provider_symbol": update.provider_symbol,
                "checked_at": update.checked_at,
                "backfilled": update.backfilled | (
                    HistorySync.backfilled & (HistorySync.provider_symbol == update.provider_symbol)
                ),
            },
            where=HistorySync.checked_at <= update.checked_at,
        ))
        if not current.rowcount:
            return 0
        return save_history(db, asset.id, provider, interval, points, observed_at)


def _yahoo_points(asset, symbol, frame, metadata, observed_at, interval):
    expected = "FUTURE" if asset.category == "FNO_FAMILY" else None
    divisor = yahoo_price_divisor(asset, symbol, metadata, expected_type=expected)
    if frame.empty or frame.index.tz is None:
        return []
    def price(raw):
        return yahoo_bar_price(raw, divisor, allow_signed=asset.public_id in TREASURY_YIELDS)

    points = []
    for timestamp, raw in frame.iterrows():
        recorded = timestamp.to_pydatetime()
        close = price(raw.get("Close"))
        if recorded > observed_at or close is None:
            continue
        if interval == "5m" and recorded.timestamp() % 300:
            continue
        prices = {
            field: price(raw.get(column))
            for field, column in (("open", "Open"), ("high", "High"), ("low", "Low"), ("adjusted_close", "Adj Close"))
        }
        volume = decimal_value(str(raw.get("Volume")), scale=8, whole_digits=20)
        points.append({
            "recorded_at": recorded, "session_date": recorded.date(), "close": close,
            "provisional": interval == "5m" and observed_at < recorded + timedelta(minutes=INTRADAY_INTERVAL_MINUTES),
            "volume": volume if volume is not None and volume >= 0 else None,
            **prices,
        })
    return points


def ingest_yahoo_history(interval="1d", limit=None, public_ids=(), *, unchecked_only=False):
    import yfinance as yf
    from yfinance.exceptions import YFException, YFPricesMissingError, YFRateLimitError

    if yahoo_paused():
        return False
    yf.config.debug.hide_exceptions = False
    targets = _targets(
        "YAHOO", interval, public_ids, limit, unchecked_only=unchecked_only,
    )
    stopped = Event()

    def download(asset, symbol, check):
        if stopped.is_set() or yahoo_paused():
            stopped.set()
            return None
        observed_at = datetime.now(timezone.utc)
        full = interval == "1d" and (check is None or not check.backfilled)
        period = (
            "5y" if full else "1mo" if interval == "1d"
            else YAHOO_HISTORY_PERIODS.get(symbol, "5d")
        )
        try:
            ticker = yf.Ticker(symbol, session=YAHOO_HISTORY_SESSION)
            options = {"interval": interval, "auto_adjust": False, "actions": False, "timeout": 10}
            try:
                frame = ticker.history(period=period, **options)
            except YFPricesMissingError:
                if interval != "5m" or period != "5d":
                    raise
                frame = ticker.history(period="1mo", **options)
            points = _yahoo_points(asset, symbol, frame, ticker.get_history_metadata(), observed_at, interval)
        except (YFRateLimitError, YahooQuoteRateLimit) as exc:
            stopped.set()
            pause_yahoo(exc)
            return None
        except (YFException, KeyError, TypeError, ValueError, OSError) as exc:
            if is_yahoo_transport_failure(exc):
                logger.warning("%s %s chart retry deferred to the next sweep after a Yahoo connection error", symbol, interval)
                return None
            logger.warning("%s %s chart: %s", symbol, interval, exc)
            points = []
        return points, observed_at, full

    checked = saved = 0
    with ThreadPoolExecutor(max_workers=HISTORY_DOWNLOAD_WORKERS) as downloads:
        for start in range(0, len(targets), MAX_QUOTE_BATCH):
            if start:
                sleep(BATCH_COOLDOWN_SECONDS)
            jobs = []
            for asset, symbol, check in targets[start:start + MAX_QUOTE_BATCH]:
                if stopped.is_set() or (jobs and stopped.wait(HISTORY_REQUEST_SPACING_SECONDS)):
                    break
                jobs.append((asset, symbol, downloads.submit(download, asset, symbol, check)))

            for asset, symbol, job in jobs:
                result = job.result()
                if result is not None:
                    points, observed_at, full = result
                    checked += 1
                    saved += bool(_record(asset, "YAHOO", symbol, interval, points, observed_at, full))
            logger.info("Yahoo %s chart history: %s of %s checked, %s written", interval, checked, len(targets), saved)
            if stopped.is_set():
                break
    return not stopped.is_set()


def _nav_history(symbol, today):
    if not re.fullmatch(r"[0-9]{6}", symbol):
        raise ValueError("Invalid AMFI scheme code")
    response = request_json(f"{MFAPI_URL}/{symbol}")
    if response.get("status") != "SUCCESS" or str(response.get("meta", {}).get("scheme_code")) != symbol:
        raise ValueError("MFAPI returned a mismatched scheme")
    cutoff = today - timedelta(days=366 * 5)
    points = []
    for raw in response["data"]:
        session = datetime.strptime(raw["date"], "%d-%m-%Y").date()
        if not cutoff <= session <= today:
            continue
        nav = price_value(raw["nav"])
        if nav is not None:
            points.append(daily_point(session, nav, INDIA))
    return points


def ingest_mfapi_history(limit=None, public_ids=()):
    targets = _targets("MFAPI", "1d", public_ids, limit)
    saved = 0
    for index, (asset, symbol, _) in enumerate(targets):
        if index:
            sleep(REQUEST_SPACING_SECONDS)
        observed_at = datetime.now(timezone.utc)
        try:
            points = _nav_history(symbol, observed_at.astimezone(INDIA).date())
        except HTTPError as exc:
            logger.warning("MFAPI chart history for %s returned HTTP %s", symbol, exc.code)
            if exc.code in (403, 429):
                return False
            points = []
        except (KeyError, TypeError, ValueError, URLError, OSError) as exc:
            logger.warning("MFAPI chart history for %s: %s", symbol, exc)
            points = []
        saved += bool(_record(asset, "MFAPI", symbol, "1d", points, observed_at, True))
    if targets:
        logger.info("MFAPI chart history: %s of %s funds written", saved, len(targets))
    return saved == len(targets)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", choices=("yahoo", "mfapi"))
    parser.add_argument("public_ids", nargs="*")
    parser.add_argument("--interval", choices=("1d", "5m", "both"))
    parser.add_argument("--limit", type=int)
    parser.add_argument("--unchecked-only", action="store_true", help="Resume an initial Yahoo pass without revisiting checked tickers")
    args = parser.parse_intermixed_args()
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    public_ids = tuple(value.upper() for value in args.public_ids)
    if args.source == "mfapi":
        return 0 if ingest_mfapi_history(args.limit, public_ids) else 1
    requested = args.interval or "both"
    intervals = ("1d", "5m") if requested == "both" else (requested,)
    return 0 if all(
        ingest_yahoo_history(
            interval, args.limit, public_ids, unchecked_only=args.unchecked_only,
        )
        for interval in intervals
    ) else 1


if __name__ == "__main__":
    raise SystemExit(main())
