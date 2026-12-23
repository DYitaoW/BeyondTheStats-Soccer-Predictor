#!/usr/bin/env python3
"""NFL player stat projections: history, vacated targets, training, and the API route."""
from __future__ import annotations

import json
import os
import random
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT, ROOT / "Website"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from nfl import model, players, store  # noqa: E402
from nfl.teams import TEAMS  # noqa: E402

SEASONS = (2009, 2010, 2011)
WEEKS = 16


def _line(team, pid, position, game_id, season, week, **stats):
    row = {"player_id": f"{team}_{pid}", "player_name": f"{team} {pid}", "position": position, "team": team,
           "game_id": game_id, "season": season, "week": week, "season_type": "REG"}
    row.update(stats)
    return row


def _team_lines(rng, team, game_id, season, week, wr1_out):
    qb_att = rng.randint(26, 38)
    wr1 = 0 if wr1_out else rng.randint(6, 10)
    wr2 = rng.randint(8, 11) if wr1_out else rng.randint(3, 5)
    te = rng.randint(3, 6)
    rb_targets = rng.randint(1, 4)
    lines = [
        _line(team, "qb", "QB", game_id, season, week, attempts=qb_att, completions=int(qb_att * 0.65),
              passing_yards=qb_att * 7, passing_tds=rng.randint(0, 3), passing_interceptions=rng.randint(0, 1),
              sacks_suffered=2, carries=3, rushing_yards=12, rushing_tds=0, passing_epa=3.0, rushing_epa=0.5),
        _line(team, "qb2", "QB", game_id, season, week, attempts=2, completions=1, passing_yards=8, passing_epa=-0.5),
        _line(team, "rb", "RB", game_id, season, week, carries=rng.randint(14, 22), rushing_yards=rng.randint(50, 110),
              rushing_tds=rng.randint(0, 1), targets=rb_targets, receptions=rb_targets - 1, receiving_yards=rb_targets * 6,
              rushing_epa=1.0, receiving_epa=0.3),
        _line(team, "wr2", "WR", game_id, season, week, targets=wr2, receptions=int(wr2 * 0.6),
              receiving_yards=wr2 * 8, receiving_tds=rng.randint(0, 1), receiving_epa=1.0),
        _line(team, "te", "TE", game_id, season, week, targets=te, receptions=te - 1, receiving_yards=te * 9,
              receiving_tds=0, receiving_epa=0.8),
    ]
    if not wr1_out:
        lines.append(_line(team, "wr1", "WR", game_id, season, week, targets=wr1, receptions=int(wr1 * 0.65),
                           receiving_yards=wr1 * 11, receiving_tds=rng.randint(0, 1), receiving_epa=2.5))
    return lines


def seed_store(db: Path) -> list[str]:
    rng = random.Random(7)
    teams = list(TEAMS)[:8]
    games, team_rows, player_rows, injuries = [], [], [], []
    for season in SEASONS:
        for week in range(1, WEEKS + 1):
            order = teams[week % 8:] + teams[: week % 8]
            for index in range(4):
                home, away = order[index], order[7 - index]
                game_id = f"{season}_{week:02d}_{away}_{home}"
                home_score, away_score = rng.randint(10, 35), rng.randint(10, 35)
                if home_score == away_score:
                    home_score += 3
                games.append({"game_id": game_id, "season": season, "week": week, "game_type": "REG",
                              "gameday": f"{season}-09-{week:02d}", "home_team": home, "away_team": away,
                              "home_score": home_score, "away_score": away_score, "home_rest": 7, "away_rest": 7,
                              "home_qb_id": f"{home}_qb", "away_qb_id": f"{away}_qb"})
                for team, opponent in ((home, away), (away, home)):
                    team_rows.append({"game_id": game_id, "team": team, "season": season, "week": week,
                                      "season_type": "REG", "opponent_team": opponent, "passing_epa": rng.uniform(-3, 5),
                                      "rushing_epa": rng.uniform(-2, 2), "attempts": 33, "carries": 25})
                    wr1_out = rng.random() < 0.2
                    if wr1_out:
                        injuries.append({"season": season, "week": week, "team": team, "gsis_id": f"{team}_wr1",
                                         "full_name": f"{team} wr1", "position": "WR", "report_status": "Out"})
                    player_rows.extend(_team_lines(rng, team, game_id, season, week, wr1_out))
    conn = store.connect(db)
    try:
        store.upsert_games(conn, games)
        store.upsert_team_weeks(conn, team_rows)
        store.upsert_player_weeks(conn, player_rows)
        store.upsert_injuries(conn, injuries)
        conn.commit()
    finally:
        conn.close()
    return teams


class PlayerProjectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        cls.db = cls.root / "nfl_store.db"
        cls._env = {"BTS_NFL_OUTPUT_DIR": str(cls.root), "BTS_NFL_STORE_PATH": str(cls.db)}
        cls._old = {key: os.environ.get(key) for key in cls._env}
        os.environ.update(cls._env)
        cls.teams = seed_store(cls.db)
        cls.model_path = cls.root / "nfl_player_model.joblib"
        cls.result = players.train_player_model(force=True, db_path=cls.db, model_path=cls.model_path, backtest_seasons=1)

    @classmethod
    def tearDownClass(cls):
        for key, value in cls._old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        cls.tmp.cleanup()

    def _game(self, home, away, week=WEEKS + 1):
        return {"game_id": f"future_{home}_{away}_{week}", "season": SEASONS[-1], "week": week,
                "home_team": home, "away_team": away, "home_rest": 7, "away_rest": 7}

    def _project(self, game, injuries=None):
        context = model.load_context(self.db)
        if injuries is not None:
            context = dict(context, injuries=injuries)
        bundle = players.load_player_bundle(self.model_path)
        ps = players.player_state(context, self.db)
        return {side: players.project_side(bundle, ps, context["state"], game, side, context["injuries"])["players"]
                for side in ("home", "away")}

    def test_history_tracks_shares_and_defense(self):
        context = model.load_context(self.db)
        ps = players.player_state(context, self.db)
        team = self.teams[0]
        wr1 = ps.players[f"{team}_wr1"]
        self.assertGreater(wr1["target_share"], ps.players[f"{team}_te"]["target_share"])
        self.assertGreater(ps.players[f"{team}_rb"]["carry_share"], 0.7)
        self.assertGreater(ps.defense[team]["passing_yards"], 100)
        self.assertGreater(ps.season_mean(f"{team}_qb", SEASONS[-1], "attempts"), 25)

    def test_training_reports_model_and_baselines(self):
        self.assertEqual(self.result["action"], "trained")
        metrics = self.result["metrics"]
        self.assertEqual(metrics["seasons"], [SEASONS[-1]])
        for group, stats in players.GROUP_STATS.items():
            for stat in stats:
                entry = metrics["groups"][group][stat]
                self.assertIn("mae", entry["model"])
                self.assertIn("recent_average", entry)
                self.assertIn("season_average", entry)
        again = players.train_player_model(force=False, db_path=self.db, model_path=self.model_path, backtest_seasons=1)
        self.assertEqual(again["action"], "skipped")

    def test_projects_quarterback_and_skill_players(self):
        home, away = self.teams[0], self.teams[1]
        projected = self._project(self._game(home, away))
        positions = [p["position"] for p in projected["home"]]
        self.assertEqual(positions[0], "QB")
        self.assertEqual(projected["home"][0]["player_id"], f"{home}_qb")
        self.assertIn("RB", positions)
        self.assertIn("TE", positions)
        qb = projected["home"][0]["projection"]
        self.assertGreater(qb["attempts"], 20)
        self.assertLessEqual(qb["completions"], qb["attempts"])
        for player in projected["home"]:
            self.assertGreaterEqual(player["prob_anytime_td"], 0.0)
            self.assertLessEqual(player["prob_anytime_td"], 1.0)

    def test_ruled_out_receiver_is_dropped_and_his_targets_move(self):
        home, away = self.teams[0], self.teams[1]
        week = WEEKS + 1
        game = self._game(home, away, week)
        healthy = self._project(game, injuries={})
        hurt = self._project(game, injuries={(SEASONS[-1], week, home, f"{home}_wr1"): "Out"})
        ids = [p["player_id"] for p in hurt["home"]]
        self.assertNotIn(f"{home}_wr1", ids)
        self.assertIn(f"{home}_wr1", [p["player_id"] for p in healthy["home"]])
        before = next(p for p in healthy["home"] if p["player_id"] == f"{home}_wr2")["projection"]["targets"]
        after = next(p for p in hurt["home"] if p["player_id"] == f"{home}_wr2")["projection"]["targets"]
        self.assertGreater(after, before)

    def test_backup_quarterback_shows_his_own_status(self):
        home, away = self.teams[0], self.teams[1]
        week = WEEKS + 1
        game = self._game(home, away, week)
        projected = self._project(game, injuries={(SEASONS[-1], week, home, f"{home}_qb"): "Out"})
        qb = projected["home"][0]
        self.assertEqual(qb["player_id"], f"{home}_qb2")
        self.assertIsNone(qb["status"])

    def test_api_route_and_output_never_mentions_betting_lines(self):
        from starlette.testclient import TestClient
        from app import app

        # The model was saved where the service looks for it (BTS_NFL_OUTPUT_DIR).
        client = TestClient(app)
        home, away = self.teams[0], self.teams[1]
        response = client.get(f"/api/nfl/players?team_a={home}&team_b={away}")
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["home"])
        self.assertTrue(payload["away"])
        text = json.dumps(payload).lower()
        for word in ("spread", "moneyline", "total_line", "market", "implied", "exp_total", "exp_margin"):
            self.assertNotIn(word, text)
        self.assertEqual(client.get("/api/nfl/players").status_code, 400)
        status = client.get("/api/nfl/status").json()
        self.assertTrue(status["player_model_ready"])
        self.assertIn("groups", status["player_metrics"])


if __name__ == "__main__":
    unittest.main()
