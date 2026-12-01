"""Read asset profiles from PostgreSQL and refresh them from Yahoo when needed."""

import logging
from datetime import datetime, timedelta, timezone
from threading import Lock
from time import monotonic

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from yahooquery import Ticker
from yahooquery.session_management import setup_session

from ..models import AssetHistory, AssetProfile, AssetProviderSymbol
from .ingestion_throttle import YAHOO, pause_yahoo, yahoo_paused
from .market_price_ingestion import decimal_value
from .stock_ingestion import yahoo_price_divisor
from .yahoo_service import YahooQuoteRateLimit, YahooSession, _is_rate_limited


logger = logging.getLogger(__name__)
PROFILE_TTL = timedelta(days=1)
FIRM_LOOKBACK = timedelta(days=90)
RATING_BANDS = (
    ("strong_buy", "strongBuy"), ("buy", "buy"), ("hold", "hold"), ("sell", "sell"), ("strong_sell", "strongSell"),
)
REFRESH_INTERVAL = 3
refresh_lock = Lock()
next_refresh = 0.0


def text_field(raw, limit):
    return raw.strip()[:limit] or None if isinstance(raw, str) else None


def count_field(raw):
    return raw if type(raw) is int and 0 < raw < 2**31 else None


def read_recent_firm_ratings(raw, now):
    cutoff = (now - FIRM_LOOKBACK).timestamp()
    latest = now.timestamp()
    module = raw.get("upgradeDowngradeHistory")
    history = module.get("history") if isinstance(module, dict) else None
    if not isinstance(history, list):
        return {}

    firms = {}
    for entry in history:
        if not isinstance(entry, dict):
            continue
        timestamp = entry.get("epochGradeDate")
        if isinstance(timestamp, str):
            try:
                as_of = datetime.fromisoformat(timestamp)
            except ValueError:
                continue
            if as_of.tzinfo is None:
                as_of = as_of.replace(tzinfo=timezone.utc)
            timestamp = as_of.timestamp()
        firm = text_field(entry.get("firm"), 150)
        if firm and type(timestamp) in (int, float) and cutoff <= timestamp <= latest:
            firm = " ".join(firm.split())
            key = firm.casefold()
            rating = text_field(entry.get("toGrade"), 80)
            previous = firms.get(key)
            if previous is None or timestamp > previous[0] or (timestamp == previous[0] and not previous[2] and rating):
                firms[key] = (timestamp, firm, rating)
    return {firm: rating for _, firm, rating in sorted(firms.values(), key=lambda entry: entry[1].casefold())}


def read_rating_breakdown(raw):
    module = raw.get("recommendationTrend")
    trend = module.get("trend") if isinstance(module, dict) else None
    if not isinstance(trend, list):
        return {}
    current = next((row for row in trend if isinstance(row, dict) and row.get("period") == "0m"), {})
    counts = {key: current.get(field) for key, field in RATING_BANDS}
    if any(type(count) is not int or not 0 <= count < 2**31 for count in counts.values()):
        return {}
    return counts if any(counts.values()) else {}


def parse_profile(raw, category):
    profile = raw.get("assetProfile") or raw.get("summaryProfile") or {}
    fund = (raw.get("fundProfile") or {}).get("fundSummary") or {}
    detail = raw.get("summaryDetail") or {}
    financial = raw.get("financialData") or {}
    price = raw.get("price") or {}
    cap = decimal_value(detail.get("marketCap", price.get("marketCap")), 2, 24)
    trailing_pe = decimal_value(detail.get("trailingPE"), 6, 12)
    dividend_yield = decimal_value(detail.get("dividendYield"), 8, 10)
    mean = key = count = firm_ratings = rating_breakdown = None
    if category == "STOCK":
        firm_ratings = read_recent_firm_ratings(raw, datetime.now(timezone.utc))
        rating_breakdown = read_rating_breakdown(raw)
        mean = decimal_value(financial.get("recommendationMean"), 2, 1)
        if mean is not None and not 1 <= mean <= 5:
            mean = None
        key = text_field(financial.get("recommendationKey"), 24)
        if key not in ("strong_buy", "buy", "hold", "sell", "strong_sell"):
            key = None
        count = count_field(financial.get("numberOfAnalystOpinions"))
        if mean is None and key is None and rating_breakdown:
            count = count_field(sum(rating_breakdown.values()))
            if count:
                score = sum(i * value for i, value in enumerate(rating_breakdown.values(), 1))
                mean = decimal_value(score / count, 2, 1)
    return {
        "description": text_field(profile.get("longBusinessSummary") or fund.get("longBusinessSummary"), 16000),
        "sector": text_field(profile.get("sector"), 100),
        "industry": text_field(profile.get("industry"), 150),
        # Yahoo reports market capitalization in major currency units, even for GBp quotes.
        "market_cap": cap if cap is not None and cap > 0 else None,
        "trailing_pe": trailing_pe,
        "dividend_yield": dividend_yield if dividend_yield is not None and dividend_yield >= 0 else None,
        "recommendation_mean": mean,
        "recommendation_key": key,
        "analyst_count": count if mean is not None or key else None,
        "analyst_firms": list(firm_ratings) if firm_ratings is not None else None,
        "analyst_firm_ratings": firm_ratings,
        "analyst_rating_breakdown": rating_breakdown,
    }


def fetch_profile(asset, symbol):
    modules = ["price", "summaryDetail"]
    if asset.category == "STOCK":
        modules += ["assetProfile", "financialData", "recommendationTrend", "upgradeDowngradeHistory"]
    elif asset.category in ("ETF", "MUTUAL_FUND"):
        modules += ["fundProfile", "summaryProfile"]
    with YahooSession(impersonate="chrome", timeout=(3, 6)) as session:
        setup_session(session)
        data = Ticker(symbol, formatted=False, session=session, retry=0).get_modules(modules)
    raw = data.get(symbol) if isinstance(data, dict) else None
    if _is_rate_limited(raw) or _is_rate_limited(data):
        raise YahooQuoteRateLimit("Yahoo profile rate limit reached")
    if not isinstance(raw, dict) or not isinstance(raw.get("price"), dict):
        raise ValueError("Yahoo profile did not identify the asset")
    price = raw["price"]
    if price.get("symbol") != symbol:
        raise ValueError("Yahoo returned a different asset profile")
    yahoo_price_divisor(asset, symbol, {
        "symbol": price.get("symbol"),
        "instrumentType": price.get("quoteType"),
        "exchangeName": price.get("exchange"),
        "currency": price.get("currency"),
    })
    return parse_profile(raw, asset.category)


def history_range(db, asset_id, provider):
    if not provider:
        return None, None
    series = select(AssetHistory.recorded_at).where(
        AssetHistory.asset_id == asset_id, AssetHistory.interval == "1d", AssetHistory.provider == provider,
    )
    latest = db.scalar(series.order_by(AssetHistory.recorded_at.desc()).limit(1))
    if latest is None or latest < datetime.now(timezone.utc) - timedelta(days=30):
        return None, None
    values = db.execute(
        select(
            func.max(func.coalesce(AssetHistory.high, AssetHistory.close)),
            func.min(func.coalesce(AssetHistory.low, AssetHistory.close)),
        )
        .where(
            AssetHistory.asset_id == asset_id, AssetHistory.interval == "1d", AssetHistory.provider == provider,
            AssetHistory.recorded_at >= latest - timedelta(weeks=52),
        )
    ).one()
    return tuple(values)


def get_asset_profile(db, asset):
    global next_refresh
    mapping = db.scalars(
        select(AssetProviderSymbol).where(
            AssetProviderSymbol.asset_id == asset.id, AssetProviderSymbol.is_primary.is_(True),
            AssetProviderSymbol.is_active.is_(True),
        ).order_by(AssetProviderSymbol.id)
    ).first()
    current = db.scalar(select(AssetProfile).where(AssetProfile.asset_id == asset.id))
    symbol = mapping.provider_symbol if mapping and mapping.provider == YAHOO else None
    if current and current.provider_symbol != symbol:
        current = None
    now = datetime.now(timezone.utc)
    needs_refresh = symbol and (
        current is None
        or now - current.updated_at >= PROFILE_TTL
        or (asset.category == "STOCK"
            and (current.analyst_firm_ratings is None or current.analyst_rating_breakdown is None))
    )
    if needs_refresh and monotonic() >= next_refresh and refresh_lock.acquire(blocking=False):
        try:
            if not yahoo_paused():
                next_refresh = monotonic() + REFRESH_INTERVAL
                values = fetch_profile(asset, symbol)
                values.update(provider_symbol=symbol, updated_at=now)
                statement = insert(AssetProfile).values(asset_id=asset.id, **values)
                current = db.scalars(
                    statement.on_conflict_do_update(index_elements=[AssetProfile.asset_id], set_=values)
                    .returning(AssetProfile),
                    execution_options={"populate_existing": True},
                ).one()
                db.commit()
        except YahooQuoteRateLimit as exc:
            pause_yahoo(exc)
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            logger.warning("Asset profile unavailable for %s: %s", asset.public_id, exc)
        finally:
            refresh_lock.release()

    provider = mapping.provider if mapping else None
    high, low = history_range(db, asset.id, provider)
    fields = (
        "description", "sector", "industry", "market_cap", "trailing_pe", "dividend_yield",
        "recommendation_mean", "recommendation_key", "analyst_count", "analyst_firms", "analyst_firm_ratings",
        "analyst_rating_breakdown",
    )
    return {
        **{field: getattr(current, field, None) for field in fields},
        "public_id": asset.public_id,
        "category": asset.category,
        "market": asset.market,
        "exchange": asset.exchange,
        "week_52_high": high,
        "week_52_low": low,
        "status": "available" if current else "pending" if symbol else "unsupported",
        "updated_at": current.updated_at if current else None,
    }
