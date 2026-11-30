"""Link F&O catalog families and refresh U.S. rolling futures references."""

import logging
from datetime import datetime
from time import sleep

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from ..database import SessionLocal
from ..models import Asset, FnoFamily
from .ingestion_throttle import pause_yahoo, yahoo_paused
from .market_price_ingestion import price_value, quote_timestamp
from .stock_ingestion import REQUEST_SPACING_SECONDS
from .yahoo_service import YAHOO_HISTORY_SESSION, YahooQuoteRateLimit


logger = logging.getLogger(__name__)
FAMILY_PREFIX = "FUTURES-OPTIONS:"
US_OPTION_UNDERLYINGS = {
    "AAPL": "AAPL",
    "NVDA": "NVDA",
    "QQQ": "QQQ",
    "RUT": "^RUT",
    "SPX": "^GSPC",
    "SPY": "SPY",
    "VIX": "^VIX",
}
US_FUTURES_UNDERLYINGS = {
    "ES": "^GSPC", "MES": "^GSPC", "NQ": "^NDX", "MNQ": "^NDX",
    "RTY": "^RUT", "YM": "^DJI", "ZB": None, "ZN": None,
}
INDIA_INDEX_UNDERLYINGS = {"BANKNIFTY": "^NSEBANK", "FINNIFTY": "^CNXFIN", "NIFTY": "^NSEI"}


def _families(market):
    with SessionLocal.begin() as db:
        assets = db.execute(
            select(Asset.id, Asset.symbol, Asset.public_id, Asset.category)
            .where(Asset.market == market, Asset.category.in_(("STOCK", "INDEX", "ETF", "FNO_FAMILY"))),
        ).all()
        ids_by_public_id = {asset.public_id: asset.id for asset in assets}
        stock_ids = {asset.symbol: asset.id for asset in assets if asset.category == "STOCK"}
        families = {}
        for asset in assets:
            if asset.category != "FNO_FAMILY":
                continue
            root = asset.symbol.removeprefix(FAMILY_PREFIX)
            if market == "IN":
                index_id = INDIA_INDEX_UNDERLYINGS.get(root)
                underlying = ids_by_public_id.get(index_id) if index_id else stock_ids.get(root)
            elif root.endswith("-OPTIONS"):
                contract_root = root.removesuffix("-OPTIONS")
                if contract_root not in US_OPTION_UNDERLYINGS:
                    continue
                public_id = US_OPTION_UNDERLYINGS[contract_root]
                underlying = ids_by_public_id.get(public_id)
            else:
                if root not in US_FUTURES_UNDERLYINGS:
                    continue
                underlying = ids_by_public_id.get(US_FUTURES_UNDERLYINGS[root])
            families[root] = (asset.id, underlying)

        if families:
            statement = insert(FnoFamily).values([
                {"family_asset_id": asset_id, "underlying_asset_id": underlying}
                for asset_id, underlying in families.values()
            ])
            db.execute(statement.on_conflict_do_update(
                index_elements=[FnoFamily.family_asset_id],
                set_={"underlying_asset_id": statement.excluded.underlying_asset_id, "updated_at": func.now()},
                where=FnoFamily.underlying_asset_id.is_(None) & statement.excluded.underlying_asset_id.is_not(None),
            ))
    return families


def _epoch(value):
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise ValueError("missing provider timezone")
        value = int(value.timestamp())
    return quote_timestamp(value)


def _yahoo_future_reference(family_id, symbol, ticker):
    ticker.history(period="5d", interval="1d", auto_adjust=False, actions=False, timeout=10)
    metadata = ticker.get_history_metadata()
    if (metadata.get("symbol"), metadata.get("instrumentType"), metadata.get("currency")) != (symbol, "FUTURE", "USD"):
        raise ValueError("unexpected Yahoo futures identity")
    price = price_value(str(metadata.get("regularMarketPrice")))
    if price is None:
        raise ValueError("no futures benchmark price")
    timestamp = _epoch(metadata.get("regularMarketTime"))
    with SessionLocal.begin() as db:
        family = db.get(FnoFamily, family_id, with_for_update=True)
        if family.reference_quote_at is None or timestamp >= family.reference_quote_at:
            family.reference_symbol = symbol
            family.reference_price = price
            family.reference_currency = "USD"
            family.reference_quote_at = timestamp


def ingest_yahoo_derivatives():
    import yfinance as yf
    from yfinance.exceptions import YFException, YFRateLimitError

    yf.config.debug.hide_exceptions = False
    _families("IN")
    families = _families("US")
    benchmarks = sorted(
        (root, asset_id) for root, (asset_id, _) in families.items() if root in US_FUTURES_UNDERLYINGS
    )
    updated = 0
    for index, (root, family_id) in enumerate(benchmarks):
        if index:
            sleep(REQUEST_SPACING_SECONDS)
        if yahoo_paused():
            break
        symbol = root + "=F"
        try:
            _yahoo_future_reference(family_id, symbol, yf.Ticker(symbol, session=YAHOO_HISTORY_SESSION))
            updated += 1
        except (YFRateLimitError, YahooQuoteRateLimit) as exc:
            pause_yahoo(exc)
            break
        except (YFException, ValueError, TypeError, OSError) as exc:
            logger.warning("%s: %s", symbol, exc)
    logger.info("Yahoo derivatives: %s rolling futures references checked", updated)
    return updated
