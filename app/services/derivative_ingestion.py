"""Refresh US futures benchmarks and nearby US and NSE derivative contracts."""

import logging
import re
from collections import defaultdict
from datetime import date, datetime, time, timezone
from decimal import Decimal
from time import sleep

from sqlalchemy import and_, func, or_, select
from sqlalchemy.dialects.postgresql import insert

from ..database import SessionLocal
from ..models import Asset, FnoContract, FnoFamily
from .asset_history import daily_point, save_history_rows
from .market_price_ingestion import (
    INDIA, NEW_YORK, decimal_value, fetch_nse_report, price_value, quote_timestamp,
)
from .stock_ingestion import REQUEST_SPACING_SECONDS


logger = logging.getLogger(__name__)
FAMILY_PREFIX = "FUTURES-OPTIONS:"
US_OPTION_SYMBOLS = {
    "AAPL": ("AAPL", "AAPL"),
    "NVDA": ("NVDA", "NVDA"),
    "QQQ": ("QQQ", "QQQ"),
    "RUT": ("^RUT", "^RUT"),
    "SPX": ("^SPX", "^GSPC"),
    "SPY": ("SPY", "SPY"),
    "VIX": ("^VIX", "^VIX"),
}
US_FUTURES_UNDERLYINGS = {
    "ES": "^GSPC", "MES": "^GSPC", "NQ": "^NDX", "MNQ": "^NDX",
    "RTY": "^RUT", "YM": "^DJI", "ZB": None, "ZN": None,
}
INDIA_INDEX_UNDERLYINGS = {"BANKNIFTY": "^NSEBANK", "FINNIFTY": "^CNXFIN", "NIFTY": "^NSEI"}
OPTION_CODE = re.compile(r"(?P<root>[A-Z0-9.]+)(?P<expiry>\d{6})(?P<side>[CP])(?P<strike>\d{8})")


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
                if contract_root not in US_OPTION_SYMBOLS:
                    continue
                _, public_id = US_OPTION_SYMBOLS[contract_root]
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


def _integer(value, *, signed=False):
    try:
        number = Decimal(str(value))
        if number.is_finite() and number == number.to_integral_value() and -2**63 <= number < 2**63:
            return int(number) if signed or number >= 0 else None
    except (ArithmeticError, TypeError, ValueError):
        pass
    return None


def _save_contracts(records):
    saved = 0
    for start in range(0, len(records), 200):
        batch = records[start:start + 200]
        with SessionLocal.begin() as db:
            assets = insert(Asset).values([row[0] for row in batch])
            incoming = assets.excluded
            replacements = {
                field: getattr(incoming, field) for field in (
                    "current_price", "previous_close", "change_percent", "quote_timestamp",
                    "ingested_at", "market_state", "quote_status",
                )
            }
            replacements["updated_at"] = func.now()
            asset_ids = dict(db.execute(assets.on_conflict_do_update(
                constraint="uq_assets_public_id",
                set_=replacements,
                where=and_(
                    Asset.category == incoming.category,
                    Asset.symbol == incoming.symbol,
                    Asset.market == incoming.market,
                    Asset.exchange == incoming.exchange,
                    Asset.currency == incoming.currency,
                    or_(
                        Asset.quote_timestamp.is_(None),
                        Asset.quote_timestamp < incoming.quote_timestamp,
                        and_(
                            Asset.quote_timestamp == incoming.quote_timestamp,
                            or_(Asset.ingested_at.is_(None), Asset.ingested_at <= incoming.ingested_at),
                        ),
                    ),
                ),
            ).returning(Asset.public_id, Asset.id)).all())
            if not asset_ids:
                continue
            contracts = insert(FnoContract).values([
                {"asset_id": asset_ids[asset["public_id"]], **contract}
                for asset, contract in batch if asset["public_id"] in asset_ids
            ])
            db.execute(contracts.on_conflict_do_update(
                constraint="uq_fno_contract_asset_id",
                set_={
                    "lot_size": contracts.excluded.lot_size,
                    "contract_multiplier": contracts.excluded.contract_multiplier,
                    "open_interest": contracts.excluded.open_interest,
                    "open_interest_change": contracts.excluded.open_interest_change,
                    "implied_volatility": contracts.excluded.implied_volatility,
                    "updated_at": func.now(),
                },
                where=FnoContract.family_asset_id == contracts.excluded.family_asset_id,
            ))
            save_history_rows(db, [
                {
                    "asset_id": asset_ids[asset["public_id"]], "provider": "NSE_FNO", "interval": "1d",
                    "observed_at": asset["ingested_at"],
                    **daily_point(asset["quote_timestamp"].astimezone(INDIA).date(), asset["current_price"], INDIA),
                }
                for asset, _ in batch if asset["market"] == "IN" and asset["public_id"] in asset_ids
            ])
            saved += len(asset_ids)
    return saved


def _contract_row(*, public_id, symbol, name, market, exchange, category, currency, price, timestamp,
                  family_id, expiry, lot, side=None, strike=None, previous=None, oi=None,
                  oi_change=None, iv=None, eod=False):
    change = decimal_value((price / previous - 1) * 100, scale=6, whole_digits=6) if previous else None
    return (
        {
            "public_id": public_id, "symbol": symbol, "name": name, "market": market,
            "exchange": exchange, "category": category, "currency": currency,
            "quote_status": "AVAILABLE", "current_price": price, "previous_close": previous,
            "change_percent": change, "quote_timestamp": timestamp, "ingested_at": datetime.now(timezone.utc),
            "market_state": "EOD" if eod else None,
        },
        {
            "family_asset_id": family_id, "expiry_date": expiry, "option_type": side,
            "strike_price": strike, "lot_size": lot, "contract_multiplier": lot,
            "open_interest": oi, "open_interest_change": oi_change, "implied_volatility": iv,
        },
    )


def _yahoo_options(root, family_id, ticker):
    rows = {}
    chain = ticker.option_chain()
    today = datetime.now(NEW_YORK).date()
    roots = {root, root + "W"} if root in {"SPX", "RUT", "VIX"} else {root}
    for side, frame in (("CALL", chain.calls), ("PUT", chain.puts)):
        if frame is None:
            continue
        for _, raw in frame.iterrows():
            symbol = str(raw.get("contractSymbol", ""))
            match = OPTION_CODE.fullmatch(symbol)
            if (
                not match or match["root"] not in roots or match["side"] != side[0]
                or raw.get("currency") != "USD" or raw.get("contractSize") != "REGULAR"
            ):
                continue
            strike = price_value(str(raw.get("strike")))
            price = price_value(str(raw.get("lastPrice")))
            if price is None or strike != Decimal(match["strike"]) / 1000:
                continue
            try:
                expiry = datetime.strptime(match["expiry"], "%y%m%d").date()
                timestamp = _epoch(raw.get("lastTradeDate"))
            except ValueError:
                continue
            if expiry < today:
                continue
            public_id = f"FNO:US:{symbol}"
            rows[public_id] = _contract_row(
                public_id=public_id, symbol=symbol, name=f"{root} {expiry} {side} {strike:f}",
                market="US", exchange="OPRA", category="OPTION", currency="USD", price=price,
                timestamp=timestamp, family_id=family_id, expiry=expiry, lot=100, side=side,
                strike=strike, oi=_integer(raw.get("openInterest")),
                iv=decimal_value(str(raw.get("impliedVolatility")), scale=6, whole_digits=6),
            )
    return list(rows.values())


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
    benchmark_count = contract_count = 0
    families = sorted(_families("US").items())
    for index, (root, (family_id, underlying)) in enumerate(families):
        if index:
            sleep(REQUEST_SPACING_SECONDS)
        try:
            if root.endswith("-OPTIONS"):
                if underlying is None:
                    logger.warning("%s: underlying is missing", root)
                    continue
                contract_root = root.removesuffix("-OPTIONS")
                ticker, _ = US_OPTION_SYMBOLS[contract_root]
                contracts = _yahoo_options(contract_root, family_id, yf.Ticker(ticker))
                contract_count += _save_contracts(contracts)
                if not contracts:
                    logger.warning("%s: no usable contracts in the Yahoo chain", root)
            else:
                symbol = root + "=F"
                _yahoo_future_reference(family_id, symbol, yf.Ticker(symbol))
                benchmark_count += 1
        except YFRateLimitError:
            logger.warning("Yahoo rate limited the derivatives refresh at %s", root)
            break
        except (YFException, ValueError, TypeError, OSError) as exc:
            logger.warning("%s: %s", root, exc)
    logger.info("Yahoo derivatives: %s US contract quotes, %s rolling futures benchmarks", contract_count, benchmark_count)
    return benchmark_count, contract_count


def _nse_contracts(families, session_date, report):
    groups = defaultdict(dict)
    timestamp = datetime.combine(session_date, time.min, tzinfo=INDIA)
    today = datetime.now(INDIA).date()
    for row in report:
        root = row.get("TckrSymb")
        family_id, underlying = families.get(root, (None, None))
        instrument = row.get("FinInstrmTp")
        if underlying is None or row.get("TradDt") != session_date.isoformat() or instrument not in {"IDO", "STO", "IDF", "STF"}:
            continue
        price = price_value(row.get("ClsPric"))
        lot = _integer(row.get("NewBrdLotQty"))
        contract_id = row.get("FinInstrmId") or ""
        if price is None or not lot or lot >= 2**31 or not contract_id.isdigit():
            continue
        try:
            expiry = date.fromisoformat(row.get("FininstrmActlXpryDt") or row.get("XpryDt"))
        except (TypeError, ValueError):
            continue
        if expiry < today:
            continue

        category = "OPTION" if instrument in {"IDO", "STO"} else "FUTURE"
        side = strike = None
        if category == "OPTION":
            side = {"CE": "CALL", "PE": "PUT"}.get(row.get("OptnTp"))
            strike = price_value(row.get("StrkPric"))
            if side is None or strike is None:
                continue
        symbol = f"{root}:{contract_id}:{expiry}"
        public_id = f"FNO:IN:{symbol}"
        name = f"{root} {expiry} {side or 'Future'}"
        if strike is not None:
            name += f" {strike:f}"
        groups[(root, category)][public_id] = _contract_row(
            public_id=public_id, symbol=symbol, name=name, market="IN", exchange="NSE",
            category=category, currency="INR", price=price, timestamp=timestamp, family_id=family_id,
            expiry=expiry, lot=lot, side=side, strike=strike, previous=price_value(row.get("PrvsClsgPric")),
            oi=_integer(row.get("OpnIntrst")), oi_change=_integer(row.get("ChngInOpnIntrst"), signed=True),
            eod=True,
        )

    contracts = []
    for rows in groups.values():
        nearest = min(details["expiry_date"] for _, details in rows.values())
        contracts.extend(row for row in rows.values() if row[1]["expiry_date"] == nearest)
    return contracts


def ingest_nse_derivatives():
    families = _families("IN")
    session_date, report = fetch_nse_report("derivatives")
    updated = _save_contracts(_nse_contracts(families, session_date, report))
    logger.info("NSE derivatives %s: %s nearest-expiry futures and options prices", session_date, updated)
    return updated
