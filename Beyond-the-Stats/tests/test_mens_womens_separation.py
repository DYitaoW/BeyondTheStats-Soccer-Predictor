"""Men's and women's football never mix: aliases, form, head-to-head, stored cup odds.

The WSL alias table ("Arsenal" -> "Arsenal Women") used to win over the
Premier League entries in every flattened alias map, so the men's europe
pipeline stored Arsenal, Man City, Liverpool, ... under women's names, and a
WSL result ("Chelsea" in past_games) showed up in the men's Chelsea form.
UEFA cup results (ESPN backfill without odds) were stored without the model's
prediction. All stores here are temporary.
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for p in (ROOT, ROOT / "Website", ROOT / "shared"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from shared import gender, sqlite_store  # noqa: E402
from shared import team_mapping_groups as tmg  # noqa: E402

MAPPING = {
    "England/Premier League": {"Arsenal": "Arsenal", "Manchester City": "Man City", "Man City": "Man City"},
    "England/Championship": {"Birmingham City": "Birmingham"},
    "England/FA Cup": {"Arsenal": "Arsenal"},
    "England/Women's Super League": {
        "Arsenal": "Arsenal Women", "Man City": "Manchester City Women",
        "Birmingham City": "Birmingham City Women", "London City Lionesses": "London City Lionesses",
    },
    "United States/MLS": {"Orlando City": "Orlando City"},
    "United States/NWSL": {"Orlando": "Orlando Pride"},
    "Europe/Champions League": {"Arsenal": "Arsenal"},
}


def _no_archive_migration(test):
    """A fresh temp store would import the JSON archives; keep it empty."""
    for name in ("migrate_json_archives", "migrate_national_training_archive"):
        patcher = mock.patch.object(sqlite_store, name, return_value={"skipped": True})
        patcher.start()
        test.addCleanup(patcher.stop)


class GenderTests(unittest.TestCase):
    def test_competitions_and_names(self):
        for comp in ("England/Women's Super League", "England/WSL", "United States/NWSL", "Europe/UWCL"):
            self.assertTrue(gender.is_womens_competition(comp), comp)
        for comp in ("England/Premier League", "Europe/Champions League", "United States/MLS", ""):
            self.assertFalse(gender.is_womens_competition(comp), comp)
        self.assertTrue(gender.is_womens_query("Arsenal Women"))
        self.assertTrue(gender.is_womens_query("Arsenal", "England/WSL"))
        self.assertFalse(gender.is_womens_query("Arsenal", "England/Premier League"))


class AliasMapTests(unittest.TestCase):
    def test_flat_maps_are_one_side_only(self):
        mens = tmg.flatten_mapping(MAPPING)
        self.assertEqual((mens["arsenal"], mens["man city"], mens["birmingham city"]), ("Arsenal", "Man City", "Birmingham"))
        self.assertNotIn("london city lionesses", mens)
        self.assertNotIn("orlando", mens)
        self.assertFalse([v for v in mens.values() if gender.has_womens_team_marker(v)])
        womens = tmg.flatten_mapping(MAPPING, womens=True)
        self.assertEqual((womens["arsenal"], womens["orlando"]), ("Arsenal Women", "Orlando Pride"))
        self.assertNotIn("orlando city", womens)

    def test_load_name_mapping_flat_from_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "team_name_mapping_master.json"
            path.write_text(json.dumps(MAPPING))
            self.assertEqual(tmg.load_name_mapping_flat(str(path))["arsenal"], "Arsenal")
            self.assertEqual(tmg.load_name_mapping_flat(str(path), womens=True)["arsenal"], "Arsenal Women")

    def test_lookup_never_crosses_sides(self):
        pl = tmg.mapping_lookup_competitions("England/Premier League", MAPPING)
        self.assertNotIn("England/Women's Super League", pl)
        self.assertIn("England/Championship", pl)
        wsl = tmg.mapping_lookup_competitions("England/Women's Super League", MAPPING)
        self.assertEqual(wsl, ["England/Women's Super League"])
        cl = tmg.mapping_lookup_competitions("Europe/Champions League", MAPPING)
        self.assertNotIn("England/Women's Super League", cl)
        self.assertNotIn("United States/NWSL", cl)
        # A women's-only name is not found from a men's competition.
        self.assertEqual(tmg.lookup_mapped_name("London City Lionesses", "England/Premier League", MAPPING)[0], "")
        self.assertEqual(tmg.lookup_mapped_name("Arsenal", "England/Premier League", MAPPING)[0], "Arsenal")
        self.assertEqual(tmg.lookup_mapped_name("Arsenal", "England/Women's Super League", MAPPING)[0], "Arsenal Women")

    def test_learned_aliases_stay_on_their_side(self):
        mapping = json.loads(json.dumps(MAPPING))
        tmg.store_team_mapping(mapping, "England/Women's Super League", "Chelsea FC Women", "Chelsea Women")
        self.assertNotIn("Chelsea FC Women", mapping["England/Premier League"])
        tmg.store_team_mapping(mapping, "England/Premier League", "Chelsea FC", "Chelsea", propagate_international=True)
        self.assertIn("Chelsea FC", mapping["England/Championship"])
        self.assertIn("Chelsea FC", mapping["Europe/Champions League"])
        self.assertNotIn("Chelsea FC", mapping["England/Women's Super League"])


class FormSeparationTests(unittest.TestCase):
    def setUp(self):
        _no_archive_migration(self)

    def test_last5_index_files_womens_results_under_womens_names(self):
        import predictions as preds

        self.assertEqual(preds._form_index_keys("Chelsea", "Chelsea", "England/Premier League"), {"Chelsea"})
        # Women's rows only reach the women's index, so bare spellings are kept there.
        self.assertEqual(
            preds._form_index_keys("Chelsea", "Chelsea Women", "England/Women's Super League"),
            {"Chelsea", "Chelsea Women"},
        )
        self.assertEqual(preds._form_index_keys("Orlando", "Orlando Pride", "United States/NWSL"),
                         {"Orlando", "Orlando Pride", "Orlando Women", "Orlando Pride Women"})

    def test_overlay_uses_one_side_per_index(self):
        import predictions as preds
        from collections import defaultdict

        rows = [
            {"competition": "England/Premier League", "match_date": "2026-12-20", "home_team": "Chelsea",
             "away_team": "Aston Villa", "actual_home_goals": 0, "actual_away_goals": 2},
            {"competition": "England/Women's Super League", "match_date": "2026-12-19", "home_team": "Chelsea",
             "away_team": "Brighton", "actual_home_goals": 1, "actual_away_goals": 2},
        ]
        with mock.patch.object(sqlite_store, "load_past_games", return_value=rows):
            mens, womens = defaultdict(list), defaultdict(list)
            preds._overlay_recent_settled_results(mens, womens=False)
            preds._overlay_recent_settled_results(womens, womens=True)
        self.assertEqual([m["opponent"] for m in mens["Chelsea"]], ["Aston Villa"])
        self.assertNotIn("Chelsea Women", mens)
        self.assertEqual([m["opponent"] for m in womens["Chelsea Women"]], ["Brighton Women"])
        self.assertEqual([m["opponent"] for m in womens["Chelsea"]], ["Brighton Women"])
        self.assertNotIn("Aston Villa", womens)

    def _store(self, tmp):
        db = Path(tmp) / "s.db"
        rows = [
            {"competition": "England/Premier League", "match_date": "2026-12-20", "home_team": "Chelsea",
             "away_team": "Aston Villa", "actual_home_goals": 0, "actual_away_goals": 2, "actual_result": "A"},
            {"competition": "England/Women's Super League", "match_date": "2026-12-19", "home_team": "Chelsea",
             "away_team": "Brighton", "actual_home_goals": 1, "actual_away_goals": 2, "actual_result": "A",
             "canonical_home_team": "Chelsea Women", "canonical_away_team": "Brighton Women"},
            {"competition": "United States/NWSL", "match_date": "2026-11-01", "home_team": "Orlando Pride",
             "away_team": "Bay FC", "actual_home_goals": 1, "actual_away_goals": 0, "actual_result": "H"},
        ]
        sqlite_store.upsert_past_games(rows, db_path=db)
        return db

    def test_recent_matches_keep_one_side(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(sqlite_store, "_latest_completed_date_iso", return_value="2026-12-25"):
            db = self._store(tmp)
            mens = sqlite_store.load_team_recent_matches("Chelsea", db_path=db)
            self.assertEqual([m["competition"] for m in mens], ["England/Premier League"])
            womens = sqlite_store.load_team_recent_matches("Chelsea", db_path=db, competition="England/WSL")
            self.assertEqual([m["competition"] for m in womens], ["England/Women's Super League"])
            nwsl = sqlite_store.load_team_recent_matches("Orlando Pride", db_path=db)
            self.assertEqual(len(nwsl), 1)  # no men's rows: the women's club still gets its form

    def test_comprehensive_form_keeps_one_side(self):
        import match_analytics as ma

        history = {"Chelsea": [
            {"date": "2026-12-20", "competition": "England/Premier League", "opponent": "Aston Villa"},
            {"date": "2026-12-19", "competition": "England/Women's Super League", "opponent": "Brighton"},
        ]}
        with mock.patch.object(ma, "_load_unified_match_history", return_value=history), \
                mock.patch.object(ma, "_team_id", return_value=""), \
                mock.patch.object(ma, "canonical_team_name", side_effect=lambda n, c="": n):
            mens = ma.get_team_comprehensive_form("Chelsea", competition="England/Premier League")
            womens = ma.get_team_comprehensive_form("Chelsea", competition="England/Women's Super League")
        self.assertEqual([m["competition"] for m in mens], ["England/Premier League"])
        self.assertEqual([m["competition"] for m in womens], ["England/Women's Super League"])


class CupPredictionStorageTests(unittest.TestCase):
    PRED = {"competition": "Europe/Champions League", "match_date": "2026-12-09", "match_date_iso": "2026-12-09",
            "home_team": "Dortmund", "away_team": "Inter", "match_id": "401915368", "status": "upcoming",
            "prob_home": 40.724, "prob_draw": 28.75, "prob_away": 30.526, "prob_home_text": "40.7",
            "predicted_result": "H", "has_prediction": True, "schedule_only": False}
    RESULT = {"competition": "Europe/Champions League", "match_date": "2026-12-09", "home_team": "Dortmund",
              "away_team": "Inter", "actual_home_goals": 2, "actual_away_goals": 1, "actual_result": "H",
              "prob_home": None, "prob_draw": None, "prob_away": None, "predicted_result": "",
              "schedule_only": "0", "round": "league-phase"}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "s.db"
        _no_archive_migration(self)
        patcher = mock.patch.object(sqlite_store, "_resolve_canonical_team", side_effect=lambda t, c="": t)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def stored(self):
        rows = sqlite_store.load_past_games(db_path=self.db)
        self.assertEqual(len(rows), 1)
        return rows[0]

    def test_result_only_row_gets_the_stored_prediction(self):
        sqlite_store.upsert_upcoming_games([self.PRED], source="cups", db_path=self.db)
        sqlite_store.upsert_past_games([dict(self.RESULT)], db_path=self.db)
        row = self.stored()
        self.assertAlmostEqual(row["prob_home"], 40.724)
        self.assertEqual((row["predicted_result"], row["is_correct"], row["has_prediction"]), ("H", "1", True))
        self.assertEqual(row["prematch_prediction"]["match_id"], "401915368")
        self.assertEqual(row["actual_result"], "H")

    def test_result_only_rewrite_keeps_an_existing_prediction(self):
        sqlite_store.upsert_upcoming_games([self.PRED], source="cups", db_path=self.db)
        sqlite_store.upsert_past_games([dict(self.RESULT)], db_path=self.db)
        with sqlite_store._open_ready(self.db) as conn:
            conn.execute("DELETE FROM upcoming_games")
            conn.commit()
        sqlite_store.upsert_past_games([dict(self.RESULT)], db_path=self.db)
        self.assertAlmostEqual(self.stored()["prob_home"], 40.724)

    def test_other_competition_prediction_is_not_used(self):
        other = dict(self.PRED, competition="Europe/Europa League")
        sqlite_store.upsert_upcoming_games([other], source="cups", db_path=self.db)
        sqlite_store.upsert_past_games([dict(self.RESULT)], db_path=self.db)
        self.assertIsNone(self.stored()["prob_home"])

    def test_backfill_attaches_to_existing_rows(self):
        sqlite_store.upsert_past_games([dict(self.RESULT)], db_path=self.db)
        self.assertIsNone(self.stored()["prob_home"])
        sqlite_store.upsert_upcoming_games([self.PRED], source="cups", db_path=self.db)
        out = sqlite_store.backfill_past_game_predictions(db_path=self.db)
        self.assertEqual(out, {"checked": 1, "attached": 1})
        self.assertAlmostEqual(self.stored()["prob_home"], 40.724)


class WebsiteModeTests(unittest.TestCase):
    """Women's teams always use the women's mode; mixed pairs are refused."""

    def setUp(self):
        import predictions as preds

        self.preds = preds
        roster = {"chelsea women", "orlando pride", "london city lionesses"}
        mens = {"chelsea", "orlando city", "arsenal"}
        p1 = mock.patch.object(preds, "womens_team_names", return_value=roster)
        p2 = mock.patch.object(preds, "has_mens_team", side_effect=lambda n: str(n).strip().lower() in mens)
        p1.start(); p2.start()
        self.addCleanup(p1.stop); self.addCleanup(p2.stop)

    def test_detection(self):
        p = self.preds
        self.assertTrue(p.is_womens_team("Chelsea Women"))
        self.assertTrue(p.is_womens_team("Orlando Pride"))          # NWSL: no marker
        self.assertTrue(p.is_womens_team("London City Lionesses"))
        self.assertTrue(p.is_womens_team("Chelsea", "England/Women's Super League"))
        self.assertFalse(p.is_womens_team("Chelsea"))
        self.assertFalse(p.is_womens_team("Orlando City"))

    def test_mode_resolution(self):
        p = self.preds
        self.assertEqual(p.resolve_prediction_mode("global", "Orlando Pride"), "womens")
        self.assertEqual(p.resolve_prediction_mode("mls", "Chelsea Women", "Orlando Pride"), "womens")
        self.assertEqual(p.resolve_prediction_mode("womens", "Arsenal"), "global")
        self.assertEqual(p.resolve_prediction_mode("bogus", "Arsenal"), "global")
        self.assertIs(p.pm_for_mode("womens"), p.pm_womens)
        self.assertEqual(p.pm_womens.REGION, "womens")

    def test_mixed_pairs_are_refused(self):
        from routes.predictions import _mixes_mens_and_womens

        self.assertTrue(_mixes_mens_and_womens("Arsenal", "Chelsea Women"))
        self.assertTrue(_mixes_mens_and_womens("Orlando Pride", "Orlando City"))
        self.assertFalse(_mixes_mens_and_womens("Arsenal", "Chelsea"))
        self.assertFalse(_mixes_mens_and_womens("Orlando Pride", "Chelsea Women"))


class WomensModelNeverBorrowsMensDataTests(unittest.TestCase):
    def test_womens_region_has_no_shared_fallback(self):
        import predictions as preds

        pmw, pmg = preds.pm_womens, preds.pm_global
        self.assertFalse(pmw._SHARED_FALLBACK_ALLOWED)
        self.assertTrue(pmg._SHARED_FALLBACK_ALLOWED)
        with tempfile.TemporaryDirectory() as tmp:
            empty = str(Path(tmp) / "Processed_Data")
            self.assertEqual(pmw.resolve_processed_dir(empty), empty)
            self.assertEqual(pmw.resolve_team_data_dir(tmp), tmp)
            missing = str(Path(tmp) / "model_cache.pkl")
            self.assertEqual(pmw.resolve_model_cache_path(missing), missing)


if __name__ == "__main__":
    unittest.main()
