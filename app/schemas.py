from datetime import date, datetime
from typing import Literal
from pydantic import BaseModel


class ReferenceQuote(BaseModel):
    symbol: str | None
    currency: str | None
    price: float
    quote_timestamp: datetime | None
    quote_age_seconds: int | None


class AssetPriceResponse(BaseModel):
    id: int
    public_id: str
    symbol: str
    name: str
    category: str
    market: str
    exchange: str
    currency: str
    price_unit: Literal["currency", "percent"]
    market_state: str | None
    quote_status: str
    current_price: float | None
    current_change_percent: float | None
    price_updated_at: datetime | None
    quote_timestamp: datetime | None
    quote_age_seconds: int | None
    reference_quote: ReferenceQuote | None


class FixedIncomeQuote(AssetPriceResponse):
    bond_type: str


class ChartPoint(BaseModel):
    recorded_at: datetime
    session_date: date
    price: float
    provisional: bool = False


class AssetChartResponse(BaseModel):
    asset_id: str
    currency: str
    price_unit: Literal["currency", "percent"]
    range: str
    interval: str
    series_type: str
    status: str
    provider: str | None
    as_of: datetime | None
    points: list[ChartPoint]
