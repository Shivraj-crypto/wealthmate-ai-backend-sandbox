from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from .database import SessionLocal
from .models import Asset, AssetProviderSymbol, FnoFamily
from .schemas import AssetChartResponse, AssetPriceResponse
from .services.asset_history import CHART_RANGES, chart_history


router = APIRouter()


def get_db():
    with SessionLocal() as db:
        yield db


db_dependency_injection = Annotated[Session, Depends(get_db)]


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

    reference_quote = None
    if asset.category == "FNO_FAMILY":
        family = db.get(FnoFamily, asset.id)
        if family is not None and family.reference_price is not None:
            reference_quote = {
                "symbol": family.reference_symbol,
                "currency": family.reference_currency,
                "price": family.reference_price,
                "quote_timestamp": family.reference_quote_at,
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
        "market_state": asset.market_state,
        "quote_status": asset.quote_status,
        "current_price": asset.current_price,
        "current_change_percent": asset.change_percent / 100 if asset.change_percent is not None else None,
        "price_updated_at": asset.ingested_at,
        "quote_timestamp": asset.quote_timestamp,
        "reference_quote": reference_quote,
    }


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
