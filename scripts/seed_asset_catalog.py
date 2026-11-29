"""Seed the audited catalog with python -m scripts.seed_asset_catalog."""

import argparse
import csv
import re
from datetime import date
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Connection

from app.database import engine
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
TREASURY_EVIDENCE = re.compile(r"Exact CUSIP; ([^;]+); maturity (\d{4}-\d{2}-\d{2}); [^;]+")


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
    is_treasury_metadata = provider == "US_TREASURY" and row["status"] == "METADATA_VERIFIED"
    is_yahoo_candidate = provider == "YAHOO" and asset["category"] != "FNO_FAMILY"
    if not symbol or not (is_nav_verified or is_treasury_metadata or is_yahoo_candidate):
        return None

    return {
        "provider": provider,
        "provider_symbol": symbol,
        "provider_market": asset["market"],
        "provider_exchange": asset["exchange"],
        "is_primary": is_nav_verified,
        "is_active": is_nav_verified,
    }


def treasury_bond_values(row: dict[str, str]) -> dict | None:
    if row["provider"] != "US_TREASURY" or row["status"] != "METADATA_VERIFIED":
        return None

    evidence = TREASURY_EVIDENCE.fullmatch(row["evidence"])
    if evidence is None or row["provider_symbol"] != row["catalog_identifier"]:
        raise ValueError(f"{row['public_id']}: invalid Treasury metadata evidence")
    bond_type, maturity = evidence.groups()
    if not row["name"].endswith(maturity):
        raise ValueError(f"{row['public_id']}: Treasury maturity disagrees with the catalog")
    return {
        "issuer": "U.S. Treasury",
        "bond_type": bond_type,
        "maturity_date": date.fromisoformat(maturity),
    }


def read_audit(path: Path) -> tuple[list[dict], dict[str, dict], dict[str, dict]]:
    assets = []
    mappings = {}
    bonds = {}
    public_ids = set()
    asset_keys = set()
    provider_keys = set()
    with path.open(newline="", encoding="utf-8-sig") as source:
        for row in csv.DictReader(source):
            asset = asset_values(row)
            public_id = asset["public_id"]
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

            bond = treasury_bond_values(row)
            if bond is not None:
                bonds[public_id] = bond

    if not assets:
        raise ValueError(f"{path}: no catalog rows")
    assets.sort(key=lambda asset: tuple(asset[key] for key in ASSET_KEY))
    return assets, mappings, bonds


def seed_catalog(
    connection: Connection, assets: list[dict], mappings: dict[str, dict], bonds: dict[str, dict],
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

    if bonds:
        bond_insert = insert(Bond).values([
            {"asset_id": asset_ids[public_id], **details} for public_id, details in bonds.items()
        ])
        connection.execute(bond_insert.on_conflict_do_nothing(constraint="uq_bonds_asset_id"))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--audit", type=Path, default=AUDIT_PATH)
    args = parser.parse_args()

    assets, mappings, bonds = read_audit(args.audit)
    with engine.begin() as connection:
        seed_catalog(connection, assets, mappings, bonds)
    print(f"Seeded catalog with {len(assets):,} assets, {len(mappings):,} provider mappings, "
          f"and {len(bonds):,} verified bond records.")


if __name__ == "__main__":
    main()
