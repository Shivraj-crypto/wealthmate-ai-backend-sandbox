"""Refresh daily NAVs for active Indian mutual fund mappings."""

import json
import logging
import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from time import sleep
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from sqlalchemy import and_, or_, select, update

from ..database import SessionLocal
from ..models import Asset, AssetProviderSymbol
from .asset_history import daily_point, save_history


logger = logging.getLogger(__name__)
INDIA = ZoneInfo("Asia/Kolkata")
MFAPI_URL = "https://api.mfapi.in/mf"
REQUEST_SPACING_SECONDS = 0.5


def fetch_latest_nav(scheme_code: str) -> tuple[datetime, Decimal]:
    if not re.fullmatch(r"[0-9]{6}", scheme_code):
        raise ValueError("Invalid AMFI scheme code")

    request = Request(f"{MFAPI_URL}/{scheme_code}/latest", headers={"Accept": "application/json"})
    with urlopen(request, timeout=10) as response:
        payload = json.load(response, parse_float=Decimal)

    try:
        if payload["status"] != "SUCCESS" or str(payload["meta"]["scheme_code"]) != scheme_code:
            raise ValueError("MFAPI returned an unsuccessful or mismatched scheme")
        point = payload["data"][0]
        nav_date = datetime.strptime(point["date"], "%d-%m-%Y").replace(tzinfo=INDIA)
        nav = Decimal(point["nav"])
    except (KeyError, IndexError, TypeError, InvalidOperation) as exc:
        raise ValueError("Malformed latest NAV response") from exc

    if nav_date.date() > datetime.now(INDIA).date():
        raise ValueError("MFAPI returned a future NAV date")
    if not nav.is_finite() or not 0 < nav < Decimal("1e18"):
        raise ValueError("MFAPI returned an invalid NAV")

    try:
        nav = nav.quantize(Decimal("0.0000000001"), rounding=ROUND_HALF_UP)
    except InvalidOperation as exc:
        raise ValueError("NAV is outside the stored price range") from exc
    if not 0 < nav < Decimal("1e18"):
        raise ValueError("NAV is outside the stored price range")
    return nav_date, nav


def ingest_latest_navs() -> bool:
    mapping = AssetProviderSymbol
    is_mfapi_primary = and_(
        mapping.provider == "MFAPI", mapping.is_active.is_(True), mapping.is_primary.is_(True),
    )
    is_indian_fund = and_(Asset.category == "MUTUAL_FUND", Asset.market == "IN", Asset.currency == "INR")

    with SessionLocal() as db:
        funds = db.execute(
            select(Asset.id, Asset.public_id, mapping.id.label("mapping_id"), mapping.provider_symbol)
            .join(mapping, mapping.asset_id == Asset.id)
            .where(is_mfapi_primary, is_indian_fund)
            .order_by(Asset.id),
        ).all()

    if not funds:
        logger.warning("No active primary MFAPI mappings for Indian mutual funds")
        return False

    updated = skipped = failed = 0
    for index, fund in enumerate(funds):
        if index:
            sleep(REQUEST_SPACING_SECONDS)
        try:
            nav_date, nav = fetch_latest_nav(fund.provider_symbol)
        except HTTPError as exc:
            logger.warning("MFAPI returned HTTP %s for %s", exc.code, fund.public_id)
            failed += 1
            if exc.code in (403, 429):
                logger.warning("MFAPI stopped the batch. Retry-After: %s", exc.headers.get("Retry-After", "unspecified"))
                break
            continue
        except (URLError, TimeoutError, ValueError) as exc:
            logger.warning("NAV unavailable for %s: %s", fund.public_id, exc)
            failed += 1
            continue

        received_at = datetime.now(timezone.utc)
        mapping_is_current = (
            select(mapping.id)
            .where(
                mapping.id == fund.mapping_id,
                mapping.asset_id == Asset.id,
                mapping.provider_symbol == fund.provider_symbol,
                is_mfapi_primary,
            )
            .exists()
        )
        with SessionLocal.begin() as db:
            result = db.execute(
                update(Asset)
                .where(
                    Asset.id == fund.id,
                    is_indian_fund,
                    mapping_is_current,
                    or_(
                        Asset.quote_timestamp.is_(None),
                        Asset.quote_timestamp < nav_date,
                        and_(
                            Asset.quote_timestamp == nav_date,
                            Asset.current_price.is_distinct_from(nav),
                            or_(Asset.ingested_at.is_(None), Asset.ingested_at <= received_at),
                        ),
                    ),
                )
                .values(
                    current_price=nav,
                    quote_status="AVAILABLE",
                    quote_timestamp=nav_date,
                    ingested_at=received_at,
                ),
            )
            if result.rowcount or db.scalar(select(mapping.id).where(
                mapping.id == fund.mapping_id, mapping.asset_id == fund.id,
                mapping.provider_symbol == fund.provider_symbol, is_mfapi_primary,
            )):
                save_history(
                    db, fund.id, "MFAPI", "1d", [daily_point(nav_date.date(), nav, INDIA)], received_at,
                )
            updated += result.rowcount
            skipped += 1 - result.rowcount

    unattempted = len(funds) - updated - skipped - failed
    logger.info(
        "MFAPI NAV refresh: %s updated, %s skipped, %s failed, %s unattempted out of %s",
        updated, skipped, failed, unattempted, len(funds),
    )
    return failed == 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    raise SystemExit(0 if ingest_latest_navs() else 1)
