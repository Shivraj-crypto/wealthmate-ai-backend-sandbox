from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import or_, select, text
from sqlalchemy.orm import Session

from .database import SessionLocal
from .fixed_income import FIXED_INCOME, TREASURY_YIELDS
from .models import Asset, AssetProviderSymbol, Bond, FnoFamily, IngestionProviderState
from .scheduler import INGESTION_LOCK_ID
from .schemas import AssetChartResponse, AssetPriceResponse, FixedIncomeQuote
from .services.asset_history import CHART_RANGES, chart_history
from .services.ingestion_throttle import YAHOO
from .services.market_sessions import SESSION_CATEGORIES, quote_window


router = APIRouter()


def get_db():
    with SessionLocal() as db:
        yield db


db_dependency_injection = Annotated[Session, Depends(get_db)]


def _quote_age(timestamp, now):
    return max(0, int((now - timestamp).total_seconds())) if timestamp is not None else None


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
    asset = db.scalar(select(Asset).where(Asset.public_id == identifier))

    if asset is None:
        provider_match = select(AssetProviderSymbol.id).where(
            AssetProviderSymbol.asset_id == Asset.id,
            AssetProviderSymbol.provider_symbol == identifier,
            AssetProviderSymbol.is_active.is_(True),
        ).exists()
        matches = db.scalars(
            select(Asset)
            .where(or_(Asset.symbol == identifier, provider_match))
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

    now = datetime.now(timezone.utc)
    reference_quote = None
    if asset.category == "FNO_FAMILY":
        family = db.get(FnoFamily, asset.id)
        if family is not None and family.reference_price is not None:
            reference_quote = {
                "symbol": family.reference_symbol,
                "currency": family.reference_currency,
                "price": family.reference_price,
                "quote_timestamp": family.reference_quote_at,
                "quote_age_seconds": _quote_age(family.reference_quote_at, now),
            }

    return _price_payload(asset, now, reference_quote)


def _price_payload(asset, now, reference_quote=None):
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
        "current_change_percent": asset.change_percent / 100 if asset.change_percent is not None else None,
        "price_updated_at": asset.ingested_at,
        "quote_timestamp": asset.quote_timestamp,
        "quote_age_seconds": _quote_age(asset.quote_timestamp, now),
        "reference_quote": reference_quote,
    }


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


@router.get("/assets/{public_id}/history", response_model=AssetChartResponse)
def get_asset_history(db: db_dependency_injection, public_id: str, chart_range: str = "1D"):
    """Get a session of five-minute candles or calendar ranges of daily closes."""
    chart_range = chart_range.upper()
    chart_range = {"1MO": "1M", "3MO": "3M"}.get(chart_range, chart_range)
    if chart_range not in CHART_RANGES:
        raise HTTPException(status_code=400, detail="Use 1D, 1M, 3M, 1Y or 5Y")
    asset = db.scalar(select(Asset).where(Asset.public_id == public_id.upper()))
    if asset is None:
        raise HTTPException(status_code=404, detail="Asset not found")
    return chart_history(db, asset, chart_range)
