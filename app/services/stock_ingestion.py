"""Refresh catalog quotes in paced batches with yfinance."""

import argparse
import logging
from collections import Counter
from datetime import datetime, timedelta, timezone
from math import isclose
from time import sleep
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from curl_cffi.requests.exceptions import RequestException
from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session, aliased

from ..database import SessionLocal
from ..fixed_income import TREASURY_YIELDS
from ..models import Asset, AssetProviderSymbol, FnoFamily, HistoricalPrice, Stock
from .asset_history import quote_point, save_history_rows
from .database_retry import retry_deadlocked_write
from .ingestion_throttle import pause_yahoo, yahoo_paused
from .market_price_ingestion import MASSIVE, NEW_YORK, decimal_value, price_value, quote_timestamp
from .market_sessions import quote_window
from .stock_symbols import get_stock_symbols
from .yahoo_service import (
    BULK_QUOTE_BATCH, MAX_QUOTE_BATCH, YAHOO_HISTORY_SESSION, YahooQuoteRateLimit,
    bulk_quote_client, get_historical_prices, is_yahoo_transport_failure,
)


logger = logging.getLogger(__name__)
REQUEST_SPACING_SECONDS = 0.5
BATCH_COOLDOWN_SECONDS = 8
YAHOO_COMMODITY_ALIASES = {"CT=F", "HO=F", "NG=F", "PA=F", "RB=F"}
# The USD Fairfax listing can go several sessions without trading.
YAHOO_HISTORY_PERIODS = {"FFH-U.TO": "1mo"}
YAHOO_INSTRUMENT_TYPES = {
    "STOCK": "EQUITY",
    "INDEX": "INDEX",
    "ETF": "ETF",
    "MUTUAL_FUND": "MUTUALFUND",
    "COMMODITY": "FUTURE",
    "CRYPTO": "CRYPTOCURRENCY",
}


def _yfinance_mappings(*columns):
    mapping = AssetProviderSymbol
    primary = aliased(AssetProviderSymbol)
    has_primary = select(primary.id).where(
        primary.asset_id == Asset.id,
        primary.provider == "YAHOO",
        primary.is_active.is_(True),
        primary.is_primary.is_(True),
    ).exists()
    return (
        select(*columns)
        .join_from(Asset, mapping, mapping.asset_id == Asset.id)
        .where(
            Asset.category.in_(YAHOO_INSTRUMENT_TYPES),
            mapping.provider == "YAHOO",
            mapping.provider_market == Asset.market,
            mapping.provider_exchange == Asset.exchange,
            or_(mapping.is_primary.is_(True), ~has_primary),
        )
    )


def yahoo_price_divisor(asset, symbol, metadata, expected_type=None):
    if metadata.get("symbol") != symbol:
        raise ValueError("Yahoo returned a different symbol")
    instrument = metadata.get("instrumentType")
    # Yahoo can classify these known rolling commodity futures as aliases.
    if asset.category == "COMMODITY" and symbol in YAHOO_COMMODITY_ALIASES and instrument == "ALTSYMBOL":
        instrument = "FUTURE"
    # Yahoo labels some NSE-listed ETFs as equities, including the BeES funds.
    if (
        instrument == "EQUITY"
        and asset.category == "ETF"
        and asset.market == "IN"
        and asset.exchange == "NSE"
        and symbol.endswith(".NS")
        and metadata.get("exchangeName") == "NSI"
    ):
        instrument = "ETF"
    if instrument != (expected_type or YAHOO_INSTRUMENT_TYPES[asset.category]):
        raise ValueError(f"unexpected Yahoo instrument type {instrument!r}")

    currency = metadata.get("currency")
    minor_units = {"GBP": {"GBp", "GBX"}, "USD": {"USX"}}
    divisor = 100 if currency in minor_units.get(asset.currency, ()) else 1
    if currency != asset.currency and divisor == 1:
        raise ValueError(f"Yahoo currency {currency!r} disagrees with {asset.currency}")

    return divisor


def yahoo_bar_price(raw, divisor, *, allow_signed=False):
    parse = decimal_value if allow_signed else price_value
    value = parse(str(raw)) if raw is not None else None
    return parse(value / divisor) if value is not None else None


def _yahoo_quote_time(raw):
    if isinstance(raw, datetime):
        if raw.tzinfo is None:
            raise ValueError("Yahoo quote timestamp has no timezone")
        raw = int(raw.timestamp())
    return quote_timestamp(raw)


def _quote_values(asset, symbol, history, metadata):
    divisor = yahoo_price_divisor(asset, symbol, metadata)

    def price(raw):
        return yahoo_bar_price(raw, divisor, allow_signed=asset.public_id in TREASURY_YIELDS)

    latest = price(metadata.get("regularMarketPrice"))
    if latest is None:
        raise ValueError("no valid regular-market price")

    timestamp = _yahoo_quote_time(metadata.get("regularMarketTime"))
    if history.empty or history.index.tz is None:
        raise ValueError("no dated Yahoo price history")
    quote_date = timestamp.astimezone(history.index.tz).date()
    prior_bars = history[history.index.date < quote_date]
    current_bars = history[history.index.date == quote_date]
    previous = price(prior_bars.iloc[-1].get("Close")) if not prior_bars.empty else None
    day = current_bars.iloc[-1] if not current_bars.empty else {}
    change = decimal_value((latest / previous - 1) * 100, scale=6, whole_digits=6) if previous else None

    day_close = price(day.get("Close"))
    # Yahoo's history stores float32 prices while its quote metadata uses rounded decimals.
    matches_daily_close = day_close is not None and isclose(latest, day_close, rel_tol=1e-7)
    return timestamp, matches_daily_close, {
        "current_price": latest,
        "previous_close": previous,
        "change_percent": change,
        "open": price(day.get("Open")),
        "high": price(day.get("High")),
        "low": price(day.get("Low")),
        "volume": decimal_value(str(day["Volume"]), scale=8, whole_digits=20) if "Volume" in day else None,
        "market_state": metadata.get("marketState"),
    }


def _bulk_quote_values(asset, symbol, quote, *, expected_type=None):
    metadata = {
        "symbol": quote.get("symbol"),
        "instrumentType": quote.get("quoteType"),
        "exchangeName": quote.get("exchange"),
        "currency": quote.get("currency"),
    }
    divisor = yahoo_price_divisor(asset, symbol, metadata, expected_type)
    timestamp = _yahoo_quote_time(quote.get("regularMarketTime"))
    def price(raw):
        return yahoo_bar_price(raw, divisor, allow_signed=asset.public_id in TREASURY_YIELDS)

    current = price(quote.get("regularMarketPrice"))
    if current is None:
        raise ValueError("no valid regular-market price")
    previous = price(quote.get("regularMarketPreviousClose"))
    volume = quote.get("regularMarketVolume")
    market_state = quote.get("marketState")
    return timestamp, False, {
        "current_price": current,
        "previous_close": previous,
        "change_percent": decimal_value((current / previous - 1) * 100, scale=6, whole_digits=6) if previous else None,
        "open": price(quote.get("regularMarketOpen")),
        "high": price(quote.get("regularMarketDayHigh")),
        "low": price(quote.get("regularMarketDayLow")),
        "volume": decimal_value(str(volume), scale=8, whole_digits=20) if volume is not None else None,
        "market_state": market_state,
    }


def _quote_point(asset_id, price, timestamp, metadata, history=None):
    zone = history.index.tz if history is not None else None
    if zone is None:
        name = metadata.get("exchangeTimezoneName")
        if not name:
            return None
        try:
            zone = ZoneInfo(name)
        except (TypeError, ValueError, ZoneInfoNotFoundError):
            return None
    return quote_point(asset_id, price, timestamp, zone)


def _replaces_massive_close(asset, timestamp, checked_at, matches_daily_close):
    # Massive's daily bar timestamp can be 16:00 even after a 13:00 early close.
    stored = asset.quote_timestamp
    return (
        asset.market == MASSIVE.market
        and asset.category in MASSIVE.categories
        and asset.market_state == MASSIVE.market_state
        and matches_daily_close
        and checked_at >= stored
        and timestamp.astimezone(NEW_YORK).date() == stored.astimezone(NEW_YORK).date()
    )


@retry_deadlocked_write
def _save_current_prices(results, *, bulk=False, close_checks=None):
    counts = Counter()
    if not results:
        return counts
    by_mapping_id = {mapping_id: (symbol, checked_at, history, meta)
                     for mapping_id, symbol, checked_at, history, meta in results}

    with SessionLocal.begin() as db:
        rows = db.execute(
            _yfinance_mappings(Asset, AssetProviderSymbol)
            .where(AssetProviderSymbol.id.in_(by_mapping_id))
            .order_by(Asset.id)
            # These writes keep the row identity intact. Allow the history FK's KEY SHARE lock.
            .with_for_update(of=(Asset, AssetProviderSymbol), key_share=True),
        ).all()
        counts["mapping_changed"] = len(results) - len(rows)
        massive_assets = set(db.scalars(
            select(AssetProviderSymbol.asset_id).where(
                AssetProviderSymbol.asset_id.in_([asset.id for asset, _ in rows]),
                AssetProviderSymbol.provider == MASSIVE.provider,
                AssetProviderSymbol.is_primary.is_(True),
                AssetProviderSymbol.is_active.is_(True),
            )
        ))
        legacy = {}
        if not bulk:
            legacy = {
                stock.symbol: stock for stock in db.scalars(
                    select(Stock).where(Stock.symbol.in_([item[0] for item in by_mapping_id.values()]))
                    .order_by(Stock.id).with_for_update(),
                )
            }
        live_points = []
        for asset, mapping in rows:
            symbol, checked_at, history, metadata = by_mapping_id[mapping.id]
            if mapping.provider_symbol != symbol or mapping.updated_at > checked_at:
                counts["mapping_changed"] += 1
                continue

            # Oldest checks run first so the next scheduled pass resumes after an interrupted batch.
            if not bulk:
                mapping.updated_at = checked_at
            close = close_checks.get(mapping.id) if close_checks else None
            if close is not None and (
                mapping.last_polled_session_close is None or close > mapping.last_polled_session_close
            ):
                mapping.last_polled_session_close = close
            if metadata is None or (not bulk and history is None):
                counts["unavailable"] += 1
                continue
            try:
                if bulk:
                    timestamp, matches_daily_close, values = _bulk_quote_values(asset, symbol, metadata)
                else:
                    timestamp, matches_daily_close, values = _quote_values(asset, symbol, history, metadata)
            except (TypeError, ValueError) as exc:
                counts["invalid"] += 1
                logger.warning("%s: %s", asset.public_id, exc)
                continue
            if asset.quote_timestamp == timestamp and asset.ingested_at and asset.ingested_at > checked_at:
                counts["kept_newer"] += 1
                continue
            if asset.quote_timestamp is not None and timestamp < asset.quote_timestamp:
                if asset.id not in massive_assets or not _replaces_massive_close(
                    asset, timestamp, checked_at, matches_daily_close,
                ):
                    counts["kept_newer"] += 1
                    continue
                counts["same_session"] += 1

            sparse_quote = symbol in YAHOO_HISTORY_PERIODS and checked_at - timestamp > timedelta(days=7)
            status = "STALE" if sparse_quote else "AVAILABLE"
            if (
                bulk and mapping.is_primary and mapping.is_active
                and asset.quote_timestamp == timestamp and asset.quote_status == status
                and all(getattr(asset, key) == value for key, value in values.items())
            ):
                counts["unchanged"] += 1
                continue

            if not mapping.is_primary or not mapping.is_active:
                mapping.updated_at = checked_at
            if not mapping.is_primary:
                db.execute(
                    update(AssetProviderSymbol)
                    .where(
                        AssetProviderSymbol.asset_id == asset.id,
                        AssetProviderSymbol.id != mapping.id,
                        AssetProviderSymbol.is_primary.is_(True),
                    )
                    .values(is_primary=False, is_active=False, updated_at=checked_at),
                )
            mapping.is_primary = True
            mapping.is_active = True

            for key, value in values.items():
                setattr(asset, key, value)
            asset.quote_status = status
            asset.quote_timestamp = timestamp
            asset.ingested_at = checked_at
            if asset.category != "MUTUAL_FUND":
                point = _quote_point(asset.id, values["current_price"], timestamp, metadata, history)
                if point is not None:
                    live_points.append(point)
            counts["saved"] += 1
            if sparse_quote:
                counts["stale"] += 1
                logger.info("%s: last available trade %s", asset.public_id, timestamp.date())

            # Keep satisfying the legacy price endpoint for its existing US tickers.
            stock = legacy.get(symbol) if asset.category == "STOCK" and asset.market == "US" else None
            if stock is not None and stock.currency == asset.currency:
                stock.current_price = float(values["current_price"])
                change = values["change_percent"]
                stock.current_change_percent = float(change / 100) if change is not None else None
                stock.price_updated_at = checked_at.replace(tzinfo=None)
        save_history_rows(db, live_points)
    return counts


def _quote_mappings(public_ids):
    mapping = AssetProviderSymbol
    query = _yfinance_mappings(
        Asset.id, Asset.public_id, Asset.market, Asset.exchange, Asset.category,
        mapping.id.label("mapping_id"), mapping.provider_symbol, mapping.last_polled_session_close,
    )
    if public_ids:
        query = query.where(Asset.public_id.in_(public_ids))
    with SessionLocal() as db:
        rows = db.execute(query.order_by(mapping.updated_at, Asset.id, mapping.id)).all()

    by_asset = {}
    for row in rows:
        by_asset.setdefault(row.id, row)
    return list(by_asset.values())


@retry_deadlocked_write
def _save_futures_quotes(targets, quotes):
    by_id = dict(targets)
    if not by_id:
        return Counter()
    counts = Counter()
    live_points = []
    with SessionLocal.begin() as db:
        rows = db.execute(
            select(Asset, FnoFamily)
            .join(FnoFamily, FnoFamily.family_asset_id == Asset.id)
            .where(FnoFamily.family_asset_id.in_(by_id))
            .order_by(Asset.id)
            .with_for_update(of=FnoFamily)
        ).all()
        for asset, family in rows:
            symbol = by_id[asset.id]
            quote = quotes.get(symbol)
            if quote is None or family.reference_symbol != symbol:
                counts["unavailable"] += 1
                continue
            try:
                timestamp, _, values = _bulk_quote_values(asset, symbol, quote, expected_type="FUTURE")
            except (TypeError, ValueError) as exc:
                logger.warning("%s: %s", asset.public_id, exc)
                counts["invalid"] += 1
                continue
            if family.reference_quote_at is not None and timestamp < family.reference_quote_at:
                counts["kept_newer"] += 1
                continue
            price = values["current_price"]
            reference_values = {
                "reference_price": price,
                "reference_previous_close": values["previous_close"],
                "reference_open": values["open"],
                "reference_day_high": values["high"],
                "reference_day_low": values["low"],
                "reference_volume": values["volume"],
                "reference_week_52_high": yahoo_bar_price(quote.get("fiftyTwoWeekHigh"), 1),
                "reference_week_52_low": yahoo_bar_price(quote.get("fiftyTwoWeekLow"), 1),
            }
            if family.reference_quote_at == timestamp:
                reference_values = {
                    key: value if value is not None else getattr(family, key)
                    for key, value in reference_values.items()
                }
                if all(getattr(family, key) == value for key, value in reference_values.items()):
                    counts["unchanged"] += 1
                    continue
            for key, value in reference_values.items():
                setattr(family, key, value)
            family.reference_currency = asset.currency
            family.reference_quote_at = timestamp
            point = _quote_point(asset.id, price, timestamp, quote)
            if point is not None:
                live_points.append(point)
            counts["saved"] += 1
        save_history_rows(db, live_points)
    return counts


def _fetch_quote_batch(fetch, batch):
    try:
        return fetch(batch)
    except RequestException as exc:
        if not is_yahoo_transport_failure(exc):
            raise
        sleep(1)
        if yahoo_paused():
            raise
        return fetch(batch)


def ingest_bulk_prices(public_ids=(), limit=None, *, market_hours=False):
    if yahoo_paused():
        return False

    ordinary = _quote_mappings(public_ids)
    close_checks = {}
    if market_hours:
        now = datetime.now(timezone.utc)
        eligible = []
        for row in ordinary:
            active, close = quote_window(row.market, row.exchange, row.category, row.provider_symbol, now)
            if active:
                eligible.append(row)
            elif close and (row.last_polled_session_close is None or row.last_polled_session_close < close):
                eligible.append(row)
                close_checks[row.mapping_id] = close
        ordinary = eligible
    query = (
        select(FnoFamily.family_asset_id, FnoFamily.reference_symbol)
        .join(Asset, Asset.id == FnoFamily.family_asset_id)
        .where(Asset.category == "FNO_FAMILY", Asset.is_listed.is_(True), FnoFamily.reference_symbol.is_not(None))
        .order_by(Asset.id)
    )
    if public_ids:
        query = query.where(Asset.public_id.in_(public_ids))
    with SessionLocal() as db:
        references = db.execute(query).all()
    symbols = list(dict.fromkeys(
        [candidate.provider_symbol for candidate in ordinary] + [symbol for _, symbol in references]
    ))[:limit]
    if not symbols:
        logger.warning("No matching Yahoo symbols for bulk quote refresh")
        return False

    counts = Counter()
    checked = failed = 0
    with bulk_quote_client() as fetch:
        for start in range(0, len(symbols), BULK_QUOTE_BATCH):
            if yahoo_paused():
                return False
            batch = symbols[start:start + BULK_QUOTE_BATCH]
            checked_at = datetime.now(timezone.utc)
            try:
                quotes = _fetch_quote_batch(fetch, batch)
            except YahooQuoteRateLimit as exc:
                pause_yahoo(exc)
                return False
            except (KeyError, TypeError, ValueError, OSError) as exc:
                failed += len(batch)
                logger.warning("Yahoo quote batch %s-%s failed; continuing: %s", start + 1, start + len(batch), exc)
                continue
            batch_set = set(batch)
            counts.update(_save_current_prices([
                (row.mapping_id, row.provider_symbol, checked_at, None, quotes.get(row.provider_symbol))
                for row in ordinary if row.provider_symbol in batch_set
            ], bulk=True, close_checks=close_checks))
            counts.update(_save_futures_quotes(
                [(asset_id, symbol) for asset_id, symbol in references if symbol in batch_set], quotes,
            ))
            checked += len(batch)
    logger.info(
        "Yahoo bulk quotes: %s checked, %s skipped after batch failure, %s saved, %s unchanged, "
        "%s kept newer, %s invalid, %s unavailable, %s mapping changed",
        checked, failed, counts["saved"], counts["unchanged"], counts["kept_newer"], counts["invalid"],
        counts["unavailable"], counts["mapping_changed"],
    )
    return bool(counts["saved"] or counts["unchanged"])


def ingest_current_prices(public_ids=(), limit=None):
    import yfinance as yf
    from yfinance.exceptions import YFRateLimitError

    if yahoo_paused():
        return False
    yf.config.debug.hide_exceptions = False
    candidates = _quote_mappings(public_ids)[:limit]
    if not candidates:
        logger.warning("No matching Yahoo mappings for the catalog refresh")
        return False

    counts = Counter()
    attempted = 0
    complete = True
    for start in range(0, len(candidates), MAX_QUOTE_BATCH):
        if start:
            sleep(BATCH_COOLDOWN_SECONDS)
        results = []
        batch = candidates[start:start + MAX_QUOTE_BATCH]
        for index, asset in enumerate(batch):
            if index:
                sleep(REQUEST_SPACING_SECONDS)
            if yahoo_paused():
                complete = False
                break
            symbol = asset.provider_symbol
            attempted += 1
            try:
                ticker = yf.Ticker(symbol, session=YAHOO_HISTORY_SESSION)
                history = ticker.history(
                    period=YAHOO_HISTORY_PERIODS.get(symbol, "5d"),
                    interval="1d", auto_adjust=False, actions=False, timeout=10,
                )
                metadata = ticker.get_history_metadata()
            except (YFRateLimitError, YahooQuoteRateLimit) as exc:
                pause_yahoo(exc)
                complete = False
                break
            except Exception as exc:
                logger.warning("%s (%s): %s", asset.public_id, symbol, exc)
                history, metadata = None, None
            results.append((asset.mapping_id, symbol, datetime.now(timezone.utc), history, metadata))
        counts.update(_save_current_prices(results))
        logger.info(
            "yfinance prices: %s of %s attempted, %s saved (%s same-session replacements, %s stale), "
            "%s kept newer, %s invalid, %s unavailable, %s mapping changed",
            attempted, len(candidates), counts["saved"], counts["same_session"], counts["stale"],
            counts["kept_newer"], counts["invalid"], counts["unavailable"], counts["mapping_changed"],
        )
        if not complete:
            break
    return complete and counts["saved"] > 0


def ingest_historical_prices():
    db: Session = SessionLocal()

    try:
        symbols = get_stock_symbols(db)

        if not symbols:
            print("No stocks found in database")
            return

        stocks = (
            db.query(Stock)
            .filter(Stock.symbol.in_(symbols))
            .all()
        )

        stock_map = {
            stock.symbol: stock
            for stock in stocks
        }

        total_updated = 0

        for i in range(0, len(symbols), 25):

            batch = symbols[i:i + 25]

            # 1D → 5m
            historical_prices_1d = get_historical_prices(
                batch,
                period="1d",
                interval="5m"
            )

            # 1W → 1h
            historical_prices_1w = get_historical_prices(
                batch,
                period="5d",
                interval="1h"
            )

            # 1M / 3M / 1Y → 1d
            historical_prices_1y = get_historical_prices(
                batch,
                period="1y",
                interval="1d"
            )

            # 5Y → 1wk
            historical_prices_5y = get_historical_prices(
                batch,
                period="5y",
                interval="1wk"
            )

            historical_prices = (
                historical_prices_1d
                + historical_prices_1w
                + historical_prices_1y
                + historical_prices_5y
            )

            for historical_price in historical_prices:

                stock = stock_map.get(
                    historical_price["symbol"]
                )

                if stock is None:
                    continue

                existing = (
                    db.query(HistoricalPrice)
                    .filter(
                        HistoricalPrice.stock_id == stock.id,
                        HistoricalPrice.recorded_at == historical_price["recorded_at"],
                        HistoricalPrice.interval == historical_price["interval"]
                    )
                    .first()
                )

                if existing is None:

                    data = HistoricalPrice(
                        stock_id=stock.id,
                        price=historical_price["price"],
                        recorded_at=historical_price["recorded_at"],
                        interval=historical_price["interval"]
                    )

                    db.add(data)
                    total_updated += 1

        # Delete historical data older than 5 years
        cutoff_date = datetime.now(timezone.utc) - timedelta(days=365 * 5)

        db.query(HistoricalPrice).filter(
            HistoricalPrice.recorded_at < cutoff_date
        ).delete(
            synchronize_session=False
        )

        db.commit()

        print(
            f"Successfully updated historical prices: "
            f"{total_updated} new records"
        )

    except Exception:
        db.rollback()
        raise

    finally:
        db.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("public_ids", nargs="*")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--from-history", action="store_true", help="Use individual Yahoo chart lookups for recovery")
    args = parser.parse_args()
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    refresh = ingest_current_prices if args.from_history else ingest_bulk_prices
    raise SystemExit(0 if refresh(tuple(symbol.upper() for symbol in args.public_ids), args.limit) else 1)
