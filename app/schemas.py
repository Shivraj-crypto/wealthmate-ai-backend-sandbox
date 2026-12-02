from datetime import date, datetime
from typing import Literal
from pydantic import BaseModel


NewsMarket = Literal["US", "IN"]


class NewsPublisher(BaseModel):
    name: str | None
    homepage_url: str | None
    logo_url: str | None
    favicon_url: str | None


class NewsAssetReference(BaseModel):
    public_id: str
    symbol: str
    name: str
    market: str
    exchange: str
    sentiment: str | None
    sentiment_reasoning: str | None


class NewsArticle(BaseModel):
    id: int
    external_id: str
    provider: str
    market: NewsMarket
    title: str
    author: str | None
    description: str | None
    article_url: str
    image_url: str | None
    publisher: NewsPublisher
    published_at: datetime
    tickers: list[str]
    keywords: list[str]
    related_assets: list[NewsAssetReference]


class NewsPage(BaseModel):
    items: list[NewsArticle]
    page: int
    limit: int
    total: int
    has_more: bool


class ReferenceQuote(BaseModel):
    symbol: str | None
    currency: str | None
    price: float
    previous_close: float | None = None
    open: float | None = None
    day_high: float | None = None
    day_low: float | None = None
    volume: float | None = None
    week_52_high: float | None = None
    week_52_low: float | None = None
    current_change_percent: float | None = None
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
    month_change_percent: float | None = None
    previous_close: float | None
    open: float | None
    day_high: float | None
    day_low: float | None
    volume: float | None
    week_52_high: float | None
    week_52_low: float | None
    price_updated_at: datetime | None
    quote_timestamp: datetime | None
    quote_age_seconds: int | None
    reference_quote: ReferenceQuote | None


class CatalogAssetResponse(AssetPriceResponse):
    provider_symbols: list[str]
    bond_type: str | None


class FixedIncomeQuote(AssetPriceResponse):
    bond_type: str


class AssetProfileResponse(BaseModel):
    public_id: str
    category: str
    market: str
    exchange: str
    description: str | None
    sector: str | None
    industry: str | None
    market_cap: float | None
    trailing_pe: float | None
    dividend_yield: float | None
    recommendation_mean: float | None
    recommendation_key: str | None
    analyst_count: int | None
    analyst_firms: list[str] | None = None
    analyst_firm_ratings: dict[str, str | None] | None = None
    analyst_rating_breakdown: dict[str, int] | None = None
    week_52_high: float | None
    week_52_low: float | None
    status: Literal["available", "pending", "unsupported"]
    updated_at: datetime | None


class OptionQuote(BaseModel):
    symbol: str
    strike: float
    last: float | None
    bid: float | None
    ask: float | None


class OptionChainResponse(BaseModel):
    underlying_symbol: str
    underlying_price: float | None
    currency: str
    expiry: date
    expiries: list[date]
    fetched_at: datetime
    calls: list[OptionQuote]
    puts: list[OptionQuote]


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
    session_date: date | None = None
    is_previous_session: bool = False
    baseline_price: float | None = None
    points: list[ChartPoint]
