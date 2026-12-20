#!/usr/bin/env python3
"""Real-table dedupe: match_id collapse, ET dates, alias row merge."""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for p in (ROOT, ROOT / "Website"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from competition_rules import (  # noqa: E402
    _append_game,
    _collapse_games_by_match_id,
    _game_match_key,
    canonical_standings_competition,
    filter_games_for_standings_competition,
)
from standings import _merge_standings_rows  # noqa: E402


class GameDedupTests(unittest.TestCase):
    def test_same_match_id_different_utc_calendar_dates_collapses(self):
        comp = "Germany/Bundesliga"
        games = [
            {
                "competition": comp,
                "home_team": "Dortmund",
                "away_team": "Bayern Munich",
                "home_score": 1,
                "away_score": 2,
                "match_date": "2026-12-03",
                "match_datetime_utc": "2026-12-03T00:30:00Z",
                "match_id": "espn-900",
                "source": "csv",
            },
            {
                "competition": comp,
                "home_team": "Dortmund",
                "away_team": "Bayern Munich",
                "home_score": 1,
                "away_score": 2,
                "match_date": "2026-12-02",
                "match_datetime_utc": "2026-12-03T00:30:00Z",
                "match_id": "espn-900",
                "source": "past_games",
            },
        ]
        collapsed = _collapse_games_by_match_id(games)
        self.assertEqual(len(collapsed), 1)
        self.assertEqual(collapsed[0]["match_date"], "2026-12-02")

    def test_et_date_unifies_utc_midnight_with_et_previous_day(self):
        g1 = {
            "competition": "Spain/La Liga",
            "home_team": "Barcelona",
            "away_team": "Real Madrid",
            "match_date": "2026-12-02",
            "match_datetime_utc": "2026-12-03T01:00:00Z",
        }
        g2 = {
            "competition": "Spain/La Liga",
            "home_team": "Barcelona",
            "away_team": "Real Madrid",
            "match_date": "2026-12-03",
            "match_datetime_utc": "2026-12-03T01:00:00Z",
        }
        self.assertEqual(_game_match_key(g1), _game_match_key(g2))


class CompetitionScopeTests(unittest.TestCase):
    def test_wsl_alias_buckets_to_womens_super_league(self):
        self.assertEqual(
            canonical_standings_competition("England/WSL"),
            "England/Women's Super League",
        )

    def test_filter_drops_other_competition_rows(self):
        pl = "England/Premier League"
        games = [
            {
                "competition": pl,
                "home_team": "Arsenal",
                "away_team": "Chelsea",
                "home_score": 2,
                "away_score": 1,
                "status": "post",
                "match_date": "2026-12-01",
            },
            {
                "competition": "Europe/Champions League",
                "home_team": "Arsenal",
                "away_team": "Bayern Munich",
                "home_score": 1,
                "away_score": 3,
                "status": "post",
                "match_date": "2026-12-02",
            },
        ]
        kept = filter_games_for_standings_competition(games, pl)
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0]["away_team"], "Chelsea")


class AliasMergeTests(unittest.TestCase):
    def test_split_alias_rows_sum_matches_played(self):
        row_a = {"team": "Man City", "P": 8, "W": 5, "D": 2, "L": 1, "GF": 14, "GA": 7, "GD": 7, "Pts": 17}
        row_b = {"team": "Manchester City", "P": 7, "W": 4, "D": 2, "L": 1, "GF": 12, "GA": 6, "GD": 6, "Pts": 14}
        merged = _merge_standings_rows(row_a, row_b, "Man City")
        self.assertEqual(merged["P"], 15)
        self.assertEqual(merged["Pts"], 31)
        self.assertEqual(merged["GF"], 26)
        self.assertEqual(merged["GA"], 13)

    def test_identical_duplicate_row_not_doubled(self):
        row = {"team": "Arsenal", "P": 10, "W": 7, "D": 2, "L": 1, "GF": 20, "GA": 8, "GD": 12, "Pts": 23}
        merged = _merge_standings_rows(row, dict(row), "Arsenal")
        self.assertEqual(merged["P"], 10)
        self.assertEqual(merged["Pts"], 23)


if __name__ == "__main__":
    unittest.main()