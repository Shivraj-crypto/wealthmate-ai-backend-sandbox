"""Import daily clean bond prices per 100 face value from provider CSV exports."""

import argparse
import csv
import logging
import os
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy import select

from ..database import SessionLocal
from ..models import Asset, AssetProviderSymbol, Bond
from .asset_history import daily_point, save_history
from .market_price_ingestion import INDIA, NEW_YORK, decimal_value, price_value


logger = logging.getLogger(__name__)
STALE_AFTER = timedelta(days=7)


@dataclass(frozen=True)
class BondMarket:
    code: str
    currency: str
    identifier: str
    zone: ZoneInfo
    path_env: str
    providers: tuple[str, ...]


MARKETS = {
    "us": BondMarket("US", "USD", "cusip", NEW_YORK, "US_BOND_PRICE_CSV", ("FEDINVEST", "CME_GOVPX")),
    "india": BondMarket("IN", "INR", "isin", INDIA, "INDIA_BOND_PRICE_CSV", ("CCIL", "FBIL")),
}


@dataclass(frozen=True)
class BondPrice:
    price_date: date
    clean_price: Decimal
    provider: str
    yield_pct: Decimal | None


def read_daily_prices(path, market, identifiers, today, *, include_history=False):
    required = {market.identifier, "price_date", "clean_price", "provider"}
    latest = {}
    seen = {}
    with Path(path).open(encoding="utf-8-sig", newline="") as source:
        reader = csv.DictReader(source, strict=True)
        columns = reader.fieldnames or []
        if not required.issubset(columns) or len(set(columns)) != len(columns):
            raise ValueError(f"CSV requires unique columns including {', '.join(sorted(required))}")

        for row in reader:
            identifier = (row[market.identifier] or "").strip().upper()
            if identifier not in identifiers:
                continue
            try:
                if None in row or any(row[key] is None for key in required):
                    raise ValueError("incomplete row")
                raw_date = row["price_date"].strip()
                price_date = date.fromisoformat(raw_date)
                if price_date.isoformat() != raw_date or price_date > today:
                    raise ValueError("price_date must be YYYY-MM-DD and no later than today in the bond market")
                price = price_value(row["clean_price"].strip())
                if price is None:
                    raise ValueError("clean_price must be a positive price per 100 face value")
                provider = row["provider"].strip().upper()
                if provider not in market.providers:
                    raise ValueError(f"provider must be one of {', '.join(market.providers)}")
                raw_yield = (row.get("yield_pct") or "").strip()
                yield_pct = decimal_value(raw_yield, scale=6, whole_digits=6) if raw_yield else None
                if raw_yield and yield_pct is None:
                    raise ValueError("yield_pct must be a number in percentage points")
                quote = BondPrice(price_date, price, provider, yield_pct)
                key = identifier, price_date
                if key in seen and seen[key] != quote:
                    raise ValueError("conflicting quotes for the same bond and date")
            except ValueError as exc:
                raise ValueError(f"CSV line {reader.line_num} ({identifier}): {exc}") from exc

            seen[key] = quote
            if identifier not in latest or latest[identifier].price_date < price_date:
                latest[identifier] = quote
    return (latest, seen) if include_history else latest


def ingest_bond_prices(market_name, path=None):
    market = MARKETS[market_name]
    path = path or os.getenv(market.path_env)
    if not path:
        logger.info("%s bond prices are unconfigured. Set %s to a daily CSV.", market.code, market.path_env)
        return False

    received_at = datetime.now(timezone.utc)
    today = received_at.astimezone(market.zone).date()
    criteria = (Asset.category == "BOND", Asset.market == market.code, Asset.currency == market.currency)
    try:
        with SessionLocal() as db:
            identifiers = set(db.scalars(select(Asset.symbol).where(*criteria)))
        quotes, observations = read_daily_prices(path, market, identifiers, today, include_history=True)
    except (OSError, UnicodeError, ValueError, csv.Error) as exc:
        logger.error("%s bond price import failed: %s", market.code, exc)
        return False
    if not quotes:
        logger.warning("%s bond price CSV has no matching catalog identifiers", market.code)
        return False

    history = {}
    for (identifier, _), quote in observations.items():
        history.setdefault(identifier, {}).setdefault(quote.provider, []).append(
            daily_point(quote.price_date, quote.clean_price, market.zone)
        )

    saved = retained = unchanged = stale = 0
    with SessionLocal.begin() as db:
        assets = db.scalars(
            select(Asset).where(*criteria, Asset.symbol.in_(quotes)).order_by(Asset.id).with_for_update()
        ).all()
        asset_ids = [asset.id for asset in assets]
        bond_details = {bond.asset_id: bond for bond in db.scalars(select(Bond).where(Bond.asset_id.in_(asset_ids)))}
        mappings = {}
        for mapping in db.scalars(
            select(AssetProviderSymbol).where(AssetProviderSymbol.asset_id.in_(asset_ids))
        ):
            mappings.setdefault(mapping.asset_id, []).append(mapping)

        for asset in assets:
            for provider, points in history[asset.symbol].items():
                save_history(db, asset.id, provider, "1d", points, received_at)
            quote = quotes[asset.symbol]
            timestamp = datetime.combine(quote.price_date, time.min, market.zone)
            stored_date = asset.quote_timestamp.astimezone(market.zone).date() if asset.quote_timestamp else None
            if stored_date and (
                stored_date > quote.price_date
                or (stored_date == quote.price_date and asset.ingested_at and asset.ingested_at > received_at)
            ):
                retained += 1
                continue

            status = "STALE" if today - quote.price_date > STALE_AFTER else "AVAILABLE"
            market_state = "MARK_TO_MARKET" if quote.provider in ("CCIL", "FBIL") else "EOD"
            asset_mappings = mappings.get(asset.id, ())
            selected = next((
                mapping for mapping in asset_mappings
                if (mapping.provider, mapping.provider_symbol, mapping.provider_market, mapping.provider_exchange)
                == (quote.provider, asset.symbol, asset.market, asset.exchange)
            ), None)
            details = bond_details.get(asset.id)
            yield_changed = quote.yield_pct is not None and (
                details is None or details.yield_as_of is None
                or details.yield_as_of < quote.price_date
                or (details.yield_as_of == quote.price_date and details.yield_pct != quote.yield_pct)
            )
            if (
                stored_date == quote.price_date and asset.current_price == quote.clean_price
                and asset.quote_status == status and asset.market_state == market_state
                and selected is not None and selected.is_primary and selected.is_active and not yield_changed
            ):
                unchanged += 1
                continue

            for mapping in asset_mappings:
                if mapping is not selected and mapping.is_primary:
                    mapping.is_primary = False
                    mapping.is_active = False
            # Release any older primary alias for the same provider before promoting this mapping.
            db.flush()
            if selected is None:
                selected = AssetProviderSymbol(
                    asset_id=asset.id,
                    provider=quote.provider,
                    provider_symbol=asset.symbol,
                    provider_market=asset.market,
                    provider_exchange=asset.exchange,
                )
                db.add(selected)
            selected.is_primary = True
            selected.is_active = True

            asset.current_price = quote.clean_price
            asset.quote_timestamp = timestamp
            asset.ingested_at = received_at
            asset.quote_status = status
            asset.market_state = market_state
            if details is None:
                details = Bond(asset_id=asset.id)
                db.add(details)
            if yield_changed:
                details.yield_pct = quote.yield_pct
                details.yield_as_of = quote.price_date

            saved += 1
            stale += status == "STALE"

    missing = len(identifiers.difference(quotes))
    logger.info(
        "%s bond prices: %s saved (%s stale), %s unchanged, %s kept newer, %s missing out of %s",
        market.code, saved, stale, unchanged, retained, missing, len(identifiers),
    )
    return bool(saved or unchanged or retained)


def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog=(
            "CSV columns: cusip (US) or isin (India), price_date (YYYY-MM-DD), clean_price, provider, "
            "and optional yield_pct (percentage points). US providers: FEDINVEST or CME_GOVPX. "
            "India providers: CCIL or FBIL."
        ),
    )
    parser.add_argument("market", choices=MARKETS)
    parser.add_argument("csv", nargs="?", help="Defaults to US_BOND_PRICE_CSV or INDIA_BOND_PRICE_CSV")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    return 0 if ingest_bond_prices(args.market, args.csv) else 1


if __name__ == "__main__":
    raise SystemExit(main())
