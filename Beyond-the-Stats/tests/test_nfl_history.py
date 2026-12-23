#!/usr/bin/env python3
"""NFL history stays in its own store and trains without current-game leakage."""
from __future__ import annotations

import csv
import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from nfl import features, ingest, model, store
from nfl.paths import nfl_store_file
from shared import paths


def _write_csv(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)


class NflHistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = self.root / "nfl_store.db"
        self.model_path = self.root / "nfl_model.joblib"
        self.sources = self.root / "sources"
        self._env = {
            "BTS_NFL_OUTPUT_DIR": str(self.root / "nfl-output"),
            "BTS_NFL_STORE_PATH": str(self.db),
        }
        self._old = {key: os.environ.get(key) for key in self._env}
        os.environ.update(self._env)
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        for key, value in self._old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def test_store_path_is_not_the_soccer_database(self):
        self.assertNotEqual(Path(paths.NFL_STORE_FILE).resolve(), Path(paths.SQLITE_STORE_FILE).resolve())
        self.assertTrue(str(paths.NFL_STORE_FILE).endswith("nfl_store.db"))
        self.assertNotEqual(nfl_store_file().resolve(), Path(paths.SQLITE_STORE_FILE).resolve())

    def test_current_season_rolls_in_march(self):
        january = datetime(2027, 1, 15, tzinfo=ZoneInfo("America/New_York"))
        march = datetime(2027, 3, 1, tzinfo=ZoneInfo("America/New_York"))
        self.assertEqual(ingest.current_nfl_season(january), 2026)
        self.assertEqual(ingest.current_nfl_season(march), 2027)

    def test_ingest_skips_unchanged_source_and_reloads_a_changed_file(self):
        self._seed_sources(include_future_score=False)
        calls = {"n": 0}

        def downloader(url, dest, etag=None):
            calls["n"] += 1
            name = self._name_for_url(url)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes((self.sources / name).read_bytes())
            return {
                "unchanged": False,
                "etag": f'"{name}-v1"',
                "last_modified": "Mon, 01 Dec 2026 00:00:00 GMT",
                "sha256": None,
                "bytes": dest.stat().st_size,
            }

        def head(url):
            name = self._name_for_url(url)
            return {
                "etag": f'"{name}-v1"',
                "last_modified": "Mon, 01 Dec 2026 00:00:00 GMT",
                "bytes": (self.sources / name).stat().st_size,
            }

        first = ingest.ensure_historical_data(
            db_path=self.db,
            seasons=[2024],
            downloader=downloader,
            head=head,
        )
        self.assertEqual(first["counts"]["nfl_games"], 4)
        self.assertEqual(first["counts"]["nfl_player_week"], 2)
        self.assertEqual(first["counts"]["nfl_injuries"], 1)
        # Only skill positions are kept from the weekly roster, under current team codes.
        self.assertEqual(first["counts"]["nfl_rosters"], 2)
        first_calls = calls["n"]
        self.assertGreater(first_calls, 0)

        second = ingest.ensure_historical_data(
            db_path=self.db,
            seasons=[2024],
            downloader=downloader,
            head=head,
        )
        self.assertEqual(calls["n"], first_calls)
        self.assertEqual(
            sorted(second["skipped"]),
            ["injuries_2024", "player_week_2024", "roster_2024", "schedules", "team_week_2024"],
        )

        self._seed_sources(include_future_score=True)

        def head_v2(url):
            name = self._name_for_url(url)
            return {
                "etag": f'"{name}-v2"',
                "last_modified": "Tue, 02 Dec 2026 00:00:00 GMT",
                "bytes": (self.sources / name).stat().st_size,
            }

        def downloader_v2(url, dest, etag=None):
            calls["n"] += 1
            name = self._name_for_url(url)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes((self.sources / name).read_bytes())
            return {
                "unchanged": False,
                "etag": f'"{name}-v2"',
                "last_modified": "Tue, 02 Dec 2026 00:00:00 GMT",
                "sha256": None,
                "bytes": dest.stat().st_size,
            }

        third = ingest.ensure_historical_data(
            db_path=self.db,
            seasons=[2024],
            downloader=downloader_v2,
            head=head_v2,
        )
        self.assertIn("schedules", third["downloaded"])
        conn = store.connect(self.db)
        try:
            game = conn.execute(
                "SELECT home_score, away_score FROM nfl_games WHERE game_id = ?",
                ("2024_02_BUF_MIA",),
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(game["home_score"], 20)
        self.assertEqual(game["away_score"], 17)

    def test_features_ignore_the_game_being_predicted(self):
        games = [
            {
                "game_id": "g1",
                "season": 2024,
                "gameday": "2024-09-08",
                "home_team": "BUF",
                "away_team": "MIA",
                "home_score": 30,
                "away_score": 10,
                "home_rest": 7,
                "away_rest": 7,
            },
            {
                "game_id": "g2",
                "season": 2024,
                "gameday": "2024-09-15",
                "home_team": "MIA",
                "away_team": "BUF",
                "home_score": 40,
                "away_score": 3,
                "home_rest": 7,
                "away_rest": 7,
            },
        ]
        team_weeks = {
            ("g1", "BUF"): {"passing_epa": 5, "rushing_epa": 1},
            ("g1", "MIA"): {"passing_epa": -4, "rushing_epa": -1},
            ("g2", "MIA"): {"passing_epa": 8, "rushing_epa": 2},
            ("g2", "BUF"): {"passing_epa": -6, "rushing_epa": -2},
        }
        rows = features.build_training_rows(games, team_weeks)
        self.assertEqual(len(rows), 1)
        # Before g2, BUF won and MIA lost, so the home side MIA is the weaker team.
        self.assertLess(rows[0]["features"]["win_rate_diff"], 0)
        self.assertEqual(rows[0]["label"], 1)

    def test_older_seasons_receive_less_training_weight(self):
        from nfl.features import season_weight

        self.assertEqual(season_weight(2026, 2026), 1.0)
        self.assertLess(season_weight(2025, 2026), season_weight(2026, 2026))
        self.assertLess(season_weight(2024, 2026), season_weight(2025, 2026))

    def test_backup_quarterback_changes_pregame_features(self):
        games = [
            {
                "game_id": "g1",
                "season": 2025,
                "week": 1,
                "home_team": "BUF",
                "away_team": "MIA",
                "home_score": 24,
                "away_score": 17,
                "home_rest": 7,
                "away_rest": 7,
                "home_qb_id": "qb-allen",
                "away_qb_id": "qb-tua",
                "home_qb_name": "Josh Allen",
                "away_qb_name": "Tua Tagovailoa",
            },
            {
                "game_id": "g1b",
                "season": 2025,
                "week": 1,
                "home_team": "NYJ",
                "away_team": "KC",
                "home_score": 13,
                "away_score": 20,
                "home_rest": 7,
                "away_rest": 7,
                "home_qb_id": "qb-rodgers",
                "away_qb_id": "qb-mahomes",
                "home_qb_name": "Aaron Rodgers",
                "away_qb_name": "Patrick Mahomes",
            },
            {
                "game_id": "g2",
                "season": 2025,
                "week": 2,
                "home_team": "BUF",
                "away_team": "NYJ",
                "home_score": 20,
                "away_score": 10,
                "home_rest": 7,
                "away_rest": 7,
                "home_qb_id": "qb-backup",
                "away_qb_id": "qb-rodgers",
                "home_qb_name": "Backup QB",
                "away_qb_name": "Aaron Rodgers",
            },
        ]
        team_weeks = {
            ("g1", "BUF"): {"passing_epa": 4, "rushing_epa": 1, "def_interceptions": 1, "fumble_recovery_opp": 0},
            ("g1", "MIA"): {"passing_epa": -2, "rushing_epa": 0, "def_interceptions": 0, "fumble_recovery_opp": 1},
            ("g1b", "NYJ"): {"passing_epa": -1, "rushing_epa": 0, "def_interceptions": 0, "fumble_recovery_opp": 0},
            ("g1b", "KC"): {"passing_epa": 3, "rushing_epa": 1, "def_interceptions": 1, "fumble_recovery_opp": 0},
        }
        qb_weeks = {
            ("g1", "BUF"): [{"player_id": "qb-allen", "player_name": "Josh Allen", "attempts": 30, "passing_epa": 5}],
            ("g1", "MIA"): [{"player_id": "qb-tua", "player_name": "Tua", "attempts": 28, "passing_epa": -1}],
            ("g1b", "NYJ"): [{"player_id": "qb-rodgers", "player_name": "Aaron Rodgers", "attempts": 32, "passing_epa": 1}],
            ("g1b", "KC"): [{"player_id": "qb-mahomes", "player_name": "Patrick Mahomes", "attempts": 35, "passing_epa": 4}],
        }
        rows = features.build_training_rows(games, team_weeks, qb_weeks, {})
        self.assertEqual(len(rows), 1)
        # BUF is starting a backup, NYJ is starting its usual quarterback, so
        # the home side's drop from its usual starter is larger.
        self.assertLess(rows[0]["features"]["qb_drop_diff"], 0)
        self.assertLess(rows[0]["features"]["qb_value_diff"], 0)
        self.assertIn("elo_diff", rows[0]["features"])

    def test_simple_model_trains_from_stored_games(self):
        conn = store.connect(self.db)
        try:
            games = []
            team_rows = []
            teams = ["BUF", "MIA", "KC", "NYJ"]
            for week in range(1, 81):
                home = teams[week % 4]
                away = teams[(week + 1) % 4]
                home_score = 24 if week % 3 else 17
                away_score = 17 if week % 3 else 24
                season = 2024 if week <= 40 else 2025
                game_id = f"{season}_{week:02d}_{away}_{home}"
                games.append(
                    {
                        "game_id": game_id,
                        "season": season,
                        "week": week,
                        "game_type": "REG",
                        "gameday": f"{season}-09-01",
                        "home_team": home,
                        "away_team": away,
                        "home_score": home_score,
                        "away_score": away_score,
                        "home_rest": 7,
                        "away_rest": 7,
                        "espn": str(week),
                    }
                )
                for team, opp, epa in ((home, away, 2.0), (away, home, -1.0)):
                    team_rows.append(
                        {
                            "game_id": game_id,
                            "team": team,
                            "season": games[-1]["season"],
                            "week": week,
                            "season_type": "REG",
                            "opponent_team": opp,
                            "passing_epa": epa,
                            "rushing_epa": epa / 2,
                        }
                    )
            store.upsert_games(conn, games)
            store.upsert_team_weeks(conn, team_rows)
            conn.commit()
        finally:
            conn.close()

        trained = model.train_model(db_path=self.db, model_path=self.model_path, holdout_season=2025)
        self.assertEqual(trained["action"], "trained")
        self.assertGreater(trained["metrics"]["test_games"], 0)
        skipped = model.train_model(db_path=self.db, model_path=self.model_path, holdout_season=2025)
        self.assertEqual(skipped["action"], "skipped")
        prediction = model.predict_home_win("BUF", "MIA", db_path=self.db, model_path=self.model_path)
        self.assertGreaterEqual(prediction["prob_home_win"], 0.0)
        self.assertLessEqual(prediction["prob_home_win"], 1.0)

    def _name_for_url(self, url: str) -> str:
        if url.endswith("games.csv"):
            return "games.csv"
        if "stats_team_week_2024" in url:
            return "team_week_2024.csv"
        if "stats_player_week_2024" in url:
            return "player_week_2024.csv"
        if "injuries_2024" in url:
            return "injuries_2024.csv"
        if "roster_weekly_2024" in url:
            return "roster_weekly_2024.csv"
        raise AssertionError(url)

    def _seed_sources(self, *, include_future_score: bool) -> None:
        second_home = 20 if include_future_score else ""
        second_away = 17 if include_future_score else ""
        _write_csv(
            self.sources / "games.csv",
            [
                {
                    "game_id": "2024_01_MIA_BUF",
                    "season": "2024",
                    "week": "1",
                    "game_type": "REG",
                    "gameday": "2024-09-08",
                    "home_team": "BUF",
                    "away_team": "MIA",
                    "home_score": "31",
                    "away_score": "10",
                    "home_rest": "7",
                    "away_rest": "7",
                    "espn": "1",
                    "home_qb_id": "qb-buf",
                    "away_qb_id": "qb-mia",
                    "home_qb_name": "Josh Allen",
                    "away_qb_name": "Tua Tagovailoa",
                },
                {
                    "game_id": "2024_01_NYJ_KC",
                    "season": "2024",
                    "week": "1",
                    "game_type": "REG",
                    "gameday": "2024-09-08",
                    "home_team": "KC",
                    "away_team": "NYJ",
                    "home_score": "27",
                    "away_score": "20",
                    "home_rest": "7",
                    "away_rest": "7",
                    "espn": "2",
                    "home_qb_id": "qb-kc",
                    "away_qb_id": "qb-nyj",
                    "home_qb_name": "Patrick Mahomes",
                    "away_qb_name": "Aaron Rodgers",
                },
                {
                    "game_id": "2024_02_BUF_MIA",
                    "season": "2024",
                    "week": "2",
                    "game_type": "REG",
                    "gameday": "2024-09-15",
                    "home_team": "MIA",
                    "away_team": "BUF",
                    "home_score": str(second_home),
                    "away_score": str(second_away),
                    "home_rest": "7",
                    "away_rest": "7",
                    "espn": "3",
                    "home_qb_id": "qb-mia",
                    "away_qb_id": "qb-buf",
                    "home_qb_name": "Tua Tagovailoa",
                    "away_qb_name": "Josh Allen",
                },
                {
                    "game_id": "2024_02_KC_NYJ",
                    "season": "2024",
                    "week": "2",
                    "game_type": "REG",
                    "gameday": "2024-09-15",
                    "home_team": "NYJ",
                    "away_team": "KC",
                    "home_score": "13",
                    "away_score": "23",
                    "home_rest": "7",
                    "away_rest": "7",
                    "espn": "4",
                    "home_qb_id": "qb-nyj",
                    "away_qb_id": "qb-kc",
                    "home_qb_name": "Aaron Rodgers",
                    "away_qb_name": "Patrick Mahomes",
                },
            ],
        )
        _write_csv(
            self.sources / "team_week_2024.csv",
            [
                {
                    "season": "2024",
                    "week": "1",
                    "team": "BUF",
                    "season_type": "REG",
                    "game_id": "2024_01_MIA_BUF",
                    "opponent_team": "MIA",
                    "passing_epa": "4.2",
                    "rushing_epa": "1.1",
                },
                {
                    "season": "2024",
                    "week": "1",
                    "team": "MIA",
                    "season_type": "REG",
                    "game_id": "2024_01_MIA_BUF",
                    "opponent_team": "BUF",
                    "passing_epa": "-3.0",
                    "rushing_epa": "-0.4",
                },
            ],
        )
        _write_csv(
            self.sources / "injuries_2024.csv",
            [
                {
                    "season": "2024",
                    "week": "2",
                    "team": "BUF",
                    "gsis_id": "00-0034857",
                    "full_name": "Josh Allen",
                    "position": "QB",
                    "report_status": "Questionable",
                    "practice_status": "Limited Participation in Practice",
                }
            ],
        )
        _write_csv(
            self.sources / "roster_weekly_2024.csv",
            [
                {"season": "2024", "week": "2", "team": "BUF", "position": "QB", "gsis_id": "00-0034857", "status": "ACT", "full_name": "Josh Allen"},
                {"season": "2024", "week": "2", "team": "OAK", "position": "WR", "gsis_id": "wr-1", "status": "RES", "full_name": "Old Code WR"},
                {"season": "2024", "week": "2", "team": "BUF", "position": "LB", "gsis_id": "lb-1", "status": "ACT", "full_name": "Not Skill"},
            ],
        )
        _write_csv(
            self.sources / "player_week_2024.csv",
            [
                {
                    "player_id": "00-0034857",
                    "player_name": "J.Allen",
                    "player_display_name": "Josh Allen",
                    "position": "QB",
                    "season": "2024",
                    "week": "1",
                    "season_type": "REG",
                    "game_id": "2024_01_MIA_BUF",
                    "team": "BUF",
                    "passing_yards": "250",
                    "passing_tds": "2",
                },
                {
                    "player_id": "00-0036971",
                    "player_name": "T.Tagovailoa",
                    "player_display_name": "Tua Tagovailoa",
                    "position": "QB",
                    "season": "2024",
                    "week": "1",
                    "season_type": "REG",
                    "game_id": "2024_01_MIA_BUF",
                    "team": "MIA",
                    "passing_yards": "180",
                    "passing_tds": "1",
                },
            ],
        )


if __name__ == "__main__":
    unittest.main()
