"""Upcoming feed match insights: today through seven days ahead (ET)."""

from __future__ import annotations

import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
for p in (ROOT, ROOT / "Website", ROOT / "shared"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from match_insights import (
    UPCOMING_INSIGHTS_WINDOW_DAYS,
    enrich_upcoming_insights_window,
    match_date_in_insights_window,
    row_eligible_for_upcoming_insights,
)
def _et_day(offset: int) -> str:
    d = datetime.now(ZoneInfo("America/New_York")).date() + timedelta(days=offset)
    return d.isoformat()


class UpcomingInsightsWindowTests(unittest.TestCase):
    def test_window_inclusive_today_and_seventh_day(self):
        row_today = {"match_date_iso": _et_day(0)}
        row_end = {"match_date_iso": _et_day(UPCOMING_INSIGHTS_WINDOW_DAYS)}
        row_out = {"match_date_iso": _et_day(UPCOMING_INSIGHTS_WINDOW_DAYS + 1)}
        self.assertTrue(match_date_in_insights_window(row_today))
        self.assertTrue(match_date_in_insights_window(row_end))
        self.assertFalse(match_date_in_insights_window(row_out))

    def test_schedule_only_and_friendlies_skipped(self):
        future = _et_day(3)
        base = {
            "match_date_iso": future,
            "competition": "England/Premier League",
            "has_prediction": True,
            "prediction_quality": "prediction",
            "predicted_result": "H",
        }
        self.assertTrue(row_eligible_for_upcoming_insights(base))
        sched = dict(base, schedule_only="1")
        self.assertFalse(row_eligible_for_upcoming_insights(sched))
        friend = dict(base, competition="Club Friendlies")
        with mock.patch("config.is_one_off_competition", return_value=True):
            self.assertFalse(row_eligible_for_upcoming_insights(friend))

    def test_enrich_called_only_inside_window(self):
        rows = [
            {
                "match_date_iso": _et_day(2),
                "competition": "England/Premier League",
                "home_team": "Arsenal",
                "away_team": "Chelsea",
                "has_prediction": True,
                "prediction_quality": "prediction",
                "predicted_result": "H",
            },
            {
                "match_date_iso": _et_day(20),
                "competition": "England/Premier League",
                "home_team": "Liverpool",
                "away_team": "Everton",
                "has_prediction": True,
                "prediction_quality": "prediction",
                "predicted_result": "H",
            },
        ]
        with mock.patch("match_analytics.enrich_match_analytics") as enrich:
            enrich_upcoming_insights_window(rows)
        self.assertEqual(enrich.call_count, 1)

    def test_copy_insight_fields_preserves_momentum(self):
        from match_insights import copy_insight_fields_to_list_row

        dest = {"home_team": "A", "away_team": "B"}
        src = {
            "last_5_home": [{"opponent": "Fulham", "result": "W"}],
            "home_momentum": {"win_streak": 2},
            "head_to_head": [],
        }
        copy_insight_fields_to_list_row(src, dest)
        self.assertIn("home_momentum", dest)
        self.assertIn("last_5_home", dest)


if __name__ == "__main__":
    unittest.main()