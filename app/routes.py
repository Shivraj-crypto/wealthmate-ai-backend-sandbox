from collections import defaultdict
from datetime import date, datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, or_, select, text
from sqlalchemy.orm import Session

from .database import SessionLocal
from .fixed_income import FIXED_INCOME, TREASURY_YIELDS
from .models import Asset, AssetProviderSymbol, Bond, FnoFamily, IngestionProviderState, News, NewsAsset
from .scheduler import INGESTION_LOCK_ID
from .schemas import (
    AssetChartResponse, AssetPriceResponse, AssetProfileResponse, CatalogAssetResponse, FixedIncomeQuote,
    NewsArticle, NewsMarket, NewsPage, OptionChainResponse,
)
from .services.asset_history import CHART_RANGES, chart_history, quote_baselines
from .services.asset_profiles import get_asset_profile
from .services.fx_rates import get_fx_rates
from .services.ingestion_throttle import YAHOO
from .services.market_sessions import SESSION_CATEGORIES, quote_window
from .services.news_service import NEWS_FEED_SIZE
from .services.option_chains import OPTION_SYMBOLS, get_option_chain


router = APIRouter()


def get_db():
    with SessionLocal() as db:
        yield db


db_dependency_injection = Annotated[Session, Depends(get_db)]


def _news_articles(db, articles):
    related = {article.id: [] for article in articles}
    if related:
        rows = db.execute(
            select(NewsAsset, Asset)
            .join_from(NewsAsset, Asset, NewsAsset.asset_id == Asset.id)
            .where(NewsAsset.news_id.in_(related), Asset.is_listed.is_(True))
            .order_by(Asset.public_id)
        )
        for link, asset in rows:
            related[link.news_id].append({
                "public_id": asset.public_id, "symbol": asset.symbol, "name": asset.name,
                "market": asset.market, "exchange": asset.exchange,
                "sentiment": link.sentiment, "sentiment_reasoning": link.sentiment_reasoning,
            })
    return [{
        "id": article.id, "external_id": article.external_id, "provider": article.provider,
        "market": article.market, "title": article.title, "author": article.author,
        "description": article.description, "article_url": article.article_url,
        "image_url": article.image_url, "published_at": article.published_at,
        "publisher": {
            "name": article.publisher_name, "homepage_url": article.publisher_homepage_url,
            "logo_url": article.publisher_logo_url, "favicon_url": article.publisher_favicon_url,
        },
        "tickers": [ticker for ticker in (article.tickers or []) if isinstance(ticker, str)],
        "keywords": [keyword for keyword in (article.keywords or []) if isinstance(keyword, str)],
        "related_assets": related[article.id],
    } for article in articles]


def _news_page(db, candidates, page, limit):
    ids = candidates.subquery()
    total = db.scalar(select(func.count()).select_from(ids))
    offset = (page - 1) * limit
    articles = db.scalars(
        select(News).join_from(News, ids, ids.c.id == News.id)
        .order_by(News.published_at.desc(), News.id.desc()).offset(offset).limit(limit)
    ).all() if offset < total else []
    return {
        "items": _news_articles(db, articles), "page": page, "limit": limit,
        "total": total, "has_more": offset + len(articles) < total,
    }


NewsPageNumber = Annotated[int, Query(ge=1)]
NewsPageLimit = Annotated[int, Query(ge=1, le=NEWS_FEED_SIZE)]


@router.get("/news", response_model=NewsPage)
def market_news(
    db: db_dependency_injection, market: NewsMarket | None = None,
    page: NewsPageNumber = 1, limit: NewsPageLimit = 20,
):
    ranked = select(
        News.id, func.row_number().over(
            partition_by=News.market, order_by=(News.published_at.desc(), News.id.desc()),
        ).label("position"),
    )
    if market:
        ranked = ranked.where(News.market == market)
    news = ranked.subquery()
    return _news_page(db, select(news.c.id).where(news.c.position <= NEWS_FEED_SIZE), page, limit)


@router.get("/news/{news_id}", response_model=NewsArticle)
def news_detail(db: db_dependency_injection, news_id: int):
    article = db.get(News, news_id)
    if article is None:
        raise HTTPException(status_code=404, detail="Article not found")
    return _news_articles(db, [article])[0]


@router.get("/assets/{public_id}/news", response_model=NewsPage)
def asset_news(
    db: db_dependency_injection, public_id: str,
    page: NewsPageNumber = 1, limit: NewsPageLimit = 20,
):
    asset_id = db.scalar(select(Asset.id).where(Asset.public_id == public_id.strip().upper(), Asset.is_listed.is_(True)))
    if asset_id is None:
        raise HTTPException(status_code=404, detail="Asset not found")
    candidates = (
        select(News.id).join_from(News, NewsAsset, News.id == NewsAsset.news_id)
        .where(NewsAsset.asset_id == asset_id)
        .order_by(News.published_at.desc(), News.id.desc()).limit(NEWS_FEED_SIZE)
    )
    return _news_page(db, candidates, page, limit)


def _quote_age(timestamp, now):
    return max(0, int((now - timestamp).total_seconds())) if timestamp is not None else None


@router.get("/fx/rates")
def fx_rates():
    rates = get_fx_rates()
    if rates is None:
        raise HTTPException(503, "Currency rates unavailable")
    return rates


@router.get("/health/ingestion")
def ingestion_health(db: db_dependency_injection):
    now = datetime.now(timezone.utc)
    state = db.get(IngestionProviderState, YAHOO)
    worker_active = db.scalar(text("""
        SELECT EXISTS (
            SELECT 1 FROM pg_locks
            WHERE locktype = 'advisory' AND granted AND classid = 0 AND objid = :key
              AND objsubid = 1 AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
        )
    """), {"key": INGESTION_LOCK_ID})

    fresh = stale = missing = 0
    mappings = db.execute(
        select(Asset.market, Asset.exchange, Asset.category, Asset.quote_timestamp, AssetProviderSymbol.provider_symbol)
        .join_from(Asset, AssetProviderSymbol, AssetProviderSymbol.asset_id == Asset.id)
        .where(
            AssetProviderSymbol.provider == YAHOO,
            AssetProviderSymbol.is_primary.is_(True),
            AssetProviderSymbol.is_active.is_(True),
            Asset.category.in_(SESSION_CATEGORIES | {"CRYPTO"}),
        )
    )
    for market, exchange, category, timestamp, symbol in mappings:
        active, _ = quote_window(market, exchange, category, symbol, now)
        if not active:
            continue
        age = _quote_age(timestamp, now)
        if age is None:
            missing += 1
        elif age > 120:
            stale += 1
        else:
            fresh += 1

    return {
        "observed_at": now,
        "worker_active": bool(worker_active),
        "yahoo_rate_limited": bool(state and state.paused_until and state.paused_until > now),
        "yahoo_rate_limit_count": state.rate_limit_count if state else 0,
        "yahoo_last_rate_limited_at": state.last_rate_limited_at if state else None,
        "yahoo_paused_until": state.paused_until if state else None,
        "active_market_quotes": {"fresh": fresh, "older_than_120s": stale, "missing": missing},
    }


@router.get("/stocks_price", response_model=AssetPriceResponse)
def get_asset_price(
    db: db_dependency_injection,
    symbol: Annotated[str, Query(min_length=1, description="Catalog ID, ticker, or active provider symbol")],
):
    """Get the latest stored price and availability for a catalog asset."""
    identifier = symbol.strip().upper()
    asset = db.scalar(select(Asset).where(Asset.public_id == identifier, Asset.is_listed.is_(True)))

    if asset is None:
        provider_match = select(AssetProviderSymbol.id).where(
            AssetProviderSymbol.asset_id == Asset.id,
            AssetProviderSymbol.provider_symbol == identifier,
            AssetProviderSymbol.is_active.is_(True),
        ).exists()
        matches = db.scalars(
            select(Asset)
            .where(Asset.is_listed.is_(True), or_(Asset.symbol == identifier, provider_match))
            .order_by(Asset.public_id)
        ).all()
        if not matches:
            raise HTTPException(status_code=404, detail="Asset not found")
        if len(matches) > 1:
            raise HTTPException(status_code=409, detail={
                "message": "Use a full catalog ID to choose the listing",
                "asset_ids": [match.public_id for match in matches],
            })
        asset = matches[0]

    family = db.get(FnoFamily, asset.id) if asset.category == "FNO_FAMILY" else None
    baseline = quote_baselines(db, [asset]).get(asset.id)
    return _price_payload(asset, datetime.now(timezone.utc), family, baseline)


def _price_payload(asset, now, family=None, history_baseline=None):
    previous_close = asset.previous_close
    daily_change = asset.change_percent / 100 if asset.change_percent is not None else None
    monthly_change = None
    if asset.category == "MUTUAL_FUND" and daily_change is None:
        if previous_close is None:
            previous_close = history_baseline
        if previous_close is not None and previous_close > 0 and asset.current_price is not None:
            daily_change = (asset.current_price - previous_close) / previous_close
    if asset.category == "CRYPTO" and history_baseline is not None:
        monthly_change = (asset.current_price - history_baseline) / history_baseline
    reference_quote = None
    if family is not None and family.reference_price is not None:
        reference_close = family.reference_previous_close
        reference_change = (family.reference_price - reference_close) / reference_close if reference_close else None
        reference_quote = {
            "symbol": family.reference_symbol,
            "currency": family.reference_currency,
            "price": family.reference_price,
            "previous_close": reference_close,
            "open": family.reference_open,
            "day_high": family.reference_day_high,
            "day_low": family.reference_day_low,
            "volume": family.reference_volume,
            "week_52_high": family.reference_week_52_high,
            "week_52_low": family.reference_week_52_low,
            "current_change_percent": reference_change,
            "quote_timestamp": family.reference_quote_at,
            "quote_age_seconds": _quote_age(family.reference_quote_at, now),
        }
    return {
        "id": asset.id,
        "public_id": asset.public_id,
        "symbol": asset.symbol,
        "name": asset.name,
        "category": asset.category,
        "market": asset.market,
        "exchange": asset.exchange,
        "currency": asset.currency,
        "price_unit": "percent" if asset.public_id in TREASURY_YIELDS else "currency",
        "market_state": asset.market_state,
        "quote_status": asset.quote_status,
        "current_price": asset.current_price,
        "current_change_percent": daily_change,
        "month_change_percent": monthly_change,
        "previous_close": previous_close,
        "open": asset.open,
        "day_high": asset.high,
        "day_low": asset.low,
        "volume": asset.volume,
        "week_52_high": asset.week_52_high,
        "week_52_low": asset.week_52_low,
        "price_updated_at": asset.ingested_at,
        "quote_timestamp": asset.quote_timestamp,
        "quote_age_seconds": _quote_age(asset.quote_timestamp, now),
        "reference_quote": reference_quote,
    }


@router.get("/assets", response_model=list[CatalogAssetResponse])
def get_asset_catalog(
    db: db_dependency_injection,
    ids: Annotated[list[str] | None, Query(max_length=100)] = None,
):
    """Return the mobile catalog, or a batch selected by canonical asset IDs."""
    query = (
        select(Asset, FnoFamily, Bond.bond_type)
        .outerjoin(FnoFamily, FnoFamily.family_asset_id == Asset.id)
        .outerjoin(Bond, Bond.asset_id == Asset.id)
        .where(Asset.is_listed.is_(True))
        .order_by(Asset.public_id)
    )
    if ids is not None:
        query = query.where(Asset.public_id.in_({key.strip().upper() for key in ids}))
    rows = db.execute(query).all()
    if not rows:
        return []

    mappings = db.execute(
        select(AssetProviderSymbol.asset_id, AssetProviderSymbol.provider_symbol)
        .where(
            AssetProviderSymbol.is_active.is_(True),
            AssetProviderSymbol.asset_id.in_([asset.id for asset, _, _ in rows]),
        )
    )
    symbols = defaultdict(set)
    for asset_id, symbol in mappings:
        symbols[asset_id].add(symbol)
    baselines = quote_baselines(db, (asset for asset, _, _ in rows))
    now = datetime.now(timezone.utc)
    return [
        {
            **_price_payload(asset, now, family, baselines.get(asset.id)),
            "provider_symbols": sorted(symbols[asset.id]),
            "bond_type": bond_type,
        }
        for asset, family, bond_type in rows
    ]


@router.get("/assets/bonds", response_model=list[FixedIncomeQuote])
def get_fixed_income(db: db_dependency_injection):
    """Get the latest stored quotes for the Bonds catalog in catalog order."""
    now = datetime.now(timezone.utc)
    rows = db.execute(
        select(Asset, Bond.bond_type)
        .join_from(Asset, Bond, Bond.asset_id == Asset.id)
        .where(Asset.public_id.in_(tuple(FIXED_INCOME)))
    )
    quotes = {
        asset.public_id: {**_price_payload(asset, now), "bond_type": bond_type}
        for asset, bond_type in rows
    }
    return [quotes[ticker] for ticker in FIXED_INCOME if ticker in quotes]


@router.get("/assets/{public_id}/profile", response_model=AssetProfileResponse)
def get_market_profile(db: db_dependency_injection, public_id: str):
    asset = db.scalar(select(Asset).where(Asset.public_id == public_id.strip().upper(), Asset.is_listed.is_(True)))
    if asset is None:
        raise HTTPException(status_code=404, detail="Asset not found")
    return get_asset_profile(db, asset)


@router.get("/assets/{public_id}/option-chain", response_model=OptionChainResponse)
def option_chain(db: db_dependency_injection, public_id: str, expiry: date | None = None):
    """Return calls and puts for one expiry of a listed U.S. options family."""
    identifier = public_id.strip().upper()
    symbol = OPTION_SYMBOLS.get(identifier)
    if symbol is None or db.scalar(select(Asset.id).where(
        Asset.public_id == identifier, Asset.is_listed.is_(True), Asset.category == "FNO_FAMILY",
    )) is None:
        raise HTTPException(404, "Options family not found")
    return get_option_chain(symbol, expiry)


@router.get("/assets/{public_id}/history", response_model=AssetChartResponse)
def get_asset_history(db: db_dependency_injection, public_id: str, chart_range: str = "1D"):
    """Get a session of five-minute candles or calendar ranges of daily closes."""
    chart_range = chart_range.upper()
    chart_range = {"1MO": "1M", "3MO": "3M"}.get(chart_range, chart_range)
    if chart_range not in CHART_RANGES:
        raise HTTPException(status_code=400, detail="Use 1D, 1M, 3M, 1Y or 5Y")
    asset = db.scalar(select(Asset).where(Asset.public_id == public_id.strip().upper(), Asset.is_listed.is_(True)))
    if asset is None:
        raise HTTPException(status_code=404, detail="Asset not found")
    return chart_history(db, asset, chart_range)
