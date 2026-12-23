#!/usr/bin/env python3
"""Playoff-odds simulation settings and the season backtest."""
from __future__ import annotations

import os
import random
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from nfl import model, season, season_backtest, store  # noqa: E402
from nfl.teams import TEAMS  # noqa: E402
from nfl.tiebreak import Standings  # noqa: E402


def _random_results(seed=5, games=272):
    rng = random.Random(seed)
    teams = list(TEAMS)
    return [(h, a, rng.choice([-10, -3, 3, 7, 14])) for h, a in (rng.sample(teams, 2) for _ in range(games))]


class SimulationSettingTests(unittest.TestCase):
    def test_six_team_format_before_2020(self):
        s = Standings(_random_results())
        self.assertEqual(len(s.seeds("AFC", wild_cards=2)), 6)
        self.assertEqual(len(s.seeds("AFC")), 7)
        self.assertEqual(season_backtest.wild_cards_for(2019), 2)
        self.assertEqual(season_backtest.wild_cards_for(2020), 3)

    def test_team_uncertainty_shrinks_with_games_played(self):
        self.assertAlmostEqual(season.team_sd_for(0), season.TEAM_SD_PRESEASON)
        self.assertLess(season.team_sd_for(8), season.team_sd_for(2))
        self.assertGreater(season.team_sd_for(17), 0.0)

    def test_uncertainty_pulls_a_dominant_team_toward_the_middle(self):
        teams = list(TEAMS)
        remaining = []
        for week in range(1, 18):
            for index in range(0, 32, 2):
                home, away = teams[(index + week) % 32], teams[(index + 1 + 3 * week) % 32]
                if home == away:
                    continue
                prob = 0.9 if home == "BUF" else 0.1 if away == "BUF" else 0.5
                remaining.append(({"home_team": home, "away_team": away, "week": week}, prob))
        sure = season._simulate([], remaining, None, runs=300, seed=1, hot_k=0.0, team_sd=0.0)
        unsure = season._simulate([], remaining, None, runs=300, seed=1, hot_k=0.0, team_sd=1.0)
        self.assertLess(unsure["BUF"]["playoff_pct"], sure["BUF"]["playoff_pct"])
        self.assertAlmostEqual(sum(v["playoff_pct"] for v in unsure.values()), 14.0, places=2)
        two_wild = season._simulate([], remaining, None, runs=50, seed=1, wild_cards=2)
        self.assertAlmostEqual(sum(v["playoff_pct"] for v in two_wild.values()), 12.0, places=2)


class SeasonBacktestTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.db = root / "nfl.db"
        self._old = {key: os.environ.get(key) for key in ("BTS_NFL_OUTPUT_DIR", "BTS_NFL_STORE_PATH")}
        os.environ["BTS_NFL_OUTPUT_DIR"] = str(root)
        os.environ["BTS_NFL_STORE_PATH"] = str(self.db)
        self.addCleanup(self._restore)
        rng = random.Random(3)
        teams = list(TEAMS)
        strength = {team: rng.gauss(0, 4) for team in teams}
        games = []
        for season_year in range(2004, 2009):
            for week in range(1, 9):
                order = teams[:]
                rng.shuffle(order)
                for index in range(0, 32, 2):
                    home, away = order[index], order[index + 1]
                    margin = int(round(rng.gauss(strength[home] - strength[away] + 2, 10))) or 1
                    games.append(self._game(f"{season_year}_{week:02d}_{away}_{home}", season_year, week, "REG", home, away, margin))
            games.append(self._game(f"{season_year}_19_MIA_BUF", season_year, 19, "WC", "BUF", "MIA", 3))
        conn = store.connect(self.db)
        store.upsert_games(conn, games)
        conn.commit()
        conn.close()

    @staticmethod
    def _game(game_id, season_year, week, game_type, home, away, margin):
        return {
            "game_id": game_id, "season": season_year, "week": week, "game_type": game_type,
            "gameday": f"{season_year}-{9 + week // 5:02d}-{1 + (week * 6) % 27:02d}",
            "home_team": home, "away_team": away,
            "home_score": 20 + max(0, margin), "away_score": 20 + max(0, -margin), "home_rest": 7, "away_rest": 7,
        }

    def _restore(self):
        for key, value in self._old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def test_truth_reads_postseason_teams(self):
        games = model.load_context(self.db)["games"]
        truth = season_backtest.season_truth(games, 2007)
        self.assertEqual(truth["playoffs"], {"BUF", "MIA"})
        self.assertEqual(len(truth["division"]), 8)

    def test_backtest_scores_each_checkpoint_against_baselines(self):
        context = model.load_context(self.db)
        prepared = season_backtest.prepare([2007, 2008], checkpoints=(0, 4), context=context)
        self.assertEqual({(p["season"], p["week"]) for p in prepared}, {(2007, 0), (2007, 4), (2008, 0), (2008, 4)})
        week4 = next(p for p in prepared if p["season"] == 2008 and p["week"] == 4)
        self.assertEqual(len(week4["completed"]), 64)
        self.assertEqual(len(week4["remaining"]), 64)
        for game, prob in week4["remaining"]:
            self.assertTrue(0.0 < prob < 1.0)
        report = season_backtest.score(prepared, runs=40)
        for week in (0, 4):
            block = report["weeks"][week]
            self.assertIn("brier", block["playoff"])
            self.assertIn("brier", block["baseline_flat_rate"])
            self.assertIn("brier", block["baseline_last_season_playoffs"])


if __name__ == "__main__":
    unittest.main()
