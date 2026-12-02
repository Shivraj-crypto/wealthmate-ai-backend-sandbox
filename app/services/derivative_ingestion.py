"""Link F&O catalog families and refresh U.S. rolling futures references."""

from sqlalchemy import func, or_, select
from sqlalchemy.dialects.postgresql import insert

from ..database import SessionLocal
from ..models import Asset, FnoFamily
from .stock_ingestion import ingest_bulk_prices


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


def _us_families():
    with SessionLocal.begin() as db:
        assets = db.execute(
            select(Asset.id, Asset.symbol, Asset.public_id, Asset.category)
            .where(Asset.market == "US", Asset.is_listed.is_(True),
                   Asset.category.in_(("STOCK", "INDEX", "ETF", "FNO_FAMILY"))),
        ).all()
        ids_by_public_id = {asset.public_id: asset.id for asset in assets}
        families = {}
        for asset in assets:
            if asset.category != "FNO_FAMILY":
                continue
            root = asset.symbol.removeprefix(FAMILY_PREFIX)
            if root.endswith("-OPTIONS"):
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
                {
                    "family_asset_id": asset_id,
                    "underlying_asset_id": underlying,
                    "reference_symbol": root + "=F" if root in US_FUTURES_UNDERLYINGS else None,
                }
                for root, (asset_id, underlying) in families.items()
            ])
            db.execute(statement.on_conflict_do_update(
                index_elements=[FnoFamily.family_asset_id],
                set_={
                    "underlying_asset_id": func.coalesce(FnoFamily.underlying_asset_id, statement.excluded.underlying_asset_id),
                    "reference_symbol": func.coalesce(FnoFamily.reference_symbol, statement.excluded.reference_symbol),
                    "updated_at": func.now(),
                },
                where=or_(
                    FnoFamily.underlying_asset_id.is_(None) & statement.excluded.underlying_asset_id.is_not(None),
                    FnoFamily.reference_symbol.is_(None) & statement.excluded.reference_symbol.is_not(None),
                ),
            ))
    return families


def ingest_yahoo_derivatives():
    families = _us_families()
    benchmarks = tuple(FAMILY_PREFIX + root for root in families if root in US_FUTURES_UNDERLYINGS)
    return ingest_bulk_prices(public_ids=benchmarks) if benchmarks else False
