"""Refresh sovereign bond reference details from U.S. Treasury and RBI records."""

import logging
import re
from datetime import date, datetime
from urllib.request import urlopen

from bs4 import BeautifulSoup
from sqlalchemy import func, or_, select
from sqlalchemy.dialects.postgresql import insert

from app.database import SessionLocal
from app.models import Asset, Bond
from app.services.market_price_ingestion import decimal_value, request_json


TREASURY_AUCTIONS = (
    "https://api.fiscaldata.treasury.gov/services/api/fiscal_service/v1/accounting/od/"
    "treasury_securities_auctions_v2"
)
RBI_OUTSTANDING_SECURITIES = "https://www.rbi.org.in/scripts/bs_viewcontent.aspx?Id=1956"
COUPON_PATTERN = re.compile(r"(\d+(?:\.\d+)?)%")
REFERENCE_FIELDS = ("issuer", "bond_type", "coupon_rate", "issue_date", "maturity_date")
logger = logging.getLogger(__name__)


def treasury_details(cusips):
    rows = request_json(TREASURY_AUCTIONS, {
        "filter": f"cusip:in:({','.join(sorted(cusips))})",
        "page[size]": 1000,
    })["data"]
    details = {}
    for row in rows:
        cusip = row["cusip"]
        if cusip not in cusips:
            continue
        if row["reopening"] == "Yes":
            continue
        details[cusip] = {
            "issuer": "U.S. Treasury",
            "bond_type": "TIPS" if row["inflation_protected"] == "Yes" else row["security_type"],
            "coupon_rate": decimal_value(row["int_rate"], scale=6, whole_digits=6),
            "issue_date": date.fromisoformat(row["issue_date"]),
            "maturity_date": date.fromisoformat(row["maturity_date"]),
        }
    return details


def india_details(isins):
    with urlopen(RBI_OUTSTANDING_SECURITIES, timeout=20) as response:
        document = BeautifulSoup(response.read(), "html.parser")
    details = {}
    for row in document.find_all("tr"):
        cells = row.find_all("td", recursive=False)
        if len(cells) < 5:
            continue
        isin = cells[1].get_text(strip=True)
        if isin not in isins:
            continue
        label = cells[2].get_text(" ", strip=True)
        coupon = COUPON_PATTERN.match(label)
        details[isin] = {
            "issuer": "Government of India",
            "bond_type": "Sovereign Green Bond" if "SGrB" in label else "G-Sec",
            "coupon_rate": decimal_value(coupon[1], scale=6, whole_digits=6) if coupon else None,
            "issue_date": datetime.strptime(cells[3].get_text(strip=True), "%d-%b-%Y").date(),
            "maturity_date": datetime.strptime(cells[4].get_text(strip=True), "%d-%b-%Y").date(),
        }
    return details


def refresh_bond_metadata():
    catalog_query = select(Asset.id, Asset.symbol, Asset.market, Asset.name).where(
        Asset.category == "BOND",
        or_(
            (Asset.market == "US") & (Asset.currency == "USD"),
            (Asset.market == "IN") & (Asset.currency == "INR"),
        ),
    ).order_by(Asset.id)
    with SessionLocal() as db:
        catalog = db.execute(catalog_query).all()
    if not catalog:
        raise ValueError("The sovereign bond catalog is empty")

    cusips = {asset.symbol for asset in catalog if asset.market == "US"}
    isins = {asset.symbol for asset in catalog if asset.market == "IN"}
    details_by_market = {
        "US": treasury_details(cusips) if cusips else {},
        "IN": india_details(isins) if isins else {},
    }
    values = []
    issues = []
    for asset in catalog:
        details = details_by_market[asset.market].get(asset.symbol)
        if not details:
            issues.append(f"{asset.symbol} missing from official records")
            continue
        coupon = COUPON_PATTERN.search(asset.name)
        if (
            not coupon
            or details["coupon_rate"] != decimal_value(coupon[1], scale=6, whole_digits=6)
            or not asset.name.endswith(details["maturity_date"].isoformat())
            or not details["issue_date"] < details["maturity_date"]
        ):
            issues.append(f"{asset.symbol} coupon, issue date, or maturity failed validation")
            continue
        values.append({"asset_id": asset.id, **details})
    if issues:
        raise ValueError("; ".join(issues))

    statement = insert(Bond).values(values)
    updates = {field: statement.excluded[field] for field in REFERENCE_FIELDS}
    with SessionLocal.begin() as db:
        result = db.execute(statement.on_conflict_do_update(
            constraint="uq_bonds_asset_id",
            set_={**updates, 'updated_at': func.now()},
            where=or_(*(Bond.__table__.c[field].is_distinct_from(value) for field, value in updates.items())),
        ))
    logger.info("Sovereign bond reference details: %s verified and %s changed", len(values), result.rowcount)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    refresh_bond_metadata()
