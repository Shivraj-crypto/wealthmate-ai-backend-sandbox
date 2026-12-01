from datetime import datetime, timezone

from app.services.asset_profiles import read_recent_firm_ratings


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
