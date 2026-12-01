from datetime import datetime, timezone

from app.services.asset_profiles import parse_profile, read_rating_breakdown, read_recent_firm_ratings


def test_recent_firms_keep_each_firms_latest_rating():
    now = datetime(2026, 12, 2, tzinfo=timezone.utc)
    epoch = datetime(2026, 11, 10, tzinfo=timezone.utc).timestamp()
    payload = {"upgradeDowngradeHistory": {"history": [
        {"firm": "Wedbush", "epochGradeDate": "2026-11-09 18:32:36", "toGrade": "Hold"},
        {"firm": "Wedbush", "epochGradeDate": "2026-11-11 18:32:36", "toGrade": "Outperform"},
        {"firm": " Morgan   Stanley ", "epochGradeDate": epoch, "toGrade": "Overweight"},
        {"firm": "morgan stanley", "epochGradeDate": "2026-11-09 00:00:00", "toGrade": "Sell"},
        {"firm": "Barclays", "epochGradeDate": epoch},
        {"firm": "Older Firm", "epochGradeDate": "2026-07-01 00:00:00"},
        {"firm": "Future Firm", "epochGradeDate": "2026-12-03 00:00:00"},
        {"firm": "Undated Firm", "epochGradeDate": "unavailable"},
        None,
    ]}}

    ratings = read_recent_firm_ratings(payload, now)
    assert list(ratings) == ["Barclays", "Morgan Stanley", "Wedbush"]
    assert ratings == {"Barclays": None, "Morgan Stanley": "Overweight", "Wedbush": "Outperform"}
    assert read_recent_firm_ratings({}, now) == {}
    assert read_recent_firm_ratings({"upgradeDowngradeHistory": "unavailable"}, now) == {}


def test_stock_profile_keeps_current_yahoo_breakdown_when_firms_are_missing():
    raw = {
        "financialData": {"recommendationKey": "hold", "numberOfAnalystOpinions": 27},
        "recommendationTrend": {"trend": [
            {"period": "-1m", "strongBuy": 0, "buy": 0, "hold": 0, "sell": 0, "strongSell": 2},
            {"period": "0m", "strongBuy": 4, "buy": 5, "hold": 8, "sell": 5, "strongSell": 5},
        ]},
    }
    parsed = parse_profile(raw, "STOCK")
    assert parsed["analyst_firms"] == []
    assert parsed["analyst_count"] == 27
    assert parsed["analyst_rating_breakdown"] == {"strong_buy": 4, "buy": 5, "hold": 8, "sell": 5, "strong_sell": 5}


def test_rating_breakdown_ignores_incomplete_or_older_buckets():
    old = {"period": "-1m", "strongBuy": 1, "buy": 0, "hold": 0, "sell": 0, "strongSell": 0}
    assert read_rating_breakdown({"recommendationTrend": {"trend": [old]}}) == {}
    assert read_rating_breakdown({"recommendationTrend": {"trend": [{"period": "0m", "hold": 3}]}}) == {}
