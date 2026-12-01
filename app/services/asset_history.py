"""Storage and chart queries shared by the asset history feeds."""

from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from dateutil.relativedelta import relativedelta
from sqlalchemy import DateTime, Integer, String, and_, column, func, or_, select, true, values
from sqlalchemy.dialects.postgresql import insert

from ..fixed_income import TREASURY_YIELDS
from ..models import AssetHistory, AssetProviderSymbol, FnoFamily, HistorySync


CHART_RANGES = {"1D": 0, "1M": 1, "3M": 3, "1Y": 12, "5Y": 60}
INTRADAY_INTERVAL_MINUTES = 5
BAR_FIELDS = ("recorded_at", "session_date", "open", "high", "low", "close", "adjusted_close", "volume")


def quote_baselines(db, assets):
    """Find the prior daily NAV or the close one calendar month before a crypto quote."""
    cutoffs = []
    for asset in assets:
        if asset.quote_timestamp is None or asset.current_price is None or asset.current_price <= 0:
            continue
        if asset.category == "CRYPTO":
            day = asset.quote_timestamp.astimezone(timezone.utc).date()
            target = datetime.combine(day - relativedelta(months=1), time.min, timezone.utc)
            cutoffs.append((asset.id, "YAHOO", target + timedelta(days=1), target - timedelta(days=7)))
        elif asset.category == "MUTUAL_FUND" and asset.change_percent is None and asset.previous_close is None:
            indian = asset.market == "IN"
            zone = ZoneInfo("Asia/Kolkata" if indian else "America/New_York")
            nav_date = asset.quote_timestamp.astimezone(zone).date()
            before = datetime.combine(nav_date, time.min, zone)
            cutoffs.append((asset.id, "MFAPI" if indian else "YAHOO", before, datetime.min.replace(tzinfo=timezone.utc)))
    if not cutoffs:
        return {}

    targets = values(
        column("asset_id", Integer), column("provider", String),
        column("before", DateTime(timezone=True)), column("earliest", DateTime(timezone=True)),
        name="quote_history_targets",
    ).data(cutoffs)
    history = AssetHistory
    baseline = (
        select(history.close)
        .where(
            history.asset_id == targets.c.asset_id,
            history.provider == targets.c.provider,
            history.interval == "1d",
            history.recorded_at < targets.c.before,
            history.recorded_at >= targets.c.earliest,
            history.close > 0,
        )
        .order_by(history.recorded_at.desc())
        .limit(1)
        .lateral()
    )
    return dict(db.execute(
        select(targets.c.asset_id, baseline.c.close).select_from(targets.join(baseline, true()))
    ).all())


def daily_point(session_date, close, zone):
    return {
        "session_date": session_date,
        "recorded_at": datetime.combine(session_date, time.min, zone),
        "close": close,
    }


def quote_point(asset_id, price, timestamp, zone):
    bucket = timestamp.replace(
        minute=timestamp.minute - timestamp.minute % INTRADAY_INTERVAL_MINUTES, second=0, microsecond=0,
    )
    return {
        "asset_id": asset_id, "provider": "YAHOO", "interval": "5m",
        "recorded_at": bucket, "session_date": timestamp.astimezone(zone).date(),
        "close": price, "observed_at": timestamp, "provisional": True,
    }


def save_history(db, asset_id, provider, interval, points, observed_at):
    if not points:
        return 0
    distinct = {point["recorded_at"]: point for point in points}
    rows = [
        {
            "asset_id": asset_id, "provider": provider, "interval": interval, "observed_at": observed_at,
            "provisional": point.get("provisional", False),
            **{field: point.get(field) for field in BAR_FIELDS},
        }
        for _, point in sorted(distinct.items())
    ]
    return save_history_rows(db, rows)


def save_history_rows(db, rows):
    written = 0
    for start in range(0, len(rows), 500):
        statement = insert(AssetHistory).values([
            {"provisional": False, **row} for row in rows[start:start + 500]
        ])
        latest = statement.excluded
        updates = {
            "session_date": latest.session_date,
            "close": latest.close,
            "observed_at": latest.observed_at,
            "provisional": latest.provisional,
            **{
                field: func.coalesce(latest[field], AssetHistory.__table__.c[field])
                for field in ("open", "high", "low", "adjusted_close", "volume")
            },
        }
        written += db.execute(statement.on_conflict_do_update(
            constraint="uq_history_series_timestamp",
            set_=updates,
            where=or_(
                and_(AssetHistory.provisional.is_(True), latest.provisional.is_(False)),
                and_(AssetHistory.provisional == latest.provisional, AssetHistory.observed_at <= latest.observed_at),
            ),
        )).rowcount
    return written


def chart_history(db, asset, chart_range):
    interval = "5m" if chart_range == "1D" else "1d"
    is_reference = bool(
        asset.category == "FNO_FAMILY"
        and db.scalar(select(FnoFamily.reference_symbol).where(FnoFamily.family_asset_id == asset.id))
    )
    is_yield = asset.public_id in TREASURY_YIELDS
    result = {
        "asset_id": asset.public_id,
        "currency": asset.currency,
        "price_unit": "percent" if is_yield else "currency",
        "range": chart_range,
        "interval": "1wk" if chart_range == "5Y" else interval,
        "series_type": (
            "continuous_reference" if is_reference
            else "yield" if is_yield
            else "nav" if asset.category == "MUTUAL_FUND"
            else "clean_price" if asset.category == "BOND"
            else "price"
        ),
        "status": "pending",
        "provider": None,
        "as_of": None,
        "points": [],
    }
    daily_only = asset.category in ("BOND", "MUTUAL_FUND") or (
        asset.market == "IN" and asset.category in ("FUTURE", "OPTION")
    )
    if (interval == "5m" and daily_only) or (asset.category == "FNO_FAMILY" and not is_reference):
        result["status"] = "unsupported"
        return result

    history = AssetHistory
    criteria = (history.asset_id == asset.id, history.interval == interval)
    # Keep a chart on one source so a new valuation provider cannot mix with older prices.
    primary = select(AssetProviderSymbol.id).where(
        AssetProviderSymbol.asset_id == asset.id,
        AssetProviderSymbol.provider == history.provider,
        AssetProviderSymbol.is_primary.is_(True),
        AssetProviderSymbol.is_active.is_(True),
    ).exists()
    latest = db.execute(
        select(history.provider, history.recorded_at, history.session_date, history.observed_at, history.provisional)
        .where(*criteria)
        .order_by(history.recorded_at.desc(), primary.desc(), history.provider)
        .limit(1)
    ).one_or_none()
    if latest is None:
        checked = db.scalar(select(HistorySync.asset_id).where(
            HistorySync.asset_id == asset.id, HistorySync.interval == interval,
        ).limit(1))
        if checked is not None:
            result["status"] = "unavailable"
        return result

    provider, timestamp, session_date, observed_at, provisional = latest
    series = (*criteria, history.provider == provider, history.recorded_at <= timestamp)
    query = select(
        history.recorded_at, history.session_date, history.close, history.provisional, history.observed_at,
    ).where(*series).order_by(history.recorded_at)
    if interval == "5m":
        if asset.category in ("CRYPTO", "COMMODITY", "FUTURE") or is_reference:
            query = query.where(history.recorded_at > timestamp - timedelta(days=1))
        else:
            # A single snapshot from a newer session cannot draw a chart. Keep
            # the candles on the same provider and trading date.
            usable_session = db.scalar(
                select(history.session_date).where(*series)
                .group_by(history.session_date).having(func.count() >= 2)
                .order_by(history.session_date.desc()).limit(1)
            )
            if usable_session is None:
                return result
            query = query.where(history.session_date == usable_session)
            result.update(session_date=usable_session, is_previous_session=usable_session < session_date)
            result["baseline_price"] = db.scalar(
                select(history.close).where(
                    history.asset_id == asset.id, history.interval == "1d",
                    history.provider == provider, history.session_date < usable_session,
                ).order_by(history.session_date.desc(), history.recorded_at.desc()).limit(1)
            )
    else:
        first_session = session_date - relativedelta(months=CHART_RANGES[chart_range])
        query = query.where(history.session_date >= first_session)

    points = db.execute(query).all()
    if interval == "5m" and len(points) < 2:
        return result
    if interval == "5m":
        end = points[-1]
        timestamp, observed_at, provisional = end.recorded_at, end.observed_at, end.provisional
    if chart_range == "5Y":
        weekly = {}
        for point in points:
            weekly[point.session_date.isocalendar()[:2]] = point
        points = weekly.values()
    result.update(
        status="available", provider=provider, as_of=observed_at if provisional else timestamp,
        points=[
            {
                "recorded_at": p.recorded_at, "session_date": p.session_date,
                "price": p.close, "provisional": p.provisional,
            }
            for p in points
        ],
    )
    return result
