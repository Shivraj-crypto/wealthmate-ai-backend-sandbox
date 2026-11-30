"""Refresh catalog prices from Massive, Kraken, and NSE."""

import argparse
import csv
import json
import logging
import os
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from io import BytesIO, StringIO
from time import sleep
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zipfile import BadZipFile, ZipFile
from zoneinfo import ZoneInfo

from sqlalchemy import and_, cast, column, or_, select, update, values
from sqlalchemy.dialects.postgresql import insert

from ..database import SessionLocal
from ..models import Asset, AssetProviderSymbol


logger = logging.getLogger(__name__)
NEW_YORK = ZoneInfo("America/New_York")
MASSIVE_CLOSES = "https://api.massive.com/v2/aggs/grouped/locale/us/market/stocks"
KRAKEN_API = "https://api.kraken.com/0/public"
INDIA = ZoneInfo("Asia/Kolkata")
NSE_ARCHIVE = "https://archives.nseindia.com"
NSE_INDEX_NAMES = {
    "BANKNIFTY": "Nifty Bank",
    "CNX200": "Nifty 200",
    "CNX500": "Nifty 500",
    "CNXAUTO": "Nifty Auto",
    "CNXENERGY": "Nifty Energy",
    "CNXFINANCE": "Nifty Financial Services",
    "CNXFMCG": "Nifty FMCG",
    "CNXIT": "Nifty IT",
    "CNXMEDIA": "Nifty Media",
    "CNXMETAL": "Nifty Metal",
    "CNXMIDCAP": "Nifty Midcap 100",
    "CNXPHARMA": "Nifty Pharma",
    "INDIAVIX": "India VIX",
    "NIFTY": "Nifty 50",
}
KRAKEN_BASE_CODES = {"BTC": "XBT", "DOGE": "XDG"}
QUOTE_FIELDS = ("current_price", "previous_close", "open", "high", "low", "volume", "change_percent")


@dataclass(frozen=True)
class QuoteFeed:
    provider: str
    market: str
    exchange: str
    categories: tuple[str, ...]
    market_state: str
    currency: str = "USD"
    listing_exchange: str | None = None

    def catalog(self):
        criteria = [
            Asset.market == self.market,
            Asset.currency == self.currency,
            Asset.category.in_(self.categories),
        ]
        if self.listing_exchange:
            criteria.append(Asset.exchange == self.listing_exchange)
        return and_(*criteria)


MASSIVE = QuoteFeed("MASSIVE", "US", "US_CONSOLIDATED", ("STOCK", "ETF"), "EOD")
KRAKEN = QuoteFeed("KRAKEN", "GLOBAL", "KRAKEN", ("CRYPTO",), "REGULAR")
NSE_CASH = QuoteFeed("NSE", "IN", "NSE", ("STOCK", "ETF"), "EOD", "INR", "NSE")
NSE_INDEX = QuoteFeed("NSE", "IN", "NSE", ("INDEX",), "EOD", "INR", "NSE")


@dataclass(frozen=True)
class Quote:
    asset_id: int
    catalog_symbol: str
    provider_symbol: str
    timestamp: datetime
    current_price: Decimal
    previous_close: Decimal | None = None
    open: Decimal | None = None
    high: Decimal | None = None
    low: Decimal | None = None
    volume: Decimal | None = None
    change_percent: Decimal | None = None


class RateLimitError(ValueError):
    pass


def request_json(url, params=None, headers=None):
    if params:
        url += "?" + urlencode(params)
    request = Request(url, headers={"Accept": "application/json", **(headers or {})})
    with urlopen(request, timeout=20) as response:
        return json.load(response, parse_float=Decimal)


def decimal_value(raw, scale=10, whole_digits=18):
    if raw is None or isinstance(raw, bool):
        return None
    try:
        result = Decimal(raw)
        if not result.is_finite() or abs(result) >= Decimal(10) ** whole_digits:
            return None
        result = result.quantize(Decimal(10) ** -scale, rounding=ROUND_HALF_UP)
    except (InvalidOperation, TypeError, ValueError):
        return None
    return result if abs(result) < Decimal(10) ** whole_digits else None


def price_value(raw):
    price = decimal_value(raw)
    return price if price is not None and price > 0 else None


def quote_timestamp(raw, divisor=1):
    if not isinstance(raw, (int, Decimal)) or isinstance(raw, bool):
        raise ValueError("Missing provider timestamp")
    try:
        timestamp = datetime.fromtimestamp(float(raw) / divisor, timezone.utc)
    except (OverflowError, OSError, ValueError) as exc:
        raise ValueError("Invalid provider timestamp") from exc
    if timestamp.timestamp() <= 0 or timestamp > datetime.now(timezone.utc):
        raise ValueError("Provider timestamp is out of range")
    return timestamp


def get_catalog(feed):
    with SessionLocal() as db:
        return db.execute(
            select(Asset.id, Asset.symbol, Asset.public_id).where(feed.catalog()).order_by(Asset.id),
        ).all()


def save_quotes(feed, quotes, received_at):
    if not quotes:
        return 0

    mapping = AssetProviderSymbol
    mapping_rows = [
        dict(
            asset_id=q.asset_id,
            provider=feed.provider,
            provider_symbol=q.provider_symbol,
            provider_market=feed.market,
            provider_exchange=feed.exchange,
            is_primary=True,
            is_active=True,
        )
        for q in quotes
    ]
    asset_table = Asset.__table__
    field_names = ("catalog_symbol", "provider_symbol", "quote_timestamp", *QUOTE_FIELDS)
    fields = (
        column("asset_id", asset_table.c.id.type),
        column("catalog_symbol", asset_table.c.symbol.type),
        column("provider_symbol", mapping.__table__.c.provider_symbol.type),
        *(column(name, asset_table.c[name].type) for name in field_names[2:]),
    )
    incoming = values(*fields, name="incoming").data([
        (q.asset_id, q.catalog_symbol, q.provider_symbol, q.timestamp, *(getattr(q, k) for k in QUOTE_FIELDS))
        for q in quotes
    ])
    quote_values = {name: cast(incoming.c[name], asset_table.c[name].type) for name in QUOTE_FIELDS}
    changed = or_(*(asset_table.c[name].is_distinct_from(value) for name, value in quote_values.items()))

    # Both provider mapping and quote are committed together.
    with SessionLocal.begin() as db:
        db.execute(insert(mapping).values(mapping_rows).on_conflict_do_nothing())
        result = db.execute(
            update(Asset)
            .where(
                Asset.id == incoming.c.asset_id,
                Asset.symbol == incoming.c.catalog_symbol,
                feed.catalog(),
                mapping.asset_id == Asset.id,
                mapping.provider == feed.provider,
                mapping.provider_symbol == incoming.c.provider_symbol,
                mapping.provider_market == feed.market,
                mapping.provider_exchange == feed.exchange,
                mapping.is_active.is_(True),
                mapping.is_primary.is_(True),
                or_(
                    Asset.quote_timestamp.is_(None),
                    Asset.quote_timestamp < incoming.c.quote_timestamp,
                    and_(
                        Asset.quote_timestamp == incoming.c.quote_timestamp,
                        changed,
                        or_(Asset.ingested_at.is_(None), Asset.ingested_at <= received_at),
                    ),
                ),
            )
            .values(
                **quote_values,
                quote_timestamp=incoming.c.quote_timestamp,
                ingested_at=received_at,
                market_state=feed.market_state,
                quote_status="AVAILABLE",
            )
            .execution_options(synchronize_session=False),
        )
        return result.rowcount


def fetch_massive_sessions(key):
    local_now = datetime.now(NEW_YORK)
    day = local_now.date()
    # Massive releases completed US daily bars at 20:15 New York time.
    if local_now.time() < time(20, 15):
        day -= timedelta(days=1)
    sessions = []
    for offset in range(8):
        session_date = day - timedelta(days=offset)
        if session_date.weekday() >= 5:
            continue
        payload = request_json(
            f"{MASSIVE_CLOSES}/{session_date}",
            {"adjusted": "true", "include_otc": "false"},
            {"Authorization": f"Bearer {key}"},
        )
        if payload.get("status") != "OK":
            raise ValueError(f"Massive did not return complete daily data for {session_date}")
        bars = payload.get("results") or []
        if bars:
            sessions.append((session_date, {bar["T"]: bar for bar in bars}))
            if len(sessions) == 2:
                break

    if not sessions:
        raise ValueError("No completed Massive US session was found")
    return sessions


def ingest_massive():
    key = os.getenv("MASSIVE_API_KEY")
    if not key:
        raise ValueError("MASSIVE_API_KEY is missing")
    assets = get_catalog(MASSIVE)
    sessions = fetch_massive_sessions(key)
    received_at = datetime.now(timezone.utc)
    session_date, latest = sessions[0]
    previous = sessions[1][1] if len(sessions) > 1 else {}
    quotes = []
    missing = []
    for asset in assets:
        # Massive uses a dot for US share classes, including BRK.B.
        ticker = asset.symbol.replace("-", ".")
        bar = latest.get(ticker, {})
        close = price_value(bar.get("c"))
        if close is None:
            missing.append(asset.public_id)
            continue
        try:
            timestamp = quote_timestamp(bar.get("t"), divisor=1000)
            if timestamp.astimezone(NEW_YORK).date() != session_date:
                raise ValueError("Bar does not belong to the requested US session")
        except ValueError as exc:
            logger.warning("Skipping Massive %s: %s", ticker, exc)
            missing.append(asset.public_id)
            continue
        prior_close = price_value(previous.get(ticker, {}).get("c"))
        change = (
            decimal_value((close / prior_close - 1) * 100, scale=6, whole_digits=6)
            if prior_close is not None else None
        )
        quotes.append(Quote(
            asset.id, asset.symbol, ticker, timestamp, close, prior_close,
            open=price_value(bar.get("o")),
            high=price_value(bar.get("h")),
            low=price_value(bar.get("l")),
            volume=decimal_value(bar.get("v"), scale=8, whole_digits=20),
            change_percent=change,
        ))

    updated = save_quotes(MASSIVE, quotes, received_at)
    logger.info(
        "Massive US session %s: %s updated, %s skipped, %s without a valid bar out of %s",
        session_date, updated, len(quotes) - updated, len(missing), len(assets),
    )
    if missing:
        logger.info("No Massive bar for: %s", ", ".join(missing))
    return bool(quotes)


def kraken_result(endpoint, params=None):
    payload = request_json(f"{KRAKEN_API}/{endpoint}", params)
    errors = payload.get("error", [])
    if errors:
        message = ", ".join(errors)
        if "rate limit" in message.lower() or "throttl" in message.lower():
            raise RateLimitError("Kraken rate limit reached")
        raise ValueError(message)
    result = payload.get("result")
    if not isinstance(result, dict):
        raise ValueError("Invalid Kraken response")
    return result


def ingest_kraken():
    assets = get_catalog(KRAKEN)
    pairs = kraken_result("AssetPairs")
    usd_pairs = {
        pair["wsname"]: (pair_id, pair["altname"])
        for pair_id, pair in pairs.items()
        if pair.get("status") == "online"
        and pair.get("quote") in {"USD", "ZUSD"}
        and pair.get("wsname")
        and pair.get("altname")
    }
    quotes = []
    failed = 0
    missing = []
    attempted = 0
    for asset in assets:
        base = KRAKEN_BASE_CODES.get(asset.symbol, asset.symbol)
        pair = usd_pairs.get(f"{base}/USD")
        if pair is None:
            missing.append(asset.public_id)
            continue
        pair_id, ticker = pair
        sleep(1)
        attempted += 1
        try:
            trade = kraken_result("Trades", {"pair": ticker, "count": 1})[pair_id][-1]
            price = price_value(trade[0])
            timestamp = quote_timestamp(trade[2])
            if price is None:
                raise ValueError("Invalid trade price")
            quotes.append(Quote(asset.id, asset.symbol, ticker, timestamp, price))
        except RateLimitError as exc:
            failed += 1
            logger.warning("%s. Stopping requests and saving valid trades collected so far.", exc)
            break
        except HTTPError as exc:
            failed += 1
            logger.warning("Kraken returned HTTP %s for %s", exc.code, asset.public_id)
            if exc.code in {401, 403, 429}:
                break
        except (URLError, TimeoutError) as exc:
            failed += 1
            logger.warning("Kraken transport failed for %s: %s", asset.public_id, exc)
            break
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            failed += 1
            logger.warning("Skipping Kraken %s: %s", asset.public_id, exc)

    updated = save_quotes(KRAKEN, quotes, datetime.now(timezone.utc))
    unattempted = len(assets) - attempted - len(missing)
    logger.info(
        "Kraken USD spot: %s updated, %s skipped, %s failed, %s unattempted, %s without pairs out of %s",
        updated, len(quotes) - updated, failed, unattempted, len(missing), len(assets),
    )
    if missing:
        logger.info("No active Kraken USD pair for: %s", ", ".join(missing))
    return bool(quotes) and not failed


def fetch_nse_session(file_type, session_date):
    if file_type == "cash":
        file_name = f"BhavCopy_NSE_CM_0_0_0_{session_date:%Y%m%d}_F_0000.csv"
        path = f"content/cm/{file_name}.zip"
    elif file_type == "derivatives":
        file_name = f"BhavCopy_NSE_FO_0_0_0_{session_date:%Y%m%d}_F_0000.csv"
        path = f"content/fo/{file_name}.zip"
    else:
        file_name = f"ind_close_all_{session_date:%d%m%Y}.csv"
        path = f"content/indices/{file_name}"
    try:
        with urlopen(f"{NSE_ARCHIVE}/{path}", timeout=20) as response:
            raw = response.read()
    except HTTPError as exc:
        if exc.code == 404:
            return []
        raise

    if file_type in {"cash", "derivatives"}:
        try:
            with ZipFile(BytesIO(raw)) as archive:
                raw = archive.read(file_name)
        except (BadZipFile, KeyError) as exc:
            raise ValueError("NSE returned an invalid report archive") from exc
    return list(csv.DictReader(StringIO(raw.decode("utf-8-sig"), newline="")))


def fetch_nse_report(file_type):
    local_now = datetime.now(INDIA)
    day = local_now.date() - timedelta(days=local_now.hour < 18)
    for offset in range(8):
        session_date = day - timedelta(days=offset)
        if session_date.weekday() < 5:
            records = fetch_nse_session(file_type, session_date)
            if records:
                return session_date, records
    raise ValueError(f"No recent NSE {file_type} report was found")


def nse_cash_quotes(assets, session_date, records):
    rows = defaultdict(list)
    for row in records:
        if (
            row.get("TradDt") == session_date.isoformat()
            and row.get("FinInstrmTp") == "STK"
            and row.get("SctySrs") == "EQ"
        ):
            rows[row["TckrSymb"]].append(row)

    # Cash bhavcopy reports contain a date. Store its India-local date anchor.
    timestamp = datetime.combine(session_date, time.min, tzinfo=INDIA)
    for asset in assets:
        matches = rows[asset.symbol]
        if len(matches) != 1:
            continue
        row = matches[0]
        if asset.public_id.endswith(".BO"):
            # This one legacy app ID refers to an NSE-listed ETF in the catalog.
            if asset.public_id != "PSUBNKBEES.BO" or row.get("ISIN") != "INF204KB16I7":
                continue
        close = price_value(row.get("ClsPric"))
        if close is None:
            continue
        prior_close = price_value(row.get("PrvsClsgPric"))
        change = (
            decimal_value((close / prior_close - 1) * 100, scale=6, whole_digits=6)
            if prior_close is not None else None
        )
        yield Quote(
            asset.id, asset.symbol, asset.symbol, timestamp, close, prior_close,
            open=price_value(row.get("OpnPric")),
            high=price_value(row.get("HghPric")),
            low=price_value(row.get("LwPric")),
            volume=decimal_value(row.get("TtlTradgVol"), scale=8, whole_digits=20),
            change_percent=change,
        )


def nse_index_quotes(assets, session_date, records):
    rows = {
        row["Index Name"].strip().casefold(): row
        for row in records
        if row.get("Index Name") and row.get("Index Date") == session_date.strftime("%d-%m-%Y")
    }
    timestamp = datetime.combine(session_date, time.min, tzinfo=INDIA)
    for asset in assets:
        row = rows.get(NSE_INDEX_NAMES.get(asset.symbol, "").casefold())
        if row is None:
            continue
        close = price_value(row.get("Closing Index Value"))
        if close is None:
            continue
        points = decimal_value(row.get("Points Change"))
        yield Quote(
            asset.id, asset.symbol, row["Index Name"].strip(), timestamp, close,
            previous_close=price_value(close - points) if points is not None else None,
            open=price_value(row.get("Open Index Value")),
            high=price_value(row.get("High Index Value")),
            low=price_value(row.get("Low Index Value")),
            change_percent=decimal_value(row.get("Change(%)"), scale=6, whole_digits=6),
        )


def ingest_nse(feed, file_type, parse):
    assets = get_catalog(feed)
    session_date, records = fetch_nse_report(file_type)
    quotes = list(parse(assets, session_date, records))
    updated = save_quotes(feed, quotes, datetime.now(timezone.utc))
    matched = {quote.asset_id for quote in quotes}
    missing = [asset.public_id for asset in assets if asset.id not in matched]
    logger.info(
        "NSE %s session %s: %s updated, %s skipped, %s without a matching close out of %s",
        file_type, session_date, updated, len(quotes) - updated, len(missing), len(assets),
    )
    if missing:
        logger.info("No NSE close for: %s", ", ".join(missing))
    return bool(quotes)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", choices=("all", "massive", "kraken", "nse"), default="all")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    successful = True
    jobs = (
        ("massive", ingest_massive, ()),
        ("kraken", ingest_kraken, ()),
        ("nse-cash", ingest_nse, (NSE_CASH, "cash", nse_cash_quotes)),
        ("nse-index", ingest_nse, (NSE_INDEX, "index", nse_index_quotes)),
    )
    for source, ingest, arguments in jobs:
        if args.source in ("all", source) or (args.source == "nse" and source.startswith("nse-")):
            try:
                successful = ingest(*arguments) and successful
            except HTTPError as exc:
                logger.error("%s returned HTTP %s", source, exc.code)
                successful = False
            except (URLError, TimeoutError, ValueError) as exc:
                logger.error("%s could not refresh prices: %s", source, exc)
                successful = False
    raise SystemExit(0 if successful else 1)


if __name__ == "__main__":
    main()
