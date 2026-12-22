#!/usr/bin/env python3
"""SQLite store for past games + live-score history."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


class SqliteStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "bts_store.db"
        self.past_json = Path(self.tmp.name) / "past_games.json"
        self.live_json = Path(self.tmp.name) / "live_score_history.json"
        self.journal = Path(self.tmp.name) / "past_games_journal.jsonl"
        self.national_csv = Path(self.tmp.name) / "national_team_recent_matches_raw.csv"

        from shared import sqlite_store as store

        self.store = store
        self._path_patches = [
            mock.patch.object(store, "_default_db_path", return_value=self.db),
            mock.patch.object(store, "_past_games_json", return_value=self.past_json),
            mock.patch.object(store, "_past_games_journal", return_value=self.journal),
            mock.patch.object(store, "_live_history_json", return_value=self.live_json),
            mock.patch.object(store, "_national_raw_matches_csv", return_value=self.national_csv),
            mock.patch.dict(os.environ, {"BTS_SQLITE_STORE_PATH": str(self.db)}),
        ]
        for patch in self._path_patches:
            patch.start()
            self.addCleanup(patch.stop)

    def test_upsert_and_load_past_games(self):
        rows = [
            {
                "prediction_key": "pk-1",
                "match_date": "2026-09-18",
                "competition": "England/Premier League",
                "home_team": "Arsenal",
                "away_team": "Chelsea",
                "actual_result": "H",
            },
            {
                "prediction_key": "pk-1",
                "match_date": "2026-09-18",
                "competition": "England/Premier League",
                "home_team": "Arsenal",
                "away_team": "Chelsea",
                "actual_result": "H",
                "actual_home_goals": 2,
                "actual_away_goals": 0,
            },
        ]
        result = self.store.upsert_past_games(rows)
        self.assertEqual(result["upserted"], 2)
        loaded = self.store.load_past_games()
        self.assertEqual(len(loaded), 1)
        self.assertEqual(loaded[0]["actual_home_goals"], 2)
        filtered = self.store.load_past_games(competition_substr="premier")
        self.assertEqual(len(filtered), 1)
        none = self.store.load_past_games(competition_substr="Serie A")
        self.assertEqual(none, [])

    def test_upsert_and_load_live_history(self):
        rows = [
            {
                "match_id": "espn-1",
                "kickoff_utc": "2026-09-18T19:00:00Z",
                "competition": "USA/Major League Soccer",
                "home_team": "Inter Miami",
                "away_team": "Atlanta United",
                "home_score": 1,
                "away_score": 0,
            }
        ]
        result = self.store.upsert_live_score_history(rows)
        self.assertEqual(result["upserted"], 1)
        loaded = self.store.load_live_score_history(competition_substr="Major League")
        self.assertEqual(len(loaded), 1)
        self.assertEqual(loaded[0]["match_id"], "espn-1")

    def test_migrate_from_json(self):
        self.past_json.write_text(
            json.dumps(
                [
                    {
                        "prediction_key": "old",
                        "match_date": "2020-01-01",
                        "competition": "Spain/La Liga",
                        "home_team": "Barcelona",
                        "away_team": "Sevilla",
                        "actual_result": "D",
                    }
                ]
            ),
            encoding="utf-8",
        )
        self.live_json.write_text(
            json.dumps(
                [
                    {
                        "match_id": "legacy-1",
                        "kickoff_utc": "2026-01-01T12:00:00Z",
                        "competition": "Germany/Bundesliga",
                        "home_team": "Bayern Munich",
                        "away_team": "Dortmund",
                    }
                ]
            ),
            encoding="utf-8",
        )
        migrated = self.store.migrate_json_archives(force=True)
        self.assertGreaterEqual(migrated["past_games"], 1)
        self.assertGreaterEqual(migrated["live_score_history"], 1)
        self.assertEqual(self.store.count_rows("past_games"), 1)
        self.assertEqual(self.store.count_rows("live_score_history"), 1)
        # Second migrate is a no-op unless forced.
        again = self.store.migrate_json_archives()
        self.assertTrue(again["skipped"])

    def test_json_prune_does_not_erase_sqlite(self):
        # Simulate long-term SQLite retention while JSON keeps a shorter window.
        self.store.upsert_live_score_history(
            [
                {
                    "match_id": "old-match",
                    "kickoff_utc": "2020-01-01T12:00:00Z",
                    "competition": "England/Premier League",
                    "home_team": "Arsenal",
                    "away_team": "Chelsea",
                },
                {
                    "match_id": "new-match",
                    "kickoff_utc": "2026-09-18T12:00:00Z",
                    "competition": "England/Premier League",
                    "home_team": "Liverpool",
                    "away_team": "Everton",
                },
            ]
        )
        # A later partial upsert (the JSON file may already be pruned) must not
        # delete older SQLite rows. Production writes through this function.
        self.store.upsert_live_score_history(
            [
                {
                    "match_id": "new-match",
                    "kickoff_utc": "2026-09-18T12:00:00Z",
                    "competition": "England/Premier League",
                    "home_team": "Liverpool",
                    "away_team": "Everton",
                }
            ]
        )
        ids = {r["match_id"] for r in self.store.load_live_score_history()}
        self.assertIn("old-match", ids)
        self.assertIn("new-match", ids)

    def test_live_history_away_index_created_once(self):
        self.store.ensure_store(self.db)
        import sqlite3

        conn = sqlite3.connect(self.db)
        try:
            names = [
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'index' AND name = ?",
                    ("idx_live_hist_away",),
                )
            ]
        finally:
            conn.close()
        self.assertEqual(names, ["idx_live_hist_away"])
        source = Path(self.store.__file__).read_text(encoding="utf-8")
        self.assertEqual(source.count("idx_live_hist_away"), 1)

    def test_removed_store_helpers_stay_gone(self):
        for name in (
            "sync_upcoming_predictions_from_csvs",
            "replace_live_score_history_snapshot",
            "migrate_squad_values_from_json",
        ):
            self.assertFalse(hasattr(self.store, name), name)

    def test_upsert_upcoming_and_settled_to_past(self):
        # Production upcoming sync calls upsert_upcoming_games after shaping
        # CSV rows. Settled rows must also land in past_games.
        result = self.store.upsert_upcoming_games(
            [
                {
                    "prediction_key": "up-1",
                    "match_date": "2026-09-21",
                    "competition": "England/Premier League",
                    "home_team": "Arsenal",
                    "away_team": "Chelsea",
                    "predicted_result": "H",
                    "actual_result": "",
                },
                {
                    "prediction_key": "up-2",
                    "match_date": "2026-09-18",
                    "competition": "England/Premier League",
                    "home_team": "Liverpool",
                    "away_team": "Everton",
                    "predicted_result": "D",
                    "actual_result": "D",
                    "actual_home_goals": 1,
                    "actual_away_goals": 1,
                },
            ],
            source="global",
            db_path=self.db,
        )
        self.assertEqual(result["upserted"], 2)
        upcoming = self.store.load_upcoming_games(status="upcoming")
        settled = self.store.load_upcoming_games(status="settled")
        self.assertEqual(len(upcoming), 1)
        self.assertEqual(len(settled), 1)
        past = self.store.load_past_games()
        self.assertEqual({r.get("prediction_key") for r in past}, {"up-2"})
        info = self.store.store_info(self.db)
        self.assertTrue(info["never_deletes"])
        self.assertEqual(info["tables"]["upcoming_games"], 2)

    def test_live_history_keeps_full_stats_on_update(self):
        self.store.upsert_live_score_history(
            [
                {
                    "match_id": "stats-1",
                    "kickoff_utc": "2026-09-18T19:00:00Z",
                    "competition": "USA/Major League Soccer",
                    "home_team": "Inter Miami",
                    "away_team": "Atlanta United",
                    "home_score": 2,
                    "away_score": 1,
                    "status": "post",
                }
            ]
        )
        self.store.upsert_live_score_history(
            [
                {
                    "match_id": "stats-1",
                    "kickoff_utc": "2026-09-18T19:00:00Z",
                    "competition": "USA/Major League Soccer",
                    "home_team": "Inter Miami",
                    "away_team": "Atlanta United",
                    "home_score": 2,
                    "away_score": 1,
                    "status": "post",
                    "lineups": {"home": ["A"], "away": ["B"]},
                    "boxscore_stats": {"possession": {"home": 55, "away": 45}},
                    "key_events": [{"type": "goal", "team": "home"}],
                    "game_info": {"venue": "Chase Stadium"},
                    "home_stats": {"shots": 12},
                    "away_stats": {"shots": 8},
                }
            ]
        )
        loaded = self.store.load_live_score_history()
        self.assertEqual(len(loaded), 1)
        game = loaded[0]
        for key in (
            "lineups",
            "boxscore_stats",
            "key_events",
            "game_info",
            "home_stats",
            "away_stats",
            "home_score",
            "away_score",
            "status",
            "competition",
            "match_id",
        ):
            self.assertIn(key, game)
        self.assertEqual(game["home_score"], 2)
        self.assertEqual(game["lineups"]["home"], ["A"])

    def test_past_games_roundtrip_keeps_api_fields(self):
        api_row = {
            "prediction_key": "pk-api",
            "match_date": "2026-09-18",
            "match_date_iso": "2026-09-18",
            "match_datetime_utc": "2026-09-18T19:00:00Z",
            "match_datetime_et": "2026-09-18T15:00:00-0400",
            "weekday": "Friday",
            "date_label": "September 18, 2026",
            "time_label": "3:00 PM ET",
            "competition": "England/Premier League",
            "home_team": "Arsenal",
            "away_team": "Chelsea",
            "predicted_result": "H",
            "winner_label": "Pred: Arsenal",
            "prob_home": 48.5,
            "prob_draw": 26.0,
            "prob_away": 25.5,
            "prob_home_text": "48.5%",
            "prob_draw_text": "26.0%",
            "prob_away_text": "25.5%",
            "pred_home_goals": 2,
            "pred_away_goals": 1,
            "has_prediction": True,
            "prediction_quality": "prediction",
            "correct_score_dist": {"1-0": 0.12},
            "double_chance": {"1X": 0.74},
            "last_5_home": [{"opp": "Fulham", "result": "W"}],
            "last_5_away": [{"opp": "Brighton", "result": "D"}],
            "home_attack_rating": 1.1,
            "away_defence_rating": 0.9,
            "actual_result": "H",
            "actual_home_goals": 2,
            "actual_away_goals": 0,
            "is_correct": "1",
            "source": "global",
        }
        self.store.upsert_upcoming_games([api_row], source="global")
        self.store.upsert_past_games([api_row])
        loaded = self.store.load_past_games()
        self.assertEqual(len(loaded), 1)
        got = loaded[0]
        for key, value in api_row.items():
            self.assertEqual(got.get(key), value, msg=f"mismatch on {key}")
        upcoming = self.store.load_upcoming_games(status="settled")
        self.assertEqual(len(upcoming), 1)
        self.assertEqual(upcoming[0].get("prob_home_text"), "48.5%")

    def test_store_is_on_disk_not_memory(self):
        self.store.upsert_past_games(
            [
                {
                    "prediction_key": "disk-1",
                    "match_date": "2026-09-18",
                    "competition": "England/Premier League",
                    "home_team": "Arsenal",
                    "away_team": "Chelsea",
                    "actual_result": "H",
                }
            ]
        )
        self.assertTrue(self.db.is_file())
        self.assertGreater(self.db.stat().st_size, 0)
        info = self.store.store_info(self.db)
        self.assertTrue(info["on_disk"])
        self.assertTrue(info["persists_across_reboot"])
        self.assertNotEqual(str(self.db), ":memory:")
        # Re-open from path alone — data must still be there (disk, not RAM).
        loaded = self.store.load_past_games(db_path=self.db)
        self.assertEqual(len(loaded), 1)

    def test_refuses_memory_database(self):
        with mock.patch.dict(os.environ, {"BTS_SQLITE_STORE_PATH": ":memory:"}):
            with self.assertRaises(ValueError):
                self.store._db_path()


class PastGamesSqliteWriterTests(unittest.TestCase):
    def test_save_completed_dual_writes_sqlite(self):
        sys.path.insert(0, str(ROOT / "pipelines" / "europe" / "files"))
        import importlib

        import Update_Live_Prediction_Results as live
        import pandas as pd

        importlib.reload(live)
        with tempfile.TemporaryDirectory() as tmp:
            past = Path(tmp) / "past_games.json"
            journal = Path(tmp) / "past_games_journal.jsonl"
            backup = Path(tmp) / "past_games.prev.json"
            db = Path(tmp) / "bts_store.db"
            frame = pd.DataFrame(
                [
                    {
                        "prediction_key": "sqlite-key",
                        "match_date": "2026-09-18",
                        "competition": "England/Premier League",
                        "home_team": "Liverpool",
                        "away_team": "Everton",
                        "actual_result": "D",
                        "actual_home_goals": 1,
                        "actual_away_goals": 1,
                    }
                ]
            )
            with mock.patch.dict(
                os.environ,
                {
                    "BTS_PAST_GAMES_RETENTION_DAYS": "0",
                    "BTS_SQLITE_STORE_PATH": str(db),
                },
            ):
                with mock.patch.object(live, "PAST_GAMES_FILE", str(past)), mock.patch.object(
                    live, "PAST_GAMES_JOURNAL_FILE", str(journal)
                ), mock.patch.object(live, "PAST_GAMES_BACKUP_FILE", str(backup)):
                    added = live.save_completed_rows_to_past_games(frame)

            self.assertGreaterEqual(added, 1)
            from shared import sqlite_store as store

            with mock.patch.dict(os.environ, {"BTS_SQLITE_STORE_PATH": str(db)}):
                loaded = store.load_past_games()
            keys = {str(r.get("prediction_key")) for r in loaded}
            self.assertIn("sqlite-key", keys)


class PathsSqliteConstantTests(unittest.TestCase):
    def test_sqlite_path_under_output_status(self):
        from shared import paths as paths_mod

        self.assertTrue(
            str(paths_mod.SQLITE_STORE_FILE).startswith(str(paths_mod.OUTPUT_STATUS_DIR))
        )
        self.assertEqual(paths_mod.PAST_GAMES_DB_FILE, paths_mod.SQLITE_STORE_FILE)
        self.assertEqual(paths_mod.LIVE_SCORE_HISTORY_DB_FILE, paths_mod.SQLITE_STORE_FILE)


class SqliteSchemaAndNationalMigrateTests(unittest.TestCase):
    def test_ensure_store_creates_all_tables(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "bts_store.db"
            national = Path(tmp) / "national_team_recent_matches_raw.csv"
            national.write_text(
                "match_id,match_date,match_datetime_utc,competition,home_team,away_team,FTHG,FTAG,FTR\n"
                "n1,2025-11-01,2025-11-01T18:00:00+00:00,International/Friendly,Brazil,Argentina,1,0,H\n",
                encoding="utf-8",
            )
            from shared import sqlite_store as store

            with mock.patch.object(store, "_default_db_path", return_value=db), mock.patch.object(
                store, "_past_games_json", return_value=Path(tmp) / "past.json"
            ), mock.patch.object(
                store, "_past_games_journal", return_value=Path(tmp) / "journal.jsonl"
            ), mock.patch.object(
                store, "_live_history_json", return_value=Path(tmp) / "live.json"
            ), mock.patch.object(
                store, "_national_raw_matches_csv", return_value=national
            ), mock.patch.dict(os.environ, {"BTS_SQLITE_STORE_PATH": str(db)}):
                path = store.ensure_store()
                self.assertEqual(path, db.resolve())
                info = store.store_info()
                self.assertEqual(
                    set(info["tables"]),
                    {"past_games", "live_score_history", "upcoming_games", "squad_values", "notification_subscriptions", "team_points_adjustments"},
                )
                self.assertEqual(info["schema_version"], store._SCHEMA_VERSION)
                past = store.load_past_games()
                self.assertEqual(len(past), 1)
                self.assertEqual(past[0].get("archive_source"), "national_training")
                self.assertEqual(past[0].get("home_team"), "Brazil")
                # Second ensure_store should not wipe / re-duplicate.
                store.ensure_store()
                self.assertEqual(len(store.load_past_games()), 1)
                # All three write paths must succeed against the same schema.
                store.upsert_upcoming_games(
                    [
                        {
                            "prediction_key": "u1",
                            "match_date": "2026-09-22",
                            "competition": "International/Friendly",
                            "home_team": "Spain",
                            "away_team": "France",
                            "prob_home": 0.4,
                        }
                    ],
                    source="national",
                )
                store.upsert_live_score_history(
                    [
                        {
                            "match_id": "live-1",
                            "kickoff_utc": "2026-09-18T19:00:00Z",
                            "competition": "International/Friendly",
                            "home_team": "Spain",
                            "away_team": "France",
                            "home_score": 2,
                            "away_score": 1,
                        }
                    ]
                )
                info2 = store.store_info()
                self.assertEqual(info2["tables"]["upcoming_games"], 1)
                self.assertEqual(info2["tables"]["live_score_history"], 1)
                self.assertGreaterEqual(info2["tables"]["past_games"], 1)


if __name__ == "__main__":
    unittest.main()
