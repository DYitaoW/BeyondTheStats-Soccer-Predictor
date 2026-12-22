#!/usr/bin/env python3
"""NFL matchup odds, season tables, and on-demand training routes."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT, ROOT / "Website"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from starlette.testclient import TestClient  # noqa: E402

import config  # noqa: E402
from app import app  # noqa: E402
from nfl import model, store  # noqa: E402
from nfl.odds import odds_from_probability  # noqa: E402
from nfl.teams import TEAMS, resolve_team  # noqa: E402

TOKEN = "nfl-test-admin-token"


class NflApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        cls.db = cls.root / "nfl_store.db"
        cls._env = {
            "BTS_NFL_OUTPUT_DIR": str(cls.root),
            "BTS_NFL_STORE_PATH": str(cls.db),
        }
        cls._old = {key: os.environ.get(key) for key in cls._env}
        os.environ.update(cls._env)
        cls._seed_store()
        model.train_model(db_path=cls.db, model_path=cls.root / "nfl_model.joblib", holdout_season=2025, force=True)
        cls.client = TestClient(app)
        cls.token_patch = mock.patch.object(config, "MUTATION_API_TOKEN", TOKEN)
        cls.token_patch.start()

    @classmethod
    def tearDownClass(cls):
        cls.token_patch.stop()
        for key, value in cls._old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        cls.tmp.cleanup()

    @classmethod
    def _seed_store(cls):
        conn = store.connect(cls.db)
        teams = list(TEAMS)
        games = []
        team_rows = []
        for index in range(80):
            home = teams[index % len(teams)]
            away = teams[(index + 3) % len(teams)]
            season = 2024 if index < 50 else 2025
            home_score = 27 if index % 2 == 0 else 17
            away_score = 17 if index % 2 == 0 else 24
            game_id = f"{season}_{index:02d}_{away}_{home}"
            games.append(
                {
                    "game_id": game_id,
                    "season": season,
                    "week": index + 1,
                    "game_type": "REG",
                    "gameday": f"{season}-10-01",
                    "home_team": home,
                    "away_team": away,
                    "home_score": home_score,
                    "away_score": away_score,
                    "home_rest": 7,
                    "away_rest": 7,
                }
            )
            for team, opponent, epa in ((home, away, 1.5), (away, home, -1.0)):
                team_rows.append(
                    {
                        "game_id": game_id,
                        "team": team,
                        "season": season,
                        "week": index + 1,
                        "season_type": "REG",
                        "opponent_team": opponent,
                        "passing_epa": epa,
                        "rushing_epa": epa / 2,
                    }
                )
        # Current season results plus one unplayed game for the table builder.
        current = ingest_season()
        for index, home in enumerate(teams):
            away = teams[(index + 1) % len(teams)]
            game_id = f"{current}_01_{away}_{home}"
            games.append(
                {
                    "game_id": game_id,
                    "season": current,
                    "week": 1,
                    "game_type": "REG",
                    "gameday": f"{current}-09-07",
                    "home_team": home,
                    "away_team": away,
                    "home_score": 21,
                    "away_score": 14,
                    "home_rest": 7,
                    "away_rest": 7,
                }
            )
        games.append(
            {
                "game_id": f"{current}_02_BUF_MIA",
                "season": current,
                "week": 2,
                "game_type": "REG",
                "gameday": f"{current}-09-14",
                "home_team": "MIA",
                "away_team": "BUF",
                "home_score": "",
                "away_score": "",
                "home_rest": 7,
                "away_rest": 7,
            }
        )
        store.upsert_games(conn, games)
        store.upsert_team_weeks(conn, team_rows)
        store.upsert_player_weeks(
            conn,
            [
                {
                    "player_id": "buf-qb",
                    "game_id": f"{current}_01_BUF_TEAM",
                    "season": current,
                    "week": 1,
                    "season_type": "REG",
                    "team": "BUF",
                    "player_display_name": "Josh Allen",
                    "position": "QB",
                    "passing_yards": 280,
                    "passing_tds": 2,
                    "rushing_yards": 30,
                    "rushing_tds": 1,
                },
                {
                    "player_id": "buf-rb",
                    "game_id": f"{current}_01_BUF_TEAM",
                    "season": current,
                    "week": 1,
                    "season_type": "REG",
                    "team": "BUF",
                    "player_display_name": "James Cook",
                    "position": "RB",
                    "rushing_yards": 90,
                    "rushing_tds": 1,
                },
            ],
        )
        conn.commit()
        conn.close()

    def test_team_aliases_and_odds(self):
        self.assertEqual(resolve_team("Bills"), "BUF")
        self.assertEqual(resolve_team("49ers"), "SF")
        favorite = odds_from_probability(0.8)
        self.assertEqual(favorite["american"], -400)
        self.assertAlmostEqual(favorite["decimal"], 1.25, places=3)

    def test_nfl_index_lists_routes_and_status(self):
        for path in ("/api/nfl", "/api/nfl/"):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200, response.text)
            payload = response.json()
            self.assertTrue(payload["ok"])
            self.assertIn("GET /api/nfl/status", payload["endpoints"])
            self.assertIn("GET /api/nfl/matchup?team_a=BUF&team_b=MIA", payload["endpoints"])
            self.assertIn("GET /api/nfl/standings", payload["endpoints"])
            self.assertIn("GET /api/nfl/tables/projected", payload["endpoints"])
            self.assertIn("GET /api/nfl/playoffs", payload["endpoints"])
            self.assertTrue(payload.get("model_ready"))

    def test_matchup_uses_scheduled_home_team(self):
        response = self.client.get("/api/nfl/matchup", params={"team_a": "Bills", "team_b": "Dolphins"})
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["home_team"], "MIA")
        self.assertEqual(payload["away_team"], "BUF")
        self.assertAlmostEqual(payload["home"]["probability"] + payload["away"]["probability"], 1.0, places=3)
        self.assertIn("american", payload["home"])

    def test_team_report_returns_ranks_and_quarterback(self):
        response = self.client.get("/api/nfl/team", params={"team": "Bills"})
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["team"], "BUF")
        self.assertIn("off_rank", payload["profile"])
        self.assertIn("def_rank", payload["profile"])
        self.assertIn("backup", payload["qb"])
        self.assertEqual(payload["sport"], "nfl")
        self.assertIn("standing", payload)
        self.assertIn("recent_games", payload)
        self.assertIn("players", payload)
        self.assertNotIn("avg_shots_for_last_10", payload.get("form") or {})
        self.assertNotIn("season_averages", payload)
        soccer_path = self.client.get("/api/team/Bills/overview")
        self.assertEqual(soccer_path.status_code, 200, soccer_path.text)
        soccer_payload = soccer_path.json()
        self.assertEqual(soccer_payload["sport"], "nfl")
        self.assertEqual(soccer_payload["team"], "BUF")
        self.assertTrue(soccer_payload["recent_games"])
        self.assertNotIn("season_averages", soccer_payload)
        self.assertNotIn("last_game_lineup", soccer_payload)

    def test_tables_include_divisions_and_playoff_odds(self):
        response = self.client.get("/api/nfl/tables", params={"runs": "100", "conference": "AFC", "division": "East"})
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        east = payload["conferences"]["AFC"]["divisions"]["East"]
        self.assertEqual({row["team"] for row in east}, {"BUF", "MIA", "NE", "NYJ"})
        self.assertTrue(all("playoff_pct" in row and "super_bowl_pct" in row for row in east))
        self.assertTrue(payload["playoff_picture"])
        self.assertIn("real", payload)
        self.assertIn("projected", payload)
        self.assertIn("overall", payload["real"])
        self.assertTrue(payload["playoffs"]["stage_odds"])
        bills = next(row for row in payload["playoffs"]["stage_odds"] if row["team"] == "BUF")
        self.assertIn("divisional_pct", bills)
        self.assertIn("conference_game_pct", bills)
        self.assertEqual(set(bills["division_position_odds"]), {"1", "2", "3", "4"})
        self.assertAlmostEqual(sum(bills["division_position_odds"].values()), 1.0, places=3)

    def test_split_table_endpoints(self):
        standings = self.client.get("/api/nfl/standings", params={"conference": "AFC", "division": "East"})
        self.assertEqual(standings.status_code, 200, standings.text)
        real = standings.json()
        self.assertEqual({row["team"] for row in real["real"]["conferences"]["AFC"]["divisions"]["East"]}, {"BUF", "MIA", "NE", "NYJ"})
        self.assertIn("BUF", real["teams"])
        self.assertIn("profile", real["teams"]["BUF"])
        self.assertIn("qb", real["teams"]["BUF"])
        self.assertIn("players", real["teams"]["BUF"])
        self.assertIn("passing_yards", real["player_leaders"])
        alias = self.client.get("/api/nfl/tables/real")
        self.assertEqual(alias.status_code, 200, alias.text)
        self.assertEqual(len(alias.json()["real"]["overall"]), 32)

        projected = self.client.get("/api/nfl/tables/projected", params={"runs": "100", "conference": "AFC"})
        self.assertEqual(projected.status_code, 200, projected.text)
        projected_payload = projected.json()
        self.assertIn("projected", projected_payload)
        self.assertIn("real", projected_payload)
        self.assertEqual(
            {row["team"] for row in projected_payload["real"]["conferences"]["AFC"]["divisions"]["East"]},
            {"BUF", "MIA", "NE", "NYJ"},
        )
        self.assertEqual(
            {row["team"] for row in projected_payload["projected"]["conferences"]["AFC"]["divisions"]["East"]},
            {"BUF", "MIA", "NE", "NYJ"},
        )
        self.assertTrue(projected_payload["projected"]["conferences"]["AFC"]["table"])
        self.assertIn("w", projected_payload["real"]["conferences"]["AFC"]["divisions"]["East"][0])

        playoffs = self.client.get("/api/nfl/playoffs", params={"runs": "100", "conference": "NFC"})
        self.assertEqual(playoffs.status_code, 200, playoffs.text)
        playoff_payload = playoffs.json()
        self.assertIn("playoffs", playoff_payload)
        self.assertIn("projected", playoff_payload)
        self.assertTrue(playoff_payload["real"]["conferences"]["NFC"]["divisions"]["West"])
        self.assertTrue(playoff_payload["playoffs"]["stage_odds"])
        self.assertTrue(all(row["conference"] == "NFC" for row in playoff_payload["playoffs"]["stage_odds"]))

    def test_player_week_position_index_exists(self):
        conn = store.connect(self.db)
        try:
            names = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='nfl_player_week'"
                )
            }
        finally:
            conn.close()
        self.assertIn("idx_nfl_player_week_position", names)

    def test_snapshot_is_served_when_fingerprint_changes(self):
        from nfl import service

        service.clear_table_cache()
        first = service.season_tables(runs=40, force=True)
        self.assertTrue(first.get("projected"))
        conn = store.connect(self.db)
        try:
            conn.execute(
                """
                INSERT INTO nfl_games(
                    game_id, season, week, game_type, gameday, home_team, away_team,
                    home_score, away_score, home_rest, away_rest, payload_json
                ) VALUES (?, ?, ?, 'REG', ?, 'BUF', 'MIA', 20, 17, 7, 7, '{}')
                """,
                (
                    f"{ingest_season()}_99_MIA_BUF",
                    ingest_season(),
                    18,
                    f"{ingest_season()}-12-01",
                ),
            )
            conn.commit()
        finally:
            conn.close()
        service.clear_table_cache()
        try:
            with mock.patch("nfl.service.build_tables", side_effect=AssertionError("request rebuilt tables")):
                cached = service.season_tables(runs=None)
            self.assertEqual(cached.get("simulation_runs"), first.get("simulation_runs"))
            self.assertEqual(cached.get("season"), first.get("season"))
        finally:
            conn = store.connect(self.db)
            try:
                conn.execute("DELETE FROM nfl_games WHERE game_id = ?", (f"{ingest_season()}_99_MIA_BUF",))
                conn.commit()
            finally:
                conn.close()
            service.clear_table_cache()

    def test_matchup_reuses_cached_history(self):
        from nfl import model
        from nfl.history import clear_history_cache

        clear_history_cache()
        calls = {"games": 0}
        original = store.load_games

        def counted(conn):
            calls["games"] += 1
            return original(conn)

        with mock.patch.object(store, "load_games", side_effect=counted):
            first = model.predict_home_win("BUF", "MIA", db_path=self.db, model_path=self.root / "nfl_model.joblib")
            second = model.predict_home_win("BUF", "MIA", db_path=self.db, model_path=self.root / "nfl_model.joblib")
        self.assertEqual(calls["games"], 1)
        self.assertAlmostEqual(first["prob_home_win"], second["prob_home_win"], places=6)

    def test_projected_tables_include_win_loss_and_bye_odds(self):
        response = self.client.get("/api/nfl/tables/projected", params={"runs": "100"})
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        bills = next(row for row in payload["projected"]["overall"] if row["team"] == "BUF")
        self.assertIn("projected_wins", bills)
        self.assertIn("projected_losses", bills)
        self.assertIn("projected_record", bills)
        self.assertIn("bye_pct", bills)
        self.assertTrue(payload["bye_odds"])
        self.assertIn("bye_pct", payload["bye_odds"][0])
        east = payload["projected"]["conferences"]["AFC"]["divisions"]["East"]
        self.assertEqual({row["team"] for row in east}, {"BUF", "MIA", "NE", "NYJ"})
        self.assertEqual({row["team"] for row in payload["divisions"]["AFC East"]}, {"BUF", "MIA", "NE", "NYJ"})
        regular_east = payload["real"]["conferences"]["AFC"]["divisions"]["East"]
        self.assertEqual({row["team"] for row in regular_east}, {"BUF", "MIA", "NE", "NYJ"})
        self.assertTrue(all("w" in row and "l" in row and "division_rank" in row for row in regular_east))
        bills = next(row for row in east if row["team"] == "BUF")
        self.assertIn("current_record", bills)
        self.assertIn("projected_record", bills)

    def test_playoffs_and_team_page_include_division_tables(self):
        playoffs = self.client.get("/api/nfl/playoffs", params={"runs": "100"})
        self.assertEqual(playoffs.status_code, 200, playoffs.text)
        playoff_payload = playoffs.json()
        self.assertEqual(
            {row["team"] for row in playoff_payload["real"]["conferences"]["NFC"]["divisions"]["West"]},
            {"ARI", "LA", "SF", "SEA"},
        )
        self.assertEqual(
            {row["team"] for row in playoff_payload["projected"]["divisions"]["AFC North"]},
            {"BAL", "CIN", "CLE", "PIT"},
        )
        bracket = self.client.get("/api/nfl/playoffs/bracket", params={"runs": "100"})
        self.assertEqual(bracket.status_code, 200, bracket.text)
        self.assertTrue(bracket.json()["real"]["conferences"]["AFC"]["divisions"]["East"])
        team = self.client.get("/api/nfl/team/BUF")
        self.assertEqual(team.status_code, 200, team.text)
        team_payload = team.json()
        self.assertEqual({row["team"] for row in team_payload["division_table"]}, {"BUF", "MIA", "NE", "NYJ"})
        self.assertEqual(
            {row["team"] for row in team_payload["projected"]["division_table"]},
            {"BUF", "MIA", "NE", "NYJ"},
        )

    def test_games_can_be_queried_by_week_and_date(self):
        season = ingest_season()
        by_week = self.client.get("/api/nfl/games", params={"week": "2"})
        self.assertEqual(by_week.status_code, 200, by_week.text)
        games = by_week.json()["games"]
        self.assertEqual(len(games), 1)
        self.assertEqual(games[0]["home_team"], "MIA")
        self.assertEqual(games[0]["status"], "scheduled")
        self.assertIn(games[0]["projection"]["projected_winner"], {"BUF", "MIA"})
        by_date = self.client.get("/api/nfl/games", params={"date": f"{season}-09-14"})
        self.assertEqual(by_date.status_code, 200, by_date.text)
        self.assertEqual(by_date.json()["games"][0]["game_id"], games[0]["game_id"])
        detail = self.client.get(f"/api/nfl/games/{games[0]['game_id']}")
        self.assertEqual(detail.status_code, 200, detail.text)
        game = detail.json()["game"]
        self.assertEqual(game["projection"]["projected_winner"], games[0]["projection"]["projected_winner"])
        self.assertEqual(game["players"]["away"]["passer"]["name"], "Josh Allen")
        self.assertIn("passing_yards", game["players"]["away"]["passer"]["projected_game"])

    def test_player_stats_and_projections(self):
        stats = self.client.get("/api/nfl/players", params={"team": "BUF", "position": "QB"})
        self.assertEqual(stats.status_code, 200, stats.text)
        passer = stats.json()["players"][0]
        self.assertEqual(passer["name"], "Josh Allen")
        self.assertEqual(passer["passing_yards"], 280)
        projected = self.client.get("/api/nfl/players/projections", params={"team": "Bills"})
        self.assertEqual(projected.status_code, 200, projected.text)
        allen = next(row for row in projected.json()["players"] if row["name"] == "Josh Allen")
        self.assertGreater(allen["projected"]["passing_yards"], allen["current"]["passing_yards"])
        self.assertIn("passing_tds", allen["projected"])
        self.assertIn("rushing_tds", allen["projected"])

    def test_playoff_bracket_uses_likely_winners(self):
        response = self.client.get("/api/nfl/playoffs/bracket", params={"runs": "100"})
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        bracket = payload["bracket"]
        self.assertIn("AFC", bracket["conferences"])
        self.assertIn("NFC", bracket["conferences"])
        wild = [row for row in bracket["conferences"]["AFC"] if row["round"] == "wild_card"]
        self.assertEqual(len(wild), 3)
        self.assertTrue(all(row.get("projected_winner") for row in wild))
        self.assertTrue(any(row["round"] == "conference" for row in bracket["conferences"]["AFC"]))
        self.assertIn(payload["bracket"]["super_bowl"]["projected_winner"], {
            payload["bracket"]["super_bowl"]["home_team"],
            payload["bracket"]["super_bowl"]["away_team"],
        })
        self.assertTrue(payload["bye_odds"])

    def test_train_requires_admin_token(self):
        denied = self.client.post("/api/nfl/train")
        self.assertEqual(denied.status_code, 401)
        with mock.patch("nfl.service.train_on_demand", return_value={"ok": True, "train": {"action": "trained"}}):
            allowed = self.client.post("/api/nfl/train", headers={"X-Admin-Token": TOKEN})
        self.assertEqual(allowed.status_code, 200, allowed.text)
        self.assertTrue(allowed.json()["ok"])


def ingest_season() -> int:
    from nfl.ingest import current_nfl_season

    return current_nfl_season()


if __name__ == "__main__":
    unittest.main()
