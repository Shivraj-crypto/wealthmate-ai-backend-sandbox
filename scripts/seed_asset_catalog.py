"""Seed the audited catalog with python -m scripts.seed_asset_catalog."""

import argparse
import csv
from pathlib import Path

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Connection

from app.database import engine
from app.fixed_income import FIXED_INCOME, TREASURY_YIELDS
from app.models import Asset, AssetProviderSymbol, Bond


AUDIT_PATH = Path(__file__).resolve().parents[1] / "asset_provider_mapping_audit.csv"
CATEGORIES = {
    "stocks": "STOCK",
    "indices": "INDEX",
    "etfs": "ETF",
    "mutual-funds": "MUTUAL_FUND",
    "bonds": "BOND",
    "futures-options": "FNO_FAMILY",
    "commodities": "COMMODITY",
    "crypto": "CRYPTO",
}
MARKETS = {"us": "US", "india": "IN", "global": "GLOBAL"}
ASSET_KEY = ("symbol", "market", "exchange")
PROVIDER_KEY = ("provider", "provider_symbol", "provider_market", "provider_exchange")


def asset_values(row: dict[str, str]) -> dict:
    public_id = row["public_id"]
    category = CATEGORIES[row["category"]]
    market = MARKETS[row["market"]]
    exchange, separator, symbol = row["catalog_identifier"].partition(":")
    if not separator:
        symbol, exchange = exchange, "UNKNOWN"
    if market == "IN" and category in {"STOCK", "ETF", "INDEX"}:
        provider_symbol = row["provider_symbol"]
        exchange = "BSE" if provider_symbol.endswith(".BO") or provider_symbol == "^BSESN" else "NSE"
    if category == "FNO_FAMILY":
        # The catalog includes listed assets and derivative families for the same symbol.
        symbol = public_id

    fields = {
        "public_id": public_id,
        "symbol": symbol,
        "name": row["name"],
        "category": category,
        "market": market,
        "exchange": exchange,
        "currency": row["expected_currency"],
        "quote_status": "NOT_APPLICABLE" if category == "FNO_FAMILY" else "PENDING",
    }
    for key, value in fields.items():
        if not value or len(value) > Asset.__table__.c[key].type.length:
            raise ValueError(f"{public_id!r}: invalid {key}")
    return fields


def provider_values(row: dict[str, str], asset: dict) -> dict | None:
    provider = row["provider"]
    symbol = row["provider_symbol"]
    is_nav_verified = provider == "MFAPI" and row["status"] == "NAV_VERIFIED"
    is_yahoo_candidate = provider == "YAHOO" and asset["category"] != "FNO_FAMILY"
    if not symbol or not (is_nav_verified or is_yahoo_candidate):
        return None

    return {
        "provider": provider,
        "provider_symbol": symbol,
        "provider_market": asset["market"],
        "provider_exchange": asset["exchange"],
        "is_primary": is_nav_verified,
        "is_active": is_nav_verified,
    }


def read_audit(path: Path) -> tuple[list[dict], dict[str, dict], list[str]]:
    assets = []
    mappings = {}
    retired_bonds = []
    public_ids = set()
    asset_keys = set()
    provider_keys = set()
    with path.open(newline="", encoding="utf-8-sig") as source:
        for row in csv.DictReader(source):
            asset = asset_values(row)
            public_id = asset["public_id"]
            if asset["category"] == "BOND":
                retired_bonds.append(public_id)
                continue
            if asset["category"] == "FNO_FAMILY" and asset["market"] != "US":
                continue
            asset_key = tuple(asset[key] for key in ASSET_KEY)
            if public_id in public_ids or asset_key in asset_keys:
                raise ValueError(f"{public_id}: duplicate catalog identity")
            public_ids.add(public_id)
            asset_keys.add(asset_key)
            assets.append(asset)

            mapping = provider_values(row, asset)
            if mapping is not None:
                provider_key = tuple(mapping[key] for key in PROVIDER_KEY)
                if provider_key in provider_keys:
                    raise ValueError(f"{public_id}: duplicate provider identity {provider_key}")
                provider_keys.add(provider_key)
                mappings[public_id] = mapping

    if not assets:
        raise ValueError(f"{path}: no catalog rows")
    return assets, mappings, retired_bonds


def add_fixed_income(assets, mappings):
    by_public_id = {asset["public_id"]: asset for asset in assets}
    for ticker, (name, _) in FIXED_INCOME.items():
        is_indian = ticker.endswith(".NS")
        fields = {
            "public_id": ticker,
            "symbol": ticker.removesuffix(".NS"),
            "name": name,
            "category": "INDEX" if ticker in TREASURY_YIELDS else "ETF",
            "market": "IN" if is_indian else "US",
            "exchange": "NSE" if is_indian else "UNKNOWN",
            "currency": "INR" if is_indian else "USD",
            "quote_status": "PENDING",
        }
        existing = by_public_id.get(ticker)
        if existing is None:
            assets.append(fields)
        elif any(existing[key] != fields[key] for key in (*ASSET_KEY, "category", "currency")):
            raise ValueError(f"{ticker}: fixed-income entry conflicts with its audited identity")
        mappings[ticker] = {
            "provider": "YAHOO",
            "provider_symbol": ticker,
            "provider_market": fields["market"],
            "provider_exchange": fields["exchange"],
            "is_primary": False,
            "is_active": False,
        }
    assets.sort(key=lambda asset: tuple(asset[key] for key in ASSET_KEY))


def retire_individual_bonds(connection, public_ids):
    ids = select(Asset.id).where(Asset.category == "BOND", Asset.public_id.in_(public_ids))
    with_for_update = connection.execute(ids.with_for_update()).scalars().all()
    if not with_for_update:
        return
    connection.execute(delete(Bond).where(Bond.asset_id.in_(with_for_update)))
    connection.execute(delete(AssetProviderSymbol).where(AssetProviderSymbol.asset_id.in_(with_for_update)))
    connection.execute(delete(Asset).where(Asset.id.in_(with_for_update)))


def seed_catalog(
    connection: Connection, assets: list[dict], mappings: dict[str, dict],
) -> None:
    for start in range(0, len(assets), 250):
        batch = assets[start:start + 250]
        asset_insert = insert(Asset).values(batch)
        connection.execute(
            asset_insert.on_conflict_do_update(
                constraint="unique_asset_symbol_market_exchange",
                set_={
                    "public_id": asset_insert.excluded.public_id,
                    "category": asset_insert.excluded.category,
                    "updated_at": func.now(),
                },
                where=(
                    (Asset.public_id == func.concat("LEGACY:", Asset.id))
                    & (func.upper(Asset.category) == asset_insert.excluded.category)
                    & (Asset.currency == asset_insert.excluded.currency)
                ),
            ),
        )

    asset_ids = {}
    for start in range(0, len(assets), 250):
        batch = assets[start:start + 250]
        public_ids = [asset["public_id"] for asset in batch]
        stored = connection.execute(
            select(Asset.id, Asset.public_id, Asset.symbol, Asset.market, Asset.exchange)
            .where(Asset.public_id.in_(public_ids)),
        ).mappings()
        stored_by_id = {asset["public_id"]: asset for asset in stored}
        for asset in batch:
            public_id = asset["public_id"]
            saved = stored_by_id.get(public_id)
            if saved is None or any(saved[key] != asset[key] for key in ASSET_KEY):
                raise ValueError(f"{public_id}: catalog identity conflicts with an existing asset")
            asset_ids[public_id] = saved["id"]

    mapping_rows = [
        {"asset_id": asset_ids[public_id], **mapping}
        for public_id, mapping in mappings.items()
    ]
    mapping_rows.sort(key=lambda row: tuple(row[key] for key in PROVIDER_KEY))
    for start in range(0, len(mapping_rows), 250):
        batch = mapping_rows[start:start + 250]
        mapping_insert = insert(AssetProviderSymbol).values(batch)
        # Activation and primary selection can later be changed by provider verification.
        connection.execute(mapping_insert.on_conflict_do_nothing(constraint="uq_asset_provider_identity"))
        expected = {tuple(row[key] for key in PROVIDER_KEY): row["asset_id"] for row in batch}
        columns = [getattr(AssetProviderSymbol, key) for key in PROVIDER_KEY]
        existing = connection.execute(
            select(AssetProviderSymbol.asset_id, *columns)
            .where(AssetProviderSymbol.asset_id.in_(expected.values())),
        ).mappings()
        found = {tuple(row[key] for key in PROVIDER_KEY): row["asset_id"] for row in existing}
        if any(found.get(key) != asset_id for key, asset_id in expected.items()):
            raise ValueError("An audited provider symbol is already assigned to another asset")

    bond_insert = insert(Bond).values([
        {"asset_id": asset_ids[ticker], "bond_type": bond_type}
        for ticker, (_, bond_type) in FIXED_INCOME.items()
    ])
    connection.execute(bond_insert.on_conflict_do_update(
        constraint="uq_bonds_asset_id", set_={"bond_type": bond_insert.excluded.bond_type},
        where=Bond.bond_type.is_distinct_from(bond_insert.excluded.bond_type),
    ))
    for ticker, (name, _) in FIXED_INCOME.items():
        connection.execute(update(Asset).where(
            Asset.id == asset_ids[ticker], Asset.name != name,
        ).values(name=name))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--audit", type=Path, default=AUDIT_PATH)
    args = parser.parse_args()

    assets, mappings, retired_bonds = read_audit(args.audit)
    add_fixed_income(assets, mappings)
    with engine.begin() as connection:
        retire_individual_bonds(connection, retired_bonds)
        seed_catalog(connection, assets, mappings)
    print(f"Seeded catalog with {len(assets):,} assets, {len(mappings):,} provider mappings, "
          f"and {len(FIXED_INCOME):,} fixed-income listings.")


if __name__ == "__main__":
    main()
