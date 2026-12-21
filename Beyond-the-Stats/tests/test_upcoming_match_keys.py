"""ESPN match ids on upcoming rows for the seven-day insights window."""

from __future__ import annotations

import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
for p in (ROOT, ROOT / "Website", ROOT / "shared"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from upcoming_match_keys import (  # noqa: E402
    MATCH_KEY_WINDOW_DAYS,
    attach_upcoming_espn_match_keys,
    is_placeholder_kickoff,
)


def _et_day(offset: int) -> str:
    return (datetime.now(ZoneInfo("America/New_York")).date() + timedelta(days=offset)).isoformat()


def _espn_game(match_id, home, away, day, hour_utc=20, status="pre", home_score=0, away_score=0):
    kickoff = f"{day}T{hour_utc:02d}:00:00Z"
    # hour_utc 20:00 is the same ET calendar date in December (EST).
    return {
        "match_id": match_id,
        "home_team": home,
        "away_team": away,
        "match_date": day,
        "kickoff_utc": kickoff,
        "match_datetime_et": f"{day}T15:00:00-0500",
        "status": status,
        "home_score": home_score,
        "away_score": away_score,
    }


class UpcomingMatchKeyTests(unittest.TestCase):
    def test_future_fixture_gets_espn_match_id(self):
        day = _et_day(3)
        rows = [{
            "competition": "England/Premier League",
            "match_date": day,
            "match_date_iso": day,
            "match_datetime_utc": f"{day}T20:00:00Z",
            "match_datetime_et": f"{day}T15:00:00-0500",
            "home_team": "Chelsea",
            "away_team": "Aston Villa",
            "sync_key": f"{day}|chelsea|astonvilla",
            "has_prediction": True,
        }]
        attach_upcoming_espn_match_keys(
            rows,
            events_by_espn_id={"eng.1": [_espn_game("401879202", "Chelsea", "Aston Villa", day)]},
        )
        self.assertEqual(rows[0]["match_id"], "401879202")
        self.assertEqual(rows[0]["match_date_iso"], day)

    def test_placeholder_midnight_row_moves_to_espn_date(self):
        wrong = _et_day(0)
        real = _et_day(1)
        rows = [{
            "competition": "Portugal/Liga Portugal",
            "match_date": wrong,
            "match_date_iso": wrong,
            "match_datetime_utc": f"{wrong}T00:00:00+00:00",
            "match_datetime_et": f"{_et_day(-1)}T19:00:00-0500",
            "home_team": "Famalicao",
            "away_team": "Porto",
            "canonical_home_team": "Famalicao",
            "canonical_away_team": "Porto",
            "sync_key": f"{_et_day(-1)}|famalicao|porto",
            "has_prediction": True,
            "prob_home": 11.0,
        }]
        self.assertTrue(is_placeholder_kickoff(rows[0]))
        attach_upcoming_espn_match_keys(
            rows,
            events_by_espn_id={
                "por.1": [_espn_game("401885362", "FC Famalicao", "FC Porto", real, hour_utc=20)],
            },
        )
        row = rows[0]
        self.assertEqual(row["match_id"], "401885362")
        self.assertEqual(row["match_date_iso"], real)
        self.assertEqual(row["match_datetime_utc"], f"{real}T20:00:00Z")
        self.assertTrue(str(row["sync_key"]).startswith(real))

    def test_finished_cup_gets_score_and_match_id(self):
        day = _et_day(0)
        rows = [{
            "competition": "France/Coupe de France",
            "match_date": day,
            "match_date_iso": day,
            "match_datetime_utc": f"{day}T13:45:00Z",
            "home_team": "Castanet",
            "away_team": "Marseille",
            "has_prediction": True,
        }]
        attach_upcoming_espn_match_keys(
            rows,
            events_by_espn_id={
                "fra.coupe_de_france": [
                    _espn_game("401937566", "Castanet", "Marseille", day, hour_utc=13, status="post", home_score=0, away_score=2),
                ],
            },
        )
        self.assertEqual(rows[0]["match_id"], "401937566")
        self.assertEqual(rows[0]["live_status"], "final")
        self.assertEqual(rows[0]["actual_home_goals"], 0)
        self.assertEqual(rows[0]["actual_away_goals"], 2)
        from predictions import _annotate_upcoming_rows_with_live
        _annotate_upcoming_rows_with_live(rows)
        self.assertEqual(rows[0]["live_status"], "final")
        self.assertEqual(rows[0]["actual_away_goals"], 2)

    def test_outside_window_is_left_alone(self):
        day = _et_day(MATCH_KEY_WINDOW_DAYS + 2)
        rows = [{
            "competition": "England/Premier League",
            "match_date_iso": day,
            "match_datetime_utc": f"{day}T20:00:00Z",
            "home_team": "Chelsea",
            "away_team": "Aston Villa",
        }]
        attach_upcoming_espn_match_keys(
            rows,
            events_by_espn_id={"eng.1": [_espn_game("401879202", "Chelsea", "Aston Villa", day)]},
        )
        self.assertFalse(rows[0].get("match_id"))

    def test_existing_match_id_is_kept(self):
        day = _et_day(2)
        rows = [{
            "competition": "England/Premier League",
            "match_date_iso": day,
            "match_datetime_utc": f"{day}T20:00:00Z",
            "home_team": "Chelsea",
            "away_team": "Aston Villa",
            "match_id": "already-set",
        }]
        attach_upcoming_espn_match_keys(
            rows,
            events_by_espn_id={"eng.1": [_espn_game("401879202", "Chelsea", "Aston Villa", day)]},
        )
        self.assertEqual(rows[0]["match_id"], "already-set")


class PollerSqliteDiscoveryTests(unittest.TestCase):
    def test_sqlite_upcoming_cup_is_discovered(self):
        from shared import sqlite_store
        from live_poller import _get_todays_competitions

        day = datetime.now(ZoneInfo("America/New_York")).date()
        sqlite_store.upsert_upcoming_games([{
            "competition": "France/Coupe de France",
            "match_date": day.isoformat(),
            "match_date_iso": day.isoformat(),
            "match_datetime_utc": f"{day.isoformat()}T18:00:00Z",
            "home_team": "Poller Cup Home",
            "away_team": "Poller Cup Away",
            "status": "upcoming",
            "sync_key": f"{day.isoformat()}|pollercuphome|pollercupaway",
        }])
        found = _get_todays_competitions(today_date=day)
        self.assertIn("France/Coupe de France", found)
        # Do not leave this fixture as the soonest upcoming row for later tests.
        key = sqlite_store.past_game_storage_key({
            "match_date_iso": day.isoformat(),
            "competition": "France/Coupe de France",
            "home_team": "Poller Cup Home",
            "away_team": "Poller Cup Away",
        })
        sqlite_store.delete_upcoming_rows([key])


if __name__ == "__main__":
    unittest.main()
