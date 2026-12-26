"""``/api/accuracy`` payload (iOS Prediction Accuracy contract), dedupe and grading.

Never touches the production store: record loading, pending counts, base
rates and snapshot history are patched.
"""
from __future__ import annotations

import math
import sys
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

APP = Path(__file__).resolve().parents[1]
for p in (str(APP), str(APP / "Website")):
    if p not in sys.path:
        sys.path.insert(0, p)

import accuracy_metrics as am  # noqa: E402

TODAY = date(2026, 12, 25)


def row(comp, day, home, away, hg, ag, probs, **extra):
    r = {"competition": comp, "match_date_iso": day, "home_team": home, "away_team": away,
         "actual_home_goals": hg, "actual_away_goals": ag,
         "actual_result": "H" if hg > ag else ("A" if ag > hg else "D"),
         "prob_home": probs[0], "prob_draw": probs[1], "prob_away": probs[2],
         "match_datetime_utc": f"{day}T15:00:00+00:00"}
    r.update(extra)
    return r


def rec(comp, day, probs, result, locked=True, home="A", away="B"):
    return {"competition": comp, "date": day, "kickoff": f"{day}T15:00:00+00:00", "home": home, "away": away,
            "probs": probs, "result": result, "locked": locked}


class DedupeAndGradingTests(unittest.TestCase):
    def setUp(self):
        # Canonical names come from the mapping file; keep tests independent of it.
        patcher = mock.patch.object(am, "_canon_team", side_effect=lambda t, c: am._fold(t))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_same_fixture_stored_twice_counts_once_and_prefers_snapshot(self):
        rows = [
            row("England/Premier League", "2026-12-21", "Chelsea", "Aston Villa", 0, 2, (0.1447, 0.3945, 0.4608)),
            row("England/Premier League", "2026-12-21", "Chelsea", "Aston Villa", 0, 2, (14.47, 39.45, 46.08),
                match_id="401879202", prematch_prediction={"prob_home": 20, "prob_draw": 30, "prob_away": 50}),
        ]
        recs = am.settled_predictions(rows)
        self.assertEqual(len(recs), 1)
        self.assertTrue(recs[0]["locked"])
        self.assertAlmostEqual(recs[0]["probs"][2], 0.5)

    def test_name_variant_on_one_side_merges(self):
        rows = [
            row("Mexico/Liga MX", "2026-12-20", "Tigres UANL", "Juarez", 1, 0, (50, 30, 20)),
            row("Mexico/Liga MX", "2026-12-20", "Tigres UANL", "FC Juárez", 1, 0, (50, 30, 20), match_id="9"),
            row("Mexico/Liga MX", "2026-12-20", "Puebla", "Necaxa", 0, 0, (40, 30, 30)),
        ]
        self.assertEqual(len(am.settled_predictions(rows)), 2)

    def test_friendlies_need_similar_names_to_merge(self):
        rows = [
            row("Club Friendlies", "2026-12-20", "Venados FC", "Club America", 1, 0, (50, 30, 20)),
            row("Club Friendlies", "2026-12-20", "Venados FC", "America", 1, 0, (50, 30, 20)),
            row("Club Friendlies", "2026-12-20", "Venados FC", "Dorados", 2, 2, (50, 30, 20)),
        ]
        self.assertEqual(len(am.settled_predictions(rows)), 2)

    def test_penalty_shootout_graded_as_draw(self):
        r = row("International/World Cup", "2026-07-01", "Switzerland", "Colombia", 0, 0, (40, 30, 30))
        r["actual_result"] = "H"  # winner on penalties
        self.assertEqual(am.settled_predictions([r])[0]["result"], "D")

    def test_unsettled_and_schedule_only_rows_skipped(self):
        rows = [
            {"competition": "X", "match_id": "3", "actual_result": "", "prob_home": 0.5, "prob_draw": 0.3, "prob_away": 0.2},
            {"competition": "X", "match_id": "4", "actual_result": "A", "schedule_only": "1",
             "prob_home": 0.5, "prob_draw": 0.3, "prob_away": 0.2},
            {"competition": "X", "match_id": "5", "actual_result": "A", "has_prediction": False,
             "prob_home": 0.5, "prob_draw": 0.3, "prob_away": 0.2},
        ]
        self.assertEqual(am.settled_predictions(rows), [])


class ScoreTests(unittest.TestCase):
    def test_counts_pick_types_and_base_rate_skill(self):
        recs = [
            rec("L", "2026-12-01", (0.6, 0.2, 0.2), "H"),
            rec("L", "2026-12-02", (0.6, 0.2, 0.2), "A"),
            rec("L", "2026-12-03", (0.2, 0.5, 0.3), "D", locked=False),
            rec("L", "2026-12-04", (0.2, 0.2, 0.6), "A"),
        ]
        rates = {"__global__": (0.5, 0.25, 0.25)}
        s = am.score(recs, rates)
        self.assertEqual((s["settled"], s["n"], s["correct"], s["prematch_locked"]), (4, 4, 3, 3))
        self.assertEqual((s["home_picks"], s["draw_picks"], s["away_picks"]), (2, 1, 1))
        self.assertEqual((s["home_accuracy_pct"], s["draw_accuracy_pct"], s["away_accuracy_pct"]), (50.0, 100.0, 100.0))
        ll = (-math.log(0.6) - math.log(0.2) - math.log(0.5) - math.log(0.6)) / 4
        base = (-math.log(0.5) - math.log(0.25) - math.log(0.25) - math.log(0.25)) / 4
        self.assertAlmostEqual(s["skill"], round(1 - ll / base, 4))
        self.assertAlmostEqual(s["skill_uniform"], round(1 - ll / am.LN3, 4))

    def test_base_rates_shrink_small_competitions_to_global(self):
        recs = [rec("Big", "2026-12-01", (0.4, 0.3, 0.3), "H")] * 60 + [rec("Tiny", "2026-12-01", (0.4, 0.3, 0.3), "A")]
        rates = am.base_rates(recs)
        self.assertGreater(rates["Tiny"][0], 0.5)  # one away win barely moves it off the home-heavy global rate
        self.assertAlmostEqual(sum(rates["Tiny"]), 1.0)

    def test_recent_form_oldest_first(self):
        recs = [rec("L", "2026-12-03", (0.6, 0.2, 0.2), "A"), rec("L", "2026-12-01", (0.6, 0.2, 0.2), "H")]
        self.assertEqual(am.recent_form(recs), [True, False])

    def test_cup_detection(self):
        self.assertTrue(am.is_cup_competition("England/FA Cup"))
        self.assertTrue(am.is_cup_competition("Europe/Champions League"))
        self.assertTrue(am.is_cup_competition("International/World Cup"))
        self.assertFalse(am.is_cup_competition("England/Premier League"))
        self.assertFalse(am.is_cup_competition("Spain/La Liga"))


class PayloadTests(unittest.TestCase):
    def build(self, records, pending=None, **kw):
        with mock.patch.object(am, "load_records", return_value=records), \
                mock.patch.object(am, "pending_counts", return_value=am.Counter(pending or {})), \
                mock.patch.object(am, "_store_base_rates", return_value={"__global__": (0.44, 0.26, 0.30)}), \
                mock.patch("shared.sqlite_store.load_accuracy_history", return_value=[]):
            return am.build_accuracy_payload(today=TODAY, **kw)

    def sample(self):
        cur = [rec("England/Premier League", f"2026-12-{d:02d}", (0.6, 0.2, 0.2), "H" if d % 2 else "A")
               for d in range(1, 11)]
        cur += [rec("Europe/Champions League", "2026-12-10", (0.5, 0.3, 0.2), "H")] * 3
        prev = [rec("England/Premier League", f"2026-11-{d:02d}", (0.6, 0.2, 0.2), "A") for d in range(1, 7)]
        return cur + prev

    def test_contract_fields(self):
        p = self.build(self.sample(), pending={"England/Premier League": 4})
        for key in ("ok", "window", "n", "settled", "correct", "pending", "hit_rate", "brier", "log_loss", "rps",
                    "skill", "draw_pred", "draw_actual", "trend_delta_pct", "competitions"):
            self.assertIn(key, p)
        self.assertEqual((p["settled"], p["n"], p["correct"], p["pending"], p["total"]), (13, 13, 8, 4, 17))
        pl = next(c for c in p["competitions"] if c["competition"] == "England/Premier League")
        for key in ("competition", "is_cup", "correct", "settled", "pending", "total", "hit_rate", "brier",
                    "log_loss", "rps", "skill", "draw_pred", "draw_actual", "trend_delta_pct",
                    "home_accuracy_pct", "draw_accuracy_pct", "away_accuracy_pct", "recent_form"):
            self.assertIn(key, pl)
        self.assertEqual((pl["settled"], pl["correct"], pl["pending"], pl["total"], pl["is_cup"]), (10, 5, 4, 14, False))
        # Previous 30 days: 6 PL games, all missed -> +50 pp.
        self.assertEqual(pl["trend_delta_pct"], 50.0)
        self.assertEqual(len(pl["recent_form"]), 10)
        cl = next(c for c in p["competitions"] if c["competition"] == "Europe/Champions League")
        self.assertTrue(cl["is_cup"])
        self.assertIsNone(cl["trend_delta_pct"])  # no previous games

    def test_sort_and_min_games(self):
        p = self.build(self.sample())
        self.assertEqual([c["competition"] for c in p["competitions"]],
                         ["England/Premier League", "Europe/Champions League"])
        p = self.build(self.sample(), sort="hit_rate")
        self.assertEqual(p["competitions"][0]["competition"], "Europe/Champions League")
        p = self.build(self.sample(), min_games=5)
        self.assertEqual([c["competition"] for c in p["competitions"]], ["England/Premier League"])

    def test_competition_filter_exact_then_suffix(self):
        p = self.build(self.sample(), competition="Champions League")
        self.assertEqual([c["competition"] for c in p["competitions"]], ["Europe/Champions League"])
        self.assertEqual(p["settled"], 3)
        p = self.build(self.sample(), competition="england/premier league")
        self.assertEqual(p["settled"], 10)

    def test_locked_only(self):
        recs = self.sample() + [rec("England/Premier League", "2026-12-20", (0.6, 0.2, 0.2), "H", locked=False)]
        self.assertEqual(self.build(recs)["settled"], 14)
        self.assertEqual(self.build(recs, locked_only=True)["settled"], 13)

    def test_empty_window_still_valid(self):
        p = self.build([])
        self.assertEqual((p["ok"], p["settled"], p["competitions"], p["trend_delta_pct"]), (True, 0, [], None))

    def test_previous_windows(self):
        self.assertEqual(am._previous_bounds("30d", TODAY), ("2026-10-25", "2026-11-24"))
        self.assertEqual(am._previous_bounds("season", TODAY), ("2025-07-01", "2025-12-25"))

    def test_route_passes_params(self):
        from starlette.testclient import TestClient
        from app import app

        url = "/api/accuracy?window=90d&competition=X&min_games=3&sort=hit_rate&locked_only=1&_t=route-test"
        with mock.patch.object(am, "build_accuracy_payload", return_value={"ok": True}) as build:
            resp = TestClient(app).get(url)
        self.assertEqual(resp.status_code, 200)
        build.assert_called_once_with("90d", "X", 3, sort="hit_rate", locked_only=True)


if __name__ == "__main__":
    unittest.main()
