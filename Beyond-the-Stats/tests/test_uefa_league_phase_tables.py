"""UEFA CL/EL/ECL league-phase tables, rosters, and simulation realism."""
from __future__ import annotations

import importlib
import sys
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
WEBSITE = ROOT / "Website"
FILES = ROOT / "pipelines" / "europe" / "files"
for path in (ROOT, WEBSITE, FILES):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))


def _season_date(days_after_start: int = 20) -> str:
    from shared.season_calendar import european_cup_table_season_bounds

    start, _end = european_cup_table_season_bounds()
    return (start + pd.Timedelta(days=days_after_start)).strftime("%Y-%m-%d")


class UefaRoundAndSeasonTests(unittest.TestCase):
    def test_parser_reads_league_phase_from_alt_note(self):
        from espn_parser import _parse_espn_live_event

        event = {
            "id": "401900001",
            "date": "2026-12-08T17:45Z",
            "season": {"slug": "league-phase"},
            "competitions": [{
                "altGameNote": "UEFA Champions League, League Phase",
                "status": {
                    "clock": 5400,
                    "displayClock": "90'",
                    "period": 2,
                    "type": {"state": "post", "name": "STATUS_FULL_TIME", "detail": "FT", "completed": True},
                },
                "competitors": [
                    {"homeAway": "home", "id": "1", "team": {"displayName": "Viking FK"}, "score": "3"},
                    {"homeAway": "away", "id": "2", "team": {"displayName": "Feyenoord Rotterdam"}, "score": "2"},
                ],
            }],
        }
        parsed = _parse_espn_live_event(event)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.get("round"), "League Phase")
        self.assertEqual(parsed.get("season_slug"), "league-phase")

    def test_blank_round_league_phase_is_not_knockout(self):
        import competition_rules as cr

        game = {
            "home_team": "Real Madrid",
            "away_team": "Barcelona",
            "round": "",
            "stage": "",
            "season_slug": "league-phase",
        }
        self.assertEqual(cr.classify_match_stage(game, "Europe/Champions League"), "group")
        knockout = dict(game, round="", season_slug="knockout-round-playoffs")
        self.assertEqual(cr.classify_match_stage(knockout, "Europe/Champions League"), "knockout")

    def test_season_filter_drops_qualifying_dates(self):
        import competition_rules as cr
        from shared.season_calendar import european_cup_table_season_bounds

        start, _end = european_cup_table_season_bounds()
        before = (start - pd.Timedelta(days=10)).strftime("%Y-%m-%d")
        inside = _season_date()
        games = [
            {"match_date": before, "home_team": "A", "away_team": "B"},
            {"match_date": inside, "home_team": "C", "away_team": "D"},
        ]
        kept = cr.filter_games_to_active_season(games, "Europe/Champions League")
        self.assertEqual([g["home_team"] for g in kept], ["C"])


class UefaStandingsTests(unittest.TestCase):
    def test_blank_round_games_build_the_current_table(self):
        import standings

        match_date = _season_date()
        games = [
            {
                "competition": "Europe/Champions League",
                "home_team": "Real Madrid",
                "away_team": "Como",
                "home_score": 2,
                "away_score": 0,
                "status": "post",
                "round": "",
                "stage": "",
                "season_slug": "league-phase",
                "match_date": match_date,
                "match_id": "ucl-blank-1",
            },
            {
                "competition": "Europe/Champions League",
                "home_team": "Aston Villa",
                "away_team": "Viking",
                "home_score": 1,
                "away_score": 1,
                "status": "post",
                "round": "",
                "season_slug": "league-phase",
                "match_date": match_date,
                "match_id": "ucl-blank-2",
            },
        ]
        standings._real_tables.clear()
        with mock.patch.object(standings, "collect_competition_games", return_value=games):
            table = standings._compute_standings_from_history(
                "Europe/Champions League", force_recompute=True
            )
        self.assertIsNotNone(table)
        self.assertEqual(table.get("source"), "computed")
        entries = (table.get("groups") or [{}])[0].get("entries") or []
        by_team = {row["team"]: row for row in entries}
        self.assertIn("Real Madrid", by_team)
        self.assertIn("Como", by_team)
        self.assertIn("Aston Villa", by_team)
        self.assertEqual(int(by_team["Real Madrid"]["Pts"]), 3)
        self.assertEqual(int(by_team["Como"]["P"]), 1)
        self.assertEqual(sum(int(row.get("P") or 0) for row in entries), 4)
        # Last season's clubs must not be injected at zero games.
        self.assertNotIn("Ajax", by_team)
        self.assertNotIn("Chelsea", by_team)

    def test_knockout_result_does_not_change_league_phase_points(self):
        import standings

        match_date = _season_date(30)
        games = [
            {
                "competition": "Europe/Europa League",
                "home_team": "Lyon",
                "away_team": "Benfica",
                "home_score": 1,
                "away_score": 0,
                "round": "League Phase",
                "season_slug": "league-phase",
                "match_date": match_date,
                "match_id": "uel-phase",
            },
            {
                "competition": "Europe/Europa League",
                "home_team": "Lyon",
                "away_team": "Benfica",
                "home_score": 4,
                "away_score": 0,
                "round": "Knockout Round Playoffs",
                "season_slug": "knockout-round-playoffs",
                "match_date": match_date,
                "match_id": "uel-ko",
            },
        ]
        standings._real_tables.clear()
        with mock.patch.object(standings, "collect_competition_games", return_value=games):
            table = standings._compute_standings_from_history(
                "Europe/Europa League", force_recompute=True
            )
        entries = (table.get("groups") or [{}])[0].get("entries") or []
        lyon = next(row for row in entries if row["team"] == "Lyon")
        self.assertEqual(int(lyon["P"]), 1)
        self.assertEqual(int(lyon["GF"]), 1)


class UefaProjectionTests(unittest.TestCase):
    def test_completed_only_table_is_kept_when_phase_has_results(self):
        import league_data

        rows = [
            {"team": "Real Madrid", "sim_runs": 0, "PlayedReal": 6, "P": 6},
            {"team": "Barcelona", "sim_runs": 0, "PlayedReal": 6, "P": 6},
        ]
        with mock.patch.object(league_data, "_load_projected_competition_table", return_value=rows):
            kept = league_data._load_usable_projected_table("Europe/Champions League")
        self.assertEqual(len(kept), 2)

    def test_finished_phase_publishes_a_predicted_table(self):
        proj = importlib.import_module("Project_UEFA_Cups")
        match_date = _season_date(40)
        completed = pd.DataFrame([
            {
                "competition": "Europe/Conference League",
                "home_team": "Ajax",
                "away_team": "Atalanta",
                "actual_home_goals": 2,
                "actual_away_goals": 1,
                "match_date": match_date,
                "round": "League Phase",
            },
            {
                "competition": "Europe/Conference League",
                "home_team": "Atalanta",
                "away_team": "Ajax",
                "actual_home_goals": 0,
                "actual_away_goals": 0,
                "match_date": match_date,
                "round": "league-phase",
            },
        ])
        # Cap is 6; two games is not a finished phase, but the table must
        # still be published with sim_runs high enough for the API loader.
        with mock.patch.object(proj, "TABLE_SIMS", 10):
            projected, real, _finish, _ill, sims = proj.project_competition(
                "Europe/Conference League",
                completed,
                pd.DataFrame(),
                np.random.default_rng(7),
                mapping={},
            )
        self.assertGreaterEqual(sims, 2)
        self.assertTrue(projected)
        teams = {row["team"] for row in projected}
        self.assertIn("Ajax", teams)
        self.assertIn("Atalanta", teams)
        ajax = next(row for row in real if row["team"] == "Ajax")
        self.assertEqual(int(ajax["P"]), 2)
        self.assertGreaterEqual(int(ajax["sim_runs"]), 2)

    def test_score_sampler_is_not_locked_to_one_scoreline(self):
        track = importlib.import_module("Track_Cup_Results")
        rng = np.random.default_rng(11)
        row = {
            "home_team": "Home",
            "away_team": "Away",
            "prob_home": 0.55,
            "prob_draw": 0.25,
            "prob_away": 0.20,
            "pred_home_goals": 1.8,
            "pred_away_goals": 1.1,
        }
        scores = {track._sample_fixture_outcome(row, rng, None) for _ in range(80)}
        self.assertGreater(len(scores), 3)
        self.assertTrue(any(hg + ag >= 4 for hg, ag in scores))

    def test_current_season_seed_lists_this_years_clubs(self):
        import json

        payload = json.loads((ROOT / "Data" / "Seeds" / "current_season_teams.json").read_text())
        for comp in (
            "Europe/Champions League",
            "Europe/Europa League",
            "Europe/Conference League",
        ):
            teams = payload.get(comp) or []
            self.assertEqual(len(teams), 36, comp)
        self.assertIn("Como", payload["Europe/Champions League"])
        self.assertNotIn("Ajax", payload["Europe/Champions League"])
        self.assertIn("Ajax", payload["Europe/Conference League"])


if __name__ == "__main__":
    unittest.main()
