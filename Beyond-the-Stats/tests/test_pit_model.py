"""Point-in-time 1X2 model (shared/pit_model.py): no leakage, scope rules, frame updates.

All data here is synthetic and lives in temporary folders.
"""
from __future__ import annotations

import os
import random
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
for p in (ROOT, ROOT / "Website", ROOT / "shared"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from shared import pit_model  # noqa: E402

TEAMS = [f"Team {c}" for c in "ABCDEFGH"]


def _season(seed: int, start: str, strength: dict) -> pd.DataFrame:
    rng = random.Random(seed)
    day = pd.Timestamp(start)
    rows = []
    for rnd in range(2):
        for h in TEAMS:
            for a in TEAMS:
                if h == a:
                    continue
                lam_h = 1.2 + 0.25 + strength[h] - strength[a] * 0.5
                lam_a = 1.0 + strength[a] - strength[h] * 0.5
                hg = max(0, int(rng.gauss(lam_h, 1.0) + 0.5))
                ag = max(0, int(rng.gauss(lam_a, 1.0) + 0.5))
                rows.append({
                    "Date": day.strftime("%Y-%m-%d"), "HomeTeam": h, "AwayTeam": a,
                    "FTHG": hg, "FTAG": ag, "FTR": "H" if hg > ag else ("A" if ag > hg else "D"),
                    "HS": 10 + hg * 2, "AS": 9 + ag * 2, "HST": 3 + hg, "AST": 3 + ag,
                })
                day += pd.Timedelta(days=1)
    return pd.DataFrame(rows)


def _write_tree(root: Path, comp: str = "Testland/League", seasons=(2020, 2021, 2022, 2023)) -> Path:
    strength = {t: (len(TEAMS) - i) * 0.15 for i, t in enumerate(TEAMS)}
    folder = root / comp
    folder.mkdir(parents=True)
    for i, year in enumerate(seasons):
        _season(year, f"{year}-08-01", strength).to_csv(folder / f"tststat{year}-{(year + 1) % 100:02d}.csv", index=False)
    return root


class PitModelTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.processed = str(_write_tree(Path(self.tmp.name) / "Processed_Data"))
        pit_model._models.clear()
        self.addCleanup(pit_model._models.clear)

    def test_features_use_only_earlier_matches(self):
        matches = pit_model.load_matches(self.processed)
        frame, _ = pit_model.build_training_frame(matches)
        cut = len(matches) // 2
        changed = matches.copy()
        # Rewrite every result after the cut: earlier rows must not move.
        changed.loc[cut:, "FTHG"] = 9
        changed.loc[cut:, "FTAG"] = 0
        changed.loc[cut:, "FTR"] = "H"
        frame2, _ = pit_model.build_training_frame(changed)
        cols = pit_model.FEATURES
        pd.testing.assert_frame_equal(frame.loc[:cut, cols], frame2.loc[:cut, cols])
        self.assertFalse(frame.loc[cut + 1:, cols].equals(frame2.loc[cut + 1:, cols]))

    def test_strong_team_is_favoured_and_scope_rules(self):
        model = pit_model.get_model("test", self.processed)
        self.assertIsNotNone(model)
        p = model.predict("Team A", "Team H", "Testland/League", "2024-08-01")
        self.assertIsNotNone(p)
        self.assertAlmostEqual(sum(p), 1.0, places=6)
        self.assertGreater(p[0], p[2])
        rev = model.predict("Team H", "Team A", "Testland/League", "2024-08-01")
        self.assertGreater(rev[2], rev[0])
        # Out of scope: cup competition, unknown team, same team.
        self.assertIsNone(model.predict("Team A", "Team H", "Testland/Cup"))
        self.assertIsNone(model.predict("Team A", "Nobody FC", "Testland/League"))
        self.assertIsNone(model.predict("Team A", "Team A", "Testland/League"))
        # Folded spelling resolves to the processed-data name.
        self.assertEqual(model.team("team-a", "Testland/League"), "Team A")

    def test_apply_to_frame(self):
        df = pd.DataFrame([
            {"competition": "Testland/League", "home_team": "Team A", "away_team": "Team H",
             "match_date": "2024-08-01", "prob_home": 20.0, "prob_draw": 30.0, "prob_away": 50.0,
             "pred_home_goals": 0.9, "pred_away_goals": 1.8, "schedule_only": "0", "is_neutral_site": ""},
            {"competition": "Testland/League", "home_team": "Team B", "away_team": "Team C",
             "match_date": "2024-08-02", "prob_home": 0.3, "prob_draw": 0.3, "prob_away": 0.4,
             "pred_home_goals": 1.0, "pred_away_goals": 1.0, "schedule_only": "", "is_neutral_site": "1"},
            {"competition": "Testland/Cup", "home_team": "Team A", "away_team": "Team B",
             "match_date": "2024-08-03", "prob_home": 0.5, "prob_draw": 0.3, "prob_away": 0.2,
             "pred_home_goals": 2.0, "pred_away_goals": 1.0, "schedule_only": "", "is_neutral_site": ""},
            {"competition": "Testland/League", "home_team": "Team D", "away_team": "Team E",
             "match_date": "2024-08-04", "prob_home": None, "prob_draw": None, "prob_away": None,
             "pred_home_goals": None, "pred_away_goals": None, "schedule_only": "1", "is_neutral_site": ""},
        ])
        out = pit_model.apply_to_frame(df.copy(), "test", self.processed, log=False)
        first = out.iloc[0]
        total = float(first.prob_home) + float(first.prob_draw) + float(first.prob_away)
        self.assertAlmostEqual(total, 100.0, places=3)        # percent scale kept
        self.assertGreater(float(first.prob_home), float(first.prob_away))
        self.assertGreater(round(first.pred_home_goals), round(first.pred_away_goals))  # score follows the pick
        for i in (1, 2):                                     # neutral site, cup: untouched
            self.assertEqual(out.iloc[i].prob_home, df.iloc[i].prob_home)
        self.assertTrue(pd.isna(out.iloc[3].prob_home))      # schedule-only

    def test_extra_sources_and_aliases(self):
        other = Path(self.tmp.name) / "Other"
        (other / "Elsewhere" / "Div").mkdir(parents=True)
        df = pd.DataFrame([{"competition": "Testland/League", "home_team": "Team A", "away_team": "Team B",
                            "match_date": "2024-08-01", "prob_home": 0.1, "prob_draw": 0.1, "prob_away": 0.8}])
        out = pit_model.apply_to_frame(df.copy(), "other", str(other),
                                       extra_sources=[("test", self.processed)], log=False)
        self.assertNotEqual(float(out.iloc[0].prob_home), 0.1)
        with mock.patch.dict(pit_model.COMPETITION_ALIASES, {"Testland/League": ("Testland/Premier",)}):
            pit_model._models.clear()
            model = pit_model.get_model("test", self.processed)
            self.assertEqual(model.competition("testland/premier"), "Testland/League")

    def test_pair_probs_and_switch_off(self):
        probs = pit_model.pair_probs("test", self.processed, "Team A", "Team H", "Testland/League")
        self.assertEqual(set(probs), {"H", "D", "A"})
        self.assertTrue(all(v >= 0.02 for v in probs.values()))
        self.assertEqual(pit_model.cache_tag(), pit_model.MODEL_VERSION)
        with mock.patch.dict(os.environ, {"BTS_PIT_MODEL": "0"}):
            self.assertIsNone(pit_model.pair_probs("test", self.processed, "Team A", "Team H", "Testland/League"))
            df = pd.DataFrame([{"competition": "Testland/League", "home_team": "Team A", "away_team": "Team H",
                                "prob_home": 0.1, "prob_draw": 0.1, "prob_away": 0.8}])
            self.assertEqual(float(pit_model.apply_to_frame(df.copy(), "test", self.processed).iloc[0].prob_home), 0.1)
            self.assertEqual(pit_model.cache_tag(), "")

    def test_model_rebuilds_when_data_changes(self):
        m1 = pit_model.get_model("test", self.processed)
        self.assertIs(pit_model.get_model("test", self.processed), m1)
        f = sorted(Path(self.processed).rglob("*.csv"))[-1]
        df = pd.read_csv(f)
        df.loc[len(df) - 1, "FTHG"] = 7
        df.to_csv(f, index=False)
        os.utime(f, (os.path.getatime(f), os.path.getmtime(f) + 5))
        self.assertIsNot(pit_model.get_model("test", self.processed), m1)

    def test_extra_stats_groups_and_missing_shots(self):
        # Extra stats feed their own averages; a match without them leaves them unchanged.
        st = pit_model._State()
        d = pd.Timestamp("2024-01-01")
        st.update("X", "Y", "L", d, 2, 0, 15, 5, 7, 1, extra={"co": (9, 1), "po": (60.0, 40.0)})
        x = st.teams["X"]["x"]
        self.assertGreater(x["co"][0], 5.0)
        self.assertLess(x["co"][1], 5.0)
        self.assertGreater(x["po"][0], 50.0)
        before = list(x["co"])
        st.update("X", "Y", "L", d + pd.Timedelta(days=7), 1, 1, extra={"co": (float("nan"), 3)})
        self.assertEqual(x["co"], before)
        f = st.features("X", "Y", "L", d + pd.Timedelta(days=14))
        for g in ("co", "fo", "ye", "rd", "ht", "po", "ratio", "venue"):
            self.assertTrue(set(pit_model.features_for("r", ("base", g))) <= set(f), g)
        self.assertEqual(pit_model.features_for("anything"), pit_model.BASE_FEATURES)
        # HasStats == 0 rows (filled default shots) are read as missing.
        folder = Path(self.tmp.name) / "W" / "Land" / "Lg"
        folder.mkdir(parents=True)
        pd.DataFrame([
            {"Date": "2024-01-01", "HomeTeam": "A", "AwayTeam": "B", "FTHG": 1, "FTAG": 0, "FTR": "H",
             "HS": 12, "AS": 10, "HST": 4, "AST": 3, "HasStats": 0},
            {"Date": "2024-01-08", "HomeTeam": "B", "AwayTeam": "A", "FTHG": 1, "FTAG": 1, "FTR": "D",
             "HS": 9, "AS": 8, "HST": 2, "AST": 2, "HasStats": 1},
        ]).to_csv(folder / "lgstat2024.csv", index=False)
        m = pit_model.load_matches(str(Path(self.tmp.name) / "W"))
        self.assertTrue(pd.isna(m.iloc[0]["HS"]))
        self.assertEqual(m.iloc[1]["HS"], 9)

    def test_no_leakage_with_every_feature_group(self):
        matches = pit_model.load_matches(self.processed)
        matches["mk_h"], matches["mk_d"], matches["mk_a"] = 0.5, 0.25, 0.25
        cfg = {"mover": True, "lg_hfa": True}
        frame, _ = pit_model.build_training_frame(matches, cfg, {"Testland/League": 0.8})
        cut = len(matches) // 2
        changed = matches.copy()
        changed.loc[cut:, ["FTHG", "FTAG", "FTR"]] = [9, 0, "H"]
        changed.loc[cut:, ["mk_h", "mk_d", "mk_a"]] = [0.9, 0.05, 0.05]
        frame2, _ = pit_model.build_training_frame(changed, cfg, {"Testland/League": 0.8})
        cols = pit_model.features_for("x", ("base", "market", "draw", "edge", "adj", "lghfa"))
        pd.testing.assert_frame_equal(frame.loc[:cut, cols], frame2.loc[:cut, cols])

    def test_market_rating_and_division_moves(self):
        st = pit_model._State({"mover": True}, {"Top": 1.0, "Second": 0.8})
        d = pd.Timestamp("2024-01-01")
        teams = [f"T{i}" for i in range(8)]
        for k in range(30):
            h, a = teams[k % 8], teams[(k + 3) % 8]
            st.update(h, a, "Top", d + pd.Timedelta(days=k), 1, 1, market=(0.45, 0.27, 0.28))
            st.update("Big", "Small", "Second", d + pd.Timedelta(days=k), 3, 0, market=(0.8, 0.12, 0.08))
        self.assertGreater(st.teams["Big"]["mr"], st.teams["Small"]["mr"])
        self.assertGreater(st.teams["Big"]["mr_n"], 20)
        before = st.teams["Big"]["elo"]
        self.assertGreater(before, 1550)          # dominated the lower division
        st.features("Big", "T0", "Top", d + pd.Timedelta(days=90))  # promoted
        top = sorted(t["elo"] for n, t in st.teams.items() if t["comp"] == "Top" and n != "Big")
        self.assertLess(st.teams["Big"]["elo"], before)
        self.assertLessEqual(st.teams["Big"]["elo"], top[len(top) // 2])
        # A division of unknown strength never re-anchors.
        st2 = pit_model._State({"mover": True}, {})
        st2.update("A", "B", "X", d, 2, 0)
        elo = st2.teams["A"]["elo"]
        st2.features("A", "C", "Y", d + pd.Timedelta(days=5))
        self.assertEqual(st2.teams["A"]["elo"], elo)

    def test_raw_odds_fill_processed_gaps(self):
        root = Path(self.tmp.name) / "R"
        proc = root / "Processed_Data" / "L" / "D"
        raw = root / "Raw_Data" / "L" / "D"
        proc.mkdir(parents=True)
        raw.mkdir(parents=True)
        pd.DataFrame([
            {"Date": "2010-08-14", "HomeTeam": "A", "AwayTeam": "B", "FTHG": 1, "FTAG": 0, "FTR": "H",
             "AvgH": 2.0, "AvgD": 3.2, "AvgA": 3.5},
        ]).to_csv(proc / "lstat2010-11.csv", index=False)
        pd.DataFrame([{"Date": "14/08/2010", "HomeTeam": "A", "AwayTeam": "B", "B365H": 1.5, "B365D": 4.0,
                       "B365A": 6.0}]).to_csv(raw / "lstat2010-11.csv", index=False)
        m = pit_model.load_matches(str(root / "Processed_Data"))
        self.assertAlmostEqual(float(m.iloc[0]["mk_h"]), (1 / 1.5) / (1 / 1.5 + 1 / 4 + 1 / 6), places=6)

    def test_backtest_beats_base_rate(self):
        res = pit_model.backtest("test", self.processed, 2023)
        self.assertGreater(res["n"], 0)
        y = res["frame"]["y"]
        rates = y.value_counts(normalize=True)
        import math
        base_ll = -sum(rates[k] * math.log(rates[k]) for k in rates.index)
        self.assertLess(res["log_loss"], base_ll + 0.05)


if __name__ == "__main__":
    unittest.main()
