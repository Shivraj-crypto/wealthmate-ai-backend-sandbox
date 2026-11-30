"""Backfill and refresh chart history for each supported catalog feed."""

import argparse
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from threading import Event
from time import sleep
from urllib.error import HTTPError, URLError

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from ..database import SessionLocal
from ..models import Asset, AssetProviderSymbol, FnoContract, FnoFamily, HistorySync
from .asset_history import daily_point, save_history, save_history_rows
from .market_price_ingestion import INDIA, NEW_YORK, decimal_value, fetch_nse_session, price_value, request_json
from .mutual_fund_ingestion import MFAPI_URL
from .stock_ingestion import (
    BATCH_COOLDOWN_SECONDS, REQUEST_SPACING_SECONDS, YAHOO_HISTORY_PERIODS,
    _yfinance_mappings, yahoo_bar_price, yahoo_price_divisor,
)
from .yahoo_service import MAX_QUOTE_BATCH


logger = logging.getLogger(__name__)
HISTORY_DOWNLOAD_WORKERS = 4
HISTORY_REQUEST_SPACING_SECONDS = 0.25


def _targets(provider, interval, public_ids, limit, *, options_only=False, unchecked_only=False):
    mapping = AssetProviderSymbol
    with SessionLocal() as db:
        options = (
            select(Asset, Asset.symbol)
            .join(FnoContract, FnoContract.asset_id == Asset.id)
            .where(Asset.market == "US", Asset.category == "OPTION", Asset.exchange == "OPRA")
        )
        if options_only:
            if not public_ids:
                options = options.where(FnoContract.expiry_date >= datetime.now(NEW_YORK).date())
            queries = [options]
        elif provider == "YAHOO":
            query = _yfinance_mappings(Asset, mapping.provider_symbol).order_by(mapping.is_primary.desc(), mapping.id)
            if interval == "5m":
                query = query.where(Asset.category != "MUTUAL_FUND")
            references = (
                select(Asset, FnoFamily.reference_symbol)
                .join(FnoFamily, FnoFamily.family_asset_id == Asset.id)
                .where(Asset.market == "US", FnoFamily.reference_symbol.is_not(None))
            )
            queries = [query, references]
            # Exact option history can be requested for a contract without queueing every strike.
            if public_ids:
                queries.append(options)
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
    empty = datetime.min.replace(tzinfo=timezone.utc)
    ordered = [
        (asset, symbol, check if check and check.provider_symbol == symbol else None)
        for asset, symbol in targets.values() for check in (checks.get(asset.id),)
    ]
    if provider == "MFAPI" and not public_ids:
        ordered = [item for item in ordered if item[2] is None or not item[2].backfilled]
    if unchecked_only:
        ordered = [item for item in ordered if item[2] is None]
    ordered.sort(key=lambda item: (item[2].checked_at if item[2] else empty, item[0].id))
    return ordered[:limit]


def _record(asset, provider, symbol, interval, points, observed_at, complete):
    with SessionLocal.begin() as db:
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
    expected = {"FNO_FAMILY": "FUTURE", "OPTION": "OPTION"}.get(asset.category)
    divisor = yahoo_price_divisor(asset, symbol, metadata, expected_type=expected)
    if frame.empty or frame.index.tz is None:
        return []
    points = []
    for timestamp, raw in frame.iterrows():
        recorded = timestamp.to_pydatetime()
        close = yahoo_bar_price(raw.get("Close"), divisor)
        if recorded > observed_at or close is None:
            continue
        if interval == "5m" and recorded.timestamp() % 300:
            continue
        prices = {
            field: yahoo_bar_price(raw.get(column), divisor)
            for field, column in (("open", "Open"), ("high", "High"), ("low", "Low"), ("adjusted_close", "Adj Close"))
        }
        volume = decimal_value(str(raw.get("Volume")), scale=8, whole_digits=20)
        points.append({
            "recorded_at": recorded, "session_date": recorded.date(), "close": close,
            "volume": volume if volume is not None and volume >= 0 else None,
            **prices,
        })
    return points


def ingest_yahoo_history(interval="1d", limit=None, public_ids=(), *, options_only=False, unchecked_only=False):
    import yfinance as yf
    from yfinance.exceptions import YFException, YFPricesMissingError, YFRateLimitError

    yf.config.debug.hide_exceptions = False
    targets = _targets(
        "YAHOO", interval, public_ids, limit, options_only=options_only, unchecked_only=unchecked_only,
    )
    stopped = Event()

    def download(asset, symbol, check):
        if stopped.is_set():
            return None
        observed_at = datetime.now(timezone.utc)
        full = interval == "1d" and (check is None or not check.backfilled)
        period = (
            "5y" if full else "1mo" if interval == "1d"
            else YAHOO_HISTORY_PERIODS.get(symbol, "5d")
        )
        try:
            ticker = yf.Ticker(symbol)
            options = {"interval": interval, "auto_adjust": False, "actions": False, "timeout": 10}
            try:
                frame = ticker.history(period=period, **options)
            except YFPricesMissingError:
                if interval != "5m" or period != "5d" or asset.category == "OPTION":
                    raise
                frame = ticker.history(period="1mo", **options)
            points = _yahoo_points(asset, symbol, frame, ticker.get_history_metadata(), observed_at, interval)
        except YFRateLimitError:
            stopped.set()
            logger.warning("Yahoo rate limited %s history at %s", interval, symbol)
            return None
        except (YFException, KeyError, TypeError, ValueError, OSError) as exc:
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


def ingest_nse_history(days, public_ids=()):
    query = (
        select(Asset.id, Asset.symbol)
        .join(FnoContract, FnoContract.asset_id == Asset.id)
        .where(Asset.market == "IN", Asset.exchange == "NSE", Asset.category.in_(("OPTION", "FUTURE")))
    )
    if public_ids:
        query = query.where(Asset.public_id.in_(public_ids))
    with SessionLocal() as db:
        contracts = {symbol: asset_id for asset_id, symbol in db.execute(query)}
    if not contracts:
        return True

    observed_at = datetime.now(timezone.utc)
    local_time = observed_at.astimezone(INDIA)
    latest_report = local_time.date() - timedelta(days=local_time.hour < 18)
    written = 0
    for offset in range(days):
        session = latest_report - timedelta(days=offset)
        if session.weekday() >= 5:
            continue
        sleep(REQUEST_SPACING_SECONDS)
        try:
            report = fetch_nse_session("derivatives", session)
        except (HTTPError, URLError, OSError, ValueError) as exc:
            logger.warning("NSE chart history for %s: %s", session, exc)
            return False
        points = {}
        for row in report:
            if row.get("TradDt") != session.isoformat() or row.get("FinInstrmTp") not in ("IDO", "STO", "IDF", "STF"):
                continue
            expiry_text = row.get("FininstrmActlXpryDt") or row.get("XpryDt") or ""
            try:
                expiry = date.fromisoformat(expiry_text)
            except ValueError:
                continue
            asset_id = contracts.get(f"{row.get('TckrSymb')}:{row.get('FinInstrmId')}:{expiry}")
            close = price_value(row.get("ClsPric"))
            if asset_id is None or close is None:
                continue
            points[asset_id] = {
                "asset_id": asset_id, "provider": "NSE_FNO", "interval": "1d", "observed_at": observed_at,
                **daily_point(session, close, INDIA),
                **{field: price_value(row.get(key)) for field, key in (
                    ("open", "OpnPric"), ("high", "HghPric"), ("low", "LwPric"),
                )},
            }
        with SessionLocal.begin() as db:
            written += save_history_rows(db, [points[asset_id] for asset_id in sorted(points)])
    logger.info("NSE derivative chart history: %s daily observations written", written)
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", choices=("yahoo", "options", "mfapi", "nse"))
    parser.add_argument("--days", type=int, default=30, help="Calendar days to scan for NSE contract history")
    parser.add_argument("public_ids", nargs="*")
    parser.add_argument("--interval", choices=("1d", "5m", "both"))
    parser.add_argument("--limit", type=int)
    parser.add_argument("--unchecked-only", action="store_true", help="Resume an initial Yahoo pass without revisiting checked tickers")
    args = parser.parse_intermixed_args()
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
    if args.days < 1:
        parser.error("--days must be positive")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    public_ids = tuple(value.upper() for value in args.public_ids)
    if args.source == "nse":
        return 0 if ingest_nse_history(args.days, public_ids) else 1
    if args.source == "mfapi":
        return 0 if ingest_mfapi_history(args.limit, public_ids) else 1
    options_only = args.source == "options"
    requested = args.interval or ("1d" if options_only else "both")
    intervals = ("1d", "5m") if requested == "both" else (requested,)
    return 0 if all(
        ingest_yahoo_history(
            interval, args.limit, public_ids, options_only=options_only, unchecked_only=args.unchecked_only,
        )
        for interval in intervals
    ) else 1


if __name__ == "__main__":
    raise SystemExit(main())
