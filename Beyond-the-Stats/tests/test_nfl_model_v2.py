#!/usr/bin/env python3
"""NFL feature, model, and standings behaviour added with model version 2."""
from __future__ import annotations

import json
import os
import random
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from nfl import features, model, store  # noqa: E402
from nfl.season import sample_margin  # noqa: E402
from nfl.teams import TEAMS, normalize_team  # noqa: E402
from nfl.tiebreak import Standings  # noqa: E402


def _game(game_id, season, week, home, away, hs, as_, **extra):
    row = {
        "game_id": game_id,
        "season": season,
        "week": week,
        "gameday": extra.pop("gameday", f"{season}-09-{week + 6:02d}"),
        "home_team": home,
        "away_team": away,
        "home_score": hs,
        "away_score": as_,
        "home_rest": 7,
        "away_rest": 7,
    }
    row.update(extra)
    return row


class TeamCodeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "nfl.db"

    def test_normalize_team(self):
        self.assertEqual(normalize_team("OAK"), "LV")
        self.assertEqual(normalize_team("SD"), "LAC")
        self.assertEqual(normalize_team("STL"), "LA")
        self.assertEqual(normalize_team("buf"), "BUF")

    def test_upserts_store_current_codes(self):
        conn = store.connect(self.db)
        try:
            store.upsert_games(conn, [_game("2010_01_SD_OAK", 2010, 1, "OAK", "SD", 20, 17)])
            store.upsert_injuries(
                conn,
                [{"season": 2010, "week": 1, "team": "STL", "gsis_id": "p1", "report_status": "Out"}],
            )
            conn.commit()
            game = conn.execute("SELECT home_team, away_team FROM nfl_games").fetchone()
            injury = conn.execute("SELECT team FROM nfl_injuries").fetchone()
        finally:
            conn.close()
        self.assertEqual((game["home_team"], game["away_team"]), ("LV", "LAC"))
        self.assertEqual(injury["team"], "LA")

    def test_existing_rows_are_migrated_once(self):
        conn = store.connect(self.db)
        conn.execute("DELETE FROM nfl_meta")
        conn.execute(
            "INSERT INTO nfl_games(game_id, season, home_team, away_team, payload_json) VALUES ('g', 2005, 'STL', 'SD', '{}')"
        )
        conn.commit()
        conn.close()
        conn = store.connect(self.db)
        try:
            row = conn.execute("SELECT home_team, away_team FROM nfl_games").fetchone()
        finally:
            conn.close()
        self.assertEqual((row["home_team"], row["away_team"]), ("LA", "LAC"))

    def test_load_games_exposes_lines_and_venue(self):
        conn = store.connect(self.db)
        try:
            store.upsert_games(
                conn,
                [_game("g1", 2024, 1, "BUF", "MIA", 20, 10, spread_line="3.5", location="Neutral", roof="dome")],
            )
            conn.commit()
            games = store.load_games(conn)
        finally:
            conn.close()
        self.assertEqual(games[0]["spread_line"], "3.5")
        self.assertEqual(games[0]["location"], "Neutral")
        self.assertNotIn("payload_json", games[0])


class FeatureTests(unittest.TestCase):
    def _history(self):
        return [
            _game("a1", 2024, 1, "BUF", "MIA", 35, 3),
            _game("a2", 2024, 1, "KC", "NYJ", 10, 13),
            _game("a3", 2024, 2, "MIA", "KC", 17, 20),
            _game("a4", 2024, 2, "NYJ", "BUF", 7, 31),
        ]

    def test_elo_moves_more_for_bigger_wins_and_reverts_in_offseason(self):
        blowout = features.FeatureState().replay([_game("g", 2024, 1, "BUF", "MIA", 40, 0)])
        close = features.FeatureState().replay([_game("g", 2024, 1, "BUF", "MIA", 21, 20)])
        mean = features.PARAMS["elo_mean"]
        self.assertGreater(blowout.elo["BUF"] - mean, close.elo["BUF"] - mean)
        self.assertLess(abs(blowout.elo_for("BUF", 2025) - mean), abs(blowout.elo_for("BUF", 2024) - mean))

    def test_same_day_games_do_not_feed_each_other(self):
        games = self._history() + [
            _game("b1", 2024, 3, "BUF", "KC", 24, 21, gameday="2024-09-22"),
            _game("b2", 2024, 3, "MIA", "NYJ", 30, 0, gameday="2024-09-22"),
        ]
        rows = {row["game_id"]: row for row in features.build_training_rows(games, {})}
        alone = {row["game_id"]: row for row in features.build_training_rows(games[:4] + games[5:], {})}
        self.assertEqual(rows["b2"]["features"], alone["b2"]["features"])

    def test_neutral_site_has_no_home_field(self):
        state = features.FeatureState().replay(self._history())
        home = state.row_for({"home_team": "BUF", "away_team": "KC", "season": 2024})
        neutral = state.row_for({"home_team": "BUF", "away_team": "KC", "season": 2024, "location": "Neutral"})
        self.assertEqual(home["features"]["home_field"], 1.0)
        self.assertEqual(neutral["features"]["home_field"], 0.0)

    def test_missing_rest_uses_days_since_last_game(self):
        state = features.FeatureState().replay(
            [
                _game("r1", 2024, 1, "BUF", "MIA", 20, 10, gameday="2024-09-08"),
                _game("r2", 2024, 1, "KC", "NYJ", 20, 10, gameday="2024-09-05"),
            ]
        )
        row = state.row_for(
            {"home_team": "BUF", "away_team": "KC", "season": 2024, "gameday": "2024-09-12", "home_rest": None, "away_rest": None}
        )
        self.assertEqual(row["features"]["rest_diff"], 4.0 - 7.0)

    def test_betting_lines_stay_out_of_features(self):
        state = features.FeatureState().replay(self._history())
        row = state.row_for(
            {
                "home_team": "BUF",
                "away_team": "KC",
                "season": 2024,
                "spread_line": "3",
                "home_moneyline": "-150",
                "away_moneyline": "130",
                "total_line": "47.5",
            }
        )
        for key in features.MARKET_KEYS:
            self.assertNotIn(key, row["features"])
        self.assertGreater(row["market"]["market_logit"], 0)
        self.assertEqual(row["market"]["spread_line"], 3.0)
        self.assertIsNone(state.row_for({"home_team": "BUF", "away_team": "KC", "season": 2024})["market"])

    def test_ruled_out_starter_is_replaced_for_unplayed_games_only(self):
        qb = lambda pid, att, epa: {"player_id": pid, "player_name": pid, "attempts": att, "passing_epa": epa}
        games = [
            _game("q1", 2024, 1, "BUF", "MIA", 30, 10, home_qb_id="star", away_qb_id="mia1"),
            _game("q2", 2024, 2, "MIA", "BUF", 10, 30, home_qb_id="mia1", away_qb_id="star"),
            _game("q3", 2024, 3, "BUF", "MIA", 10, 20, home_qb_id="backup", away_qb_id="mia1"),
        ]
        qb_weeks = {
            ("q1", "BUF"): [qb("star", 35, 15.0)],
            ("q1", "MIA"): [qb("mia1", 30, -2.0)],
            ("q2", "BUF"): [qb("star", 30, 12.0)],
            ("q2", "MIA"): [qb("mia1", 30, -3.0)],
            ("q3", "BUF"): [qb("backup", 25, -6.0)],
            ("q3", "MIA"): [qb("mia1", 30, 1.0)],
        }
        state = features.FeatureState({}, qb_weeks).replay(games)
        upcoming = {"home_team": "BUF", "away_team": "MIA", "season": 2024, "week": 4}
        healthy = state.row_for(upcoming, {})
        injured = state.row_for(upcoming, {(2024, 4, "BUF", "star"): "Out"})
        self.assertEqual(healthy["home_qb"]["player_id"], "star")
        self.assertEqual(injured["home_qb"]["player_id"], "backup")
        self.assertTrue(injured["home_qb"]["unavailable"])
        self.assertTrue(injured["home_qb"]["backup"])
        self.assertLess(injured["features"]["qb_drop_diff"], healthy["features"]["qb_drop_diff"])
        self.assertLess(injured["features"]["qb_value_diff"], healthy["features"]["qb_value_diff"])
        # A finished game keeps the starter who actually played.
        finished = dict(upcoming, home_qb_id="star", home_score=20, away_score=10)
        self.assertEqual(state.row_for(finished, {(2024, 4, "BUF", "star"): "Out"})["home_qb"]["player_id"], "star")
        # With no week, the latest report of the season is used.
        latest = state.row_for(dict(upcoming, week=None), {(2024, 3, "BUF", "star"): "Out"})
        self.assertEqual(latest["home_qb"]["player_id"], "backup")


class SkillPlayerTests(unittest.TestCase):
    """Skill-player production, roster availability, and quarterback rushing."""

    def _state(self, rosters=None):
        wr = lambda pid, epa, pos="WR": {"player_id": pid, "player_name": pid.upper(), "position": pos, "receiving_epa": epa, "rushing_epa": 0}
        games = [
            _game(f"s{week}", 2024, week, "BUF", "MIA", 24, 17, home_qb_id="qb1", away_qb_id="qb2") for week in range(1, 4)
        ]
        skill = {}
        for week in range(1, 4):
            skill[(f"s{week}", "BUF")] = [wr("star", 6.0), wr("depth", 0.5), wr("rb", 2.0, "RB")]
            skill[(f"s{week}", "MIA")] = [wr("mia_wr", 1.0)]
        qb = lambda pid, att, epa, car=0, rush=0: {"player_id": pid, "player_name": pid, "attempts": att, "passing_epa": epa, "carries": car, "rushing_epa": rush}
        qb_weeks = {}
        for week in range(1, 4):
            qb_weeks[(f"s{week}", "BUF")] = [qb("qb1", 30, 6.0), qb("qb1b", 2, -1.0)]
            qb_weeks[(f"s{week}", "MIA")] = [qb("qb2", 30, 3.0)]
        return features.FeatureState({}, qb_weeks, skill_weeks=skill, rosters=rosters or {}).replay(games)

    def test_ruled_out_receiver_counts_as_missing_production(self):
        state = self._state()
        game = {"home_team": "BUF", "away_team": "MIA", "season": 2024, "week": 4}
        healthy = state.row_for(game, {})
        injured = state.row_for(game, {(2024, 4, "BUF", "star"): "Out"})
        self.assertEqual(healthy["features"]["skill_missing_diff"], 0.0)
        self.assertLess(injured["features"]["skill_missing_diff"], 0.0)
        self.assertEqual(injured["home_skill_out"][0]["player_id"], "star")
        questionable = state.row_for(game, {(2024, 4, "BUF", "star"): "Questionable"})
        self.assertLess(injured["features"]["skill_missing_diff"], questionable["features"]["skill_missing_diff"])
        self.assertLess(questionable["features"]["skill_missing_diff"], 0.0)

    def test_roster_reserve_or_departure_counts_as_missing(self):
        rosters = {(2024, 4, "BUF"): {"star": "RES", "depth": "ACT", "qb1": "ACT", "qb1b": "ACT"}}
        state = self._state(rosters)
        row = state.row_for({"home_team": "BUF", "away_team": "MIA", "season": 2024, "week": 4}, {})
        out = {item["player_id"]: item["status"] for item in row["home_skill_out"]}
        self.assertEqual(out.get("star"), "Reserve")
        self.assertEqual(out.get("rb"), "Not on roster")
        self.assertNotIn("depth", out)

    def test_player_counts_for_his_new_team_after_a_trade(self):
        state = self._state()
        state.skill_weeks[("t1", "KC")] = [{"player_id": "star", "position": "WR", "receiving_epa": 5.0, "rushing_epa": 0}]
        state.record(_game("t1", 2024, 4, "KC", "NYJ", 20, 10))
        self.assertNotIn("star", state.team_recent["BUF"])
        self.assertIn("star", state.team_recent["KC"])

    def test_last_weeks_report_applies_until_the_new_one_is_out(self):
        state = self._state()
        game = {"home_team": "BUF", "away_team": "MIA", "season": 2024, "week": 5}
        stale = state.row_for(game, {(2024, 4, "BUF", "star"): "Out"})
        self.assertEqual(stale["home_skill_out"][0]["player_id"], "star")
        fresh = state.row_for(game, {(2024, 4, "BUF", "star"): "Out", (2024, 5, "BUF", "depth"): "Questionable"})
        self.assertNotIn("star", [item["player_id"] for item in fresh["home_skill_out"]])

    def test_report_from_two_weeks_back_applies_when_none_since(self):
        state = self._state()
        row = state.row_for({"home_team": "BUF", "away_team": "MIA", "season": 2024, "week": 6}, {(2024, 4, "BUF", "star"): "Out"})
        self.assertEqual(row["home_skill_out"][0]["player_id"], "star")
        old = state.row_for({"home_team": "BUF", "away_team": "MIA", "season": 2024, "week": 7}, {(2024, 4, "BUF", "star"): "Out"})
        self.assertEqual(old["home_skill_out"], [])

    def test_listed_practice_squad_starter_is_trusted(self):
        rosters = {(2024, 4, "BUF"): {"qb1": "ACT", "qb9": "DEV"}}
        state = self._state(rosters)
        row = state.row_for({"home_team": "BUF", "away_team": "MIA", "season": 2024, "week": 4, "home_qb_id": "qb9"}, {})
        self.assertEqual(row["home_qb"]["player_id"], "qb9")
        self.assertFalse(row["home_qb"]["unavailable"])

    def test_players_drop_off_after_the_window(self):
        state = self._state()
        for week in range(4, 4 + features.PARAMS["skill_window"]):
            state.record(_game(f"later{week}", 2024, week, "BUF", "NYJ", 20, 10))
        row = state.row_for({"home_team": "BUF", "away_team": "MIA", "season": 2024, "week": 9}, {(2024, 9, "BUF", "star"): "Out"})
        self.assertEqual(row["home_skill_out"], [])

    def test_quarterback_rushing_raises_value(self):
        state = self._state()
        before = state.qb_value("qb1", 2024)
        state.qb_weeks[("r1", "BUF")] = [
            {"player_id": "qb1", "attempts": 30, "passing_epa": 6.0, "carries": 8, "rushing_epa": 6.0}
        ]
        state.record(_game("r1", 2024, 4, "BUF", "NYJ", 20, 10))
        self.assertGreater(state.qb_value("qb1", 2024), before)

    def test_quarterback_on_reserve_is_replaced_without_an_injury_listing(self):
        rosters = {(2024, 4, "BUF"): {"qb1": "RES", "qb1b": "ACT"}}
        state = self._state(rosters)
        row = state.row_for({"home_team": "BUF", "away_team": "MIA", "season": 2024, "week": 4}, {})
        self.assertEqual(row["home_qb"]["player_id"], "qb1b")
        self.assertTrue(row["home_qb"]["unavailable"])
        self.assertEqual(row["home_qb"]["injury_status"], "Reserve")
        # The replacement must be with the team: a released backup is skipped.
        rosters = {(2024, 4, "BUF"): {"qb1": "RES", "qb1b": "CUT", "qb3": "ACT"}}
        state = self._state(rosters)
        state.team_qb[(2024, "BUF")]["qb3"] = 1.0
        row = state.row_for({"home_team": "BUF", "away_team": "MIA", "season": 2024, "week": 4}, {})
        self.assertEqual(row["home_qb"]["player_id"], "qb3")


class ModelTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.db = root / "nfl.db"
        self.model_path = root / "model.joblib"
        self._old = {key: os.environ.get(key) for key in ("BTS_NFL_OUTPUT_DIR", "BTS_NFL_STORE_PATH")}
        os.environ["BTS_NFL_OUTPUT_DIR"] = str(root)
        os.environ["BTS_NFL_STORE_PATH"] = str(self.db)
        self.addCleanup(self._restore)
        rng = random.Random(7)
        teams = list(TEAMS)[:8]
        strength = {team: index for index, team in enumerate(teams)}
        games = []
        for season in (2021, 2022, 2023, 2024):
            for week in range(1, 31):
                home, away = rng.sample(teams, 2)
                neutral = week % 5 == 0
                edge = strength[home] - strength[away] + (0.0 if neutral else 3.0)
                margin = int(round(rng.gauss(edge * 2, 10))) or 1
                spread = edge * 2
                games.append(
                    _game(
                        f"{season}_{week:02d}_{away}_{home}",
                        season,
                        week,
                        home,
                        away,
                        20 + max(0, margin),
                        20 + max(0, -margin),
                        game_type="REG",
                        spread_line=str(spread),
                        total_line="44",
                        location="Neutral" if neutral else "Home",
                    )
                )
        conn = store.connect(self.db)
        store.upsert_games(conn, games)
        conn.commit()
        conn.close()

    def _restore(self):
        for key, value in self._old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def test_backtest_covers_several_seasons_and_market_model_is_saved(self):
        trained = model.train_model(db_path=self.db, model_path=self.model_path, force=True)
        metrics = trained["metrics"]
        backtest = metrics["backtest"]
        self.assertEqual(metrics["holdout_season"], 2024)
        self.assertGreaterEqual(len(backtest["per_season"]), 2)
        self.assertIn("market_baseline", backtest)
        self.assertTrue(backtest["calibration"])
        bundle = model.load_bundle(self.model_path)
        self.assertIsNotNone(bundle["market"])
        self.assertEqual(bundle["base"]["feature_names"], list(features.FEATURE_NAMES))

    def test_unscheduled_matchup_uses_season_stats(self):
        model.train_model(db_path=self.db, model_path=self.model_path, force=True)
        teams = list(TEAMS)[:8]
        result = model.predict_home_win(teams[7], teams[0], db_path=self.db, model_path=self.model_path, season=2024)
        self.assertGreater(result["home_profile"]["games"], 0)
        self.assertGreater(result["features"]["point_diff"], 0.0)
        self.assertGreater(result["features"]["elo_diff"], 0.0)
        text = json.dumps(result, default=str)
        for word in ("spread", "moneyline", "total_line", "market"):
            self.assertNotIn(word, text)
        neutral = model.predict_home_win(
            teams[7], teams[0], db_path=self.db, model_path=self.model_path, season=2024, neutral=True
        )
        self.assertLess(neutral["prob_home_win"], result["prob_home_win"])

    def test_completed_meeting_is_not_used_as_game_context(self):
        context = {"games_by_id": {"g": {"game_id": "g", "season": 2024, "week": 3, "home_team": "BUF", "away_team": "MIA",
                                         "home_score": 20, "away_score": 10, "home_qb_id": "old", "spread_line": "3", "location": "Neutral"}}}
        game = model.matchup_game(context, "BUF", "MIA", {"game_id": "g"}, 2024)
        self.assertNotIn("week", game)
        self.assertNotIn("home_qb_id", game)
        self.assertNotIn("spread_line", game)
        self.assertEqual(game["location"], "Neutral")

    def test_old_model_files_are_reported_as_stale(self):
        import joblib

        joblib.dump({"model": None, "feature_names": []}, self.model_path)
        with self.assertRaises(model.StaleModelError):
            model.load_bundle(self.model_path)


def _season(results):
    return Standings(results, rng=random.Random(1))


class TiebreakerTests(unittest.TestCase):
    def test_division_tie_goes_to_head_to_head_winner(self):
        # BUF and MIA both 1-1; MIA beat BUF.
        s = _season([("MIA", "BUF", 3), ("BUF", "KC", 10), ("DEN", "MIA", 7)])
        order = s.division_order("AFC", "East")
        self.assertLess(order.index("MIA"), order.index("BUF"))

    def test_division_record_breaks_split_head_to_head(self):
        # BUF and MIA split and both finish 2-2. MIA lost outside the division; BUF lost to NYJ.
        s = _season(
            [
                ("BUF", "MIA", 7),
                ("MIA", "BUF", 7),
                ("NYJ", "BUF", 3),
                ("MIA", "NE", 3),
                ("BUF", "KC", 3),
                ("DEN", "MIA", 3),
            ]
        )
        self.assertEqual(s.record("BUF"), s.record("MIA"))
        order = s.division_order("AFC", "East")
        self.assertLess(order.index("MIA"), order.index("BUF"))

    def test_wildcard_tie_uses_one_club_per_division(self):
        # BUF, MIA (East) and PIT (North) are 1-0. BUF wins the East tie on net
        # points, so MIA cannot be placed above BUF.
        s = _season([("BUF", "NE", 30), ("MIA", "NYJ", 1), ("PIT", "CLE", 3)])
        order = s.conference_order(["MIA", "BUF", "PIT"])
        self.assertLess(order.index("BUF"), order.index("MIA"))

    def test_three_club_sweep(self):
        # KC (West) beat HOU (South) and PIT (North); all three finish 2-1.
        s = _season(
            [
                ("KC", "HOU", 3),
                ("KC", "PIT", 3),
                ("NE", "KC", 3),
                ("HOU", "BAL", 3),
                ("HOU", "CLE", 3),
                ("PIT", "NYJ", 3),
                ("PIT", "TEN", 3),
            ]
        )
        self.assertEqual({s.record(t) for t in ("KC", "HOU", "PIT")}, {(2, 1, 0)})
        self.assertEqual(s.conference_order(["HOU", "PIT", "KC"])[0], "KC")

    def test_ties_count_half(self):
        s = _season([("BUF", "MIA", 0), ("NYJ", "NE", 3)])
        self.assertEqual(s.record("BUF"), (0, 0, 1))
        self.assertEqual(s.pct("BUF"), 0.5)

    def test_seeds_have_four_division_winners_then_three_wild_cards(self):
        rng = random.Random(3)
        teams = list(TEAMS)
        results = []
        for _ in range(272):
            home, away = rng.sample(teams, 2)
            results.append((home, away, rng.choice([-10, -3, 3, 7, 14])))
        s = Standings(results, rng=rng)
        for conference in ("AFC", "NFC"):
            seeds = s.seeds(conference)
            self.assertEqual(len(seeds), 7)
            self.assertEqual(len(set(seeds)), 7)
            winners = {s.division_winner(conference, d) for d in ("East", "North", "South", "West")}
            self.assertEqual(set(seeds[:4]), winners)
            self.assertTrue(all(TEAMS[team][1] == conference for team in seeds))

    def test_sampled_margins_match_the_probability(self):
        rng = random.Random(11)
        draws = [sample_margin(0.7, rng) for _ in range(20000)]
        wins = sum(1 for m in draws if m > 0) / len(draws)
        ties = sum(1 for m in draws if m == 0) / len(draws)
        self.assertAlmostEqual(wins, 0.7, delta=0.02)
        self.assertLess(ties, 0.01)


if __name__ == "__main__":
    unittest.main()
