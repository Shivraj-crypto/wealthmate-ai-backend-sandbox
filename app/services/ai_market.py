"""Read-only tools over the app's existing PostgreSQL market data."""

import logging
import re

from fastapi.encoders import jsonable_encoder
from sqlalchemy import func, or_, select
from sqlalchemy.exc import SQLAlchemyError

from ..database import SessionLocal
from ..fixed_income import TREASURY_YIELDS
from ..models import Asset, AssetProfile, AssetProviderSymbol, FnoFamily, News, NewsAsset
from .asset_profiles import history_range

logger = logging.getLogger(__name__)
MAX_SYMBOLS = 5
NEWS_LIMIT = 5
SYMBOL_PATTERN = re.compile(r"(?<![\w.])(?:[$^])?[A-Za-z][A-Za-z0-9]*(?:(?:[.=:/-])[A-Za-z0-9]+)*(?![\w])")
COMMON_WORDS = frozenset({"A", "AI", "ALL", "AM", "AND", "ARE", "AT", "BE", "CAN", "CEO", "ETF",
                          "EPS", "FOR", "GDP", "I", "IN", "IS", "IT", "ME", "MY", "NOW", "ON",
                          "OR", "PE", "P/E", "PM", "SO", "THE", "TO", "US", "USD", "VS", "WE"})
MARKET_QUESTION = re.compile(
    r"\b(?:price[sd]?|quote|ticker|trading|valuation|earnings|market cap|dividends?|analysts?|consensus|"
    r"shares?|stocks?|headlines?|news|52.week|compare|performance|today|current(?:ly)?|latest|p/e)\b",
    re.IGNORECASE,
)

_SYMBOL = {"type": "string", "description": "Catalog ID or exchange ticker, e.g. NVDA, RELIANCE.NS or LSE:III"}
TOOL_DECLARATIONS = [
    {"name": name, "description": description,
     "parameters": {"type": "object", "properties": {argument: schema}, "required": [argument]}}
    for name, description, argument, schema in (
        ("get_asset_metrics", "Read the latest stored quote, P/E, 52-week range and analyst consensus for an asset.",
         "symbol", _SYMBOL),
        ("get_latest_news", "Read the five most recent stored news stories linked to one asset.",
         "symbol", _SYMBOL),
        ("compare_assets", "Compare stored quotes and metrics for up to five assets. Keep currencies separate.",
         "symbols", {"type": "array", "items": _SYMBOL, "minItems": 2, "maxItems": MAX_SYMBOLS}),
    )
]


MARKET_NEWS_TOOL = {
    "name": "get_market_news",
    "description": "Read stored market-wide headlines when the user asks for a market news briefing without a specific asset.",
    "parameters": {"type": "object", "properties": {
        "market": {"type": "string", "enum": ["US", "IN", "ALL"], "description": "Market to cover, or ALL."},
    }, "required": ["market"]},
}


def _lookup(db, identifier, *, names=False):
    key = identifier.upper().strip().removeprefix("$")
    listed = select(Asset).where(Asset.is_listed.is_(True))
    exact = db.scalar(listed.where(Asset.public_id == key))
    if exact is not None:
        return exact, []

    provider = select(AssetProviderSymbol.id).where(
        AssetProviderSymbol.asset_id == Asset.id,
        AssetProviderSymbol.provider_symbol == key,
        AssetProviderSymbol.is_active.is_(True),
    ).exists()
    options = db.scalars(listed.where(or_(Asset.symbol == key, provider)).order_by(Asset.public_id).limit(6)).all()
    if names and not options and len(key) > 2:
        lower_name = func.lower(Asset.name)
        options = db.scalars(listed.where(
            or_(lower_name == key.lower(), lower_name.startswith(key.lower() + " ", autoescape=True))
        ).order_by(Asset.public_id).limit(6)).all()
    if len(options) == 1:
        return options[0], []
    return None, [asset.public_id for asset in options]


def get_asset_metrics(db, asset):
    profile = db.scalar(select(AssetProfile).where(AssetProfile.asset_id == asset.id))
    family = db.get(FnoFamily, asset.id) if asset.category == "FNO_FAMILY" else None
    reference = family if family and family.reference_price is not None else None
    price = reference.reference_price if reference else asset.current_price
    as_of = reference.reference_quote_at if reference else asset.quote_timestamp
    previous = reference.reference_previous_close if reference else asset.previous_close
    change = asset.change_percent
    if previous and price is not None and (reference or change is None):
        change = (price - previous) / previous * 100
    high = reference.reference_week_52_high if reference else asset.week_52_high
    low = reference.reference_week_52_low if reference else asset.week_52_low
    if not reference and (high is None or low is None):
        provider = db.scalar(select(AssetProviderSymbol.provider).where(
            AssetProviderSymbol.asset_id == asset.id,
            AssetProviderSymbol.is_active.is_(True), AssetProviderSymbol.is_primary.is_(True),
        ).order_by(AssetProviderSymbol.id).limit(1))
        historical_high, historical_low = history_range(db, asset.id, provider)
        high = high if high is not None else historical_high
        low = low if low is not None else historical_low
    return jsonable_encoder({
        "symbol": asset.public_id,
        "name": asset.name,
        "exchange": asset.exchange,
        "currency": reference.reference_currency if reference else asset.currency,
        "price_unit": "percent" if asset.public_id in TREASURY_YIELDS else "currency",
        "price": price if reference or asset.quote_status not in {"ERROR", "PENDING", "NOT_APPLICABLE"} else None,
        "quote_status": "REFERENCE" if reference else asset.quote_status,
        "reference_symbol": reference.reference_symbol if reference else None,
        "as_of": as_of,
        "daily_change_percent": change,
        "trailing_pe": profile.trailing_pe if profile else None,
        "week_52_low": low,
        "week_52_high": high,
        "analyst_consensus": {
            "rating": profile.recommendation_key, "mean": profile.recommendation_mean,
            "analyst_count": profile.analyst_count, "breakdown": profile.analyst_rating_breakdown,
        } if profile else None,
        "profile_as_of": profile.updated_at if profile else None,
    })


def news_headlines(db, query):
    articles = db.scalars(query.order_by(News.published_at.desc(), News.id.desc()).limit(NEWS_LIMIT)).all()
    return [{
        "title": article.title[:350],
        "source": article.publisher_name or article.provider,
        "snippet": (article.description or "")[:600],
        "link": article.article_url,
        "published_at": article.published_at.isoformat(),
    } for article in articles]


def get_latest_news(db, asset):
    query = select(News).join(NewsAsset, NewsAsset.news_id == News.id).where(NewsAsset.asset_id == asset.id)
    return news_headlines(db, query)


def compare_assets(market, symbols):
    return [market.find(symbol) for symbol in symbols]


class MarketGrounding:
    def __init__(self):
        self.snapshots = {}
        self.articles = {}

    def find(self, symbol, *, headlines=False, names=True):
        if not isinstance(symbol, str) or not 0 < len(symbol.strip()) <= 160:
            return {"error": "invalid_symbol"}
        key = symbol.strip().upper().removeprefix("$")
        cached = self.snapshots.get(key)
        if cached is not None and (not headlines or "headlines" in cached):
            return cached

        try:
            with SessionLocal() as db:
                asset, alternatives = _lookup(db, key, names=names)
                if asset is None:
                    return {"symbol": key, "status": "ambiguous" if alternatives else "not_found",
                            "choices": alternatives}
                result = self.snapshots.get(asset.public_id) or get_asset_metrics(db, asset)
                if headlines and "headlines" not in result:
                    news = get_latest_news(db, asset)
                    result = {**result, "headlines": news}
                    self.articles.update((item["link"], item) for item in news)
                self.snapshots[asset.public_id] = result
                self.snapshots[key] = result
                return result
        except SQLAlchemyError:
            logger.warning("Database market context unavailable", exc_info=True)
            return {"symbol": key, "status": "database_unavailable"}

    def initial(self, request):
        if request.purpose not in {"chat", "research"}:
            return [], False
        context = request.context
        attachment = getattr(context, "asset_attachment", None) or {}
        attached = attachment.get("symbol")
        if attached == "PORTFOLIO":
            attached = None
        explicit = [request.asset_symbol or attached]
        if request.purpose == "research":
            explicit.append(request.message)
        hints = explicit + request.symbol_hints
        market_question = bool(MARKET_QUESTION.search(request.message))
        # Scan explicit tickers on the server. Company names and unknown aliases can use tools.
        candidates = [
            symbol for symbol in SYMBOL_PATTERN.findall(request.message)[:35]
            if (symbol.isupper() or symbol[:1] in "$^" or any(char in symbol for char in ".=:-"))
            and symbol.upper() not in COMMON_WORDS
        ]
        if not candidates and SYMBOL_PATTERN.fullmatch(request.message) and 2 <= len(request.message) <= 10:
            candidates = [request.message.upper()]
        # Short follow-ups can inherit explicit symbols from the last user turn.
        if market_question and not any(hints) and not candidates and len(request.message.split()) <= 10:
            previous = next((turn.content for turn in reversed(request.history) if turn.role == "user"), "")
            candidates = [symbol for symbol in SYMBOL_PATTERN.findall(previous)[:30]
                          if symbol.isupper() and symbol not in COMMON_WORDS]

        hard_hints = {symbol.strip().upper() for symbol in explicit if symbol}
        known = {}
        for symbol in list(dict.fromkeys(item for item in [*hints, *candidates] if item))[:16]:
            is_explicit = symbol.strip().upper() in hard_hints
            result = self.find(symbol, headlines=True, names=False)
            if result.get("status") != "not_found" or is_explicit:
                known[result.get("symbol", symbol)] = result
            if len(known) == MAX_SYMBOLS:
                break
        return list(known.values()), bool(market_question or known or any(hints))

    def call(self, name, arguments):
        if not isinstance(arguments, dict):
            return {"error": "invalid_arguments"}
        if name == "get_asset_metrics":
            return self.find(arguments.get("symbol"))
        if name == "get_latest_news":
            snapshot = self.find(arguments.get("symbol"), headlines=True)
            if "headlines" not in snapshot:
                return snapshot
            return {"symbol": snapshot["symbol"], "headlines": snapshot["headlines"]}
        if name == MARKET_NEWS_TOOL["name"]:
            market = arguments.get("market")
            if market not in ("US", "IN", "ALL"):
                return {"error": "invalid_market"}
            query = select(News)
            if market != "ALL":
                query = query.where(News.market == market)
            try:
                with SessionLocal() as db:
                    headlines = news_headlines(db, query)
            except SQLAlchemyError:
                return {"status": "database_unavailable"}
            self.articles.update((item["link"], item) for item in headlines)
            return {"headlines": headlines}
        if name == "compare_assets":
            symbols = arguments.get("symbols")
            if isinstance(symbols, list) and 2 <= len(symbols) <= MAX_SYMBOLS:
                return compare_assets(self, symbols)
        return {"error": "invalid_tool_call"}
