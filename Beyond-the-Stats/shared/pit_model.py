"""Point-in-time 1X2 model: home / draw / away probabilities from pre-match data only.

Why this exists
---------------
The tree models in ``pipelines/predict_match_core.py`` are trained on features
read from the Team_Data JSONs: full-season totals (``season_teams``), all-time
aggregates (``overall_teams``), all-time head-to-head and *today's* form. For a
historical training match those numbers already contain that match's result
(and the rest of its season), so the trees learn that "season PPG" nearly
decides a game. Live, the same features are partial-season numbers and the
output is overconfident: picks at >=70% hit 54-58%, and the live log loss over
1,255 settled games (Aug-Dec 2026) was 1.166, worse than a uniform 1/3 guess.

Every feature here is computed from matches *before* the match being
predicted, in date order, so training and live inputs mean the same thing:

* Elo (goal-difference weighted, home advantage, faster K for new teams)
* exponentially weighted goals / shots / shots-on-target for and against, and
  points (alpha 0.12 ~ last 8-10 games)
* season-to-date points per game and goal difference per game (a gap of more
  than ``NEW_SEASON_GAP_DAYS`` without a game also starts a new season)
* rest days, games of history, league home-win / draw / goals rates

Optional groups (corners, fouls, cards, half-time goals, possession, shot
conversion / accuracy / share, venue-only form) are computed too and can be
back-tested with ``backtest(..., groups=...)``; none improved the back-test,
so none is used (see ``REGION_GROUPS``).

A multinomial logistic regression on standardised features is fitted per
region on the last ``TRAIN_SEASONS`` seasons. Season back-test (train before
the test season; 2026-12-25):

    region   test season   this model   old live model   market (internal)
    europe   2025-26       1.013        -                0.997
    europe   2026-27*      0.979        1.103            0.962   (*802 live games)
    mls      2025          1.028        -                1.007
    extra    2025          1.043        -                1.032
    womens   2025          0.992        -                -

Bookmaker odds are never a feature here and never reach the API output.

The model replaces only ``prob_home/prob_draw/prob_away`` (and what is
derived from them) for league fixtures whose competition and both teams are
in the region's processed data. Cups, neutral-site games and unknown teams
keep the existing model. ``BTS_PIT_MODEL=0`` turns the model off.
"""
from __future__ import annotations

import glob
import hashlib
import math
import os
import re
import threading
from typing import Iterable, Optional

MODEL_VERSION = "pit-2"
ELO_START = 1500.0
ELO_HOME_ADV = 60.0
ELO_K = 20.0
EW_ALPHA = 0.12
NEW_SEASON_GAP_DAYS = 60
TRAIN_SEASONS = 12
MIN_TEAM_GAMES = 5            # both teams need this much history to be scored
LOGREG_C = {"womens": 0.05}   # stronger regularisation for the small women's set (back-test)
DEFAULT_C = 0.5

BASE_FEATURES = [
    "elo_diff", "elo_h", "elo_a",
    "gf_h", "ga_h", "gf_a", "ga_a",
    "sf_h", "sa_h", "sf_a", "sa_a",
    "tf_h", "ta_h", "tf_a", "ta_a",
    "pts_h", "pts_a",
    "sppg_h", "sppg_a", "sgd_h", "sgd_a", "sg_h", "sg_a",
    "n_h", "n_a", "rest_h", "rest_a",
    "lg_hw", "lg_dr", "lg_goals",
    "gf_d", "ga_d", "sf_d", "sa_d", "tf_d", "ta_d", "pts_d", "sppg_d", "sgd_d",
]

# Further per-match stats (home column, away column, prior). Exponentially
# weighted "for" and "against" per team like goals and shots; a match without
# the stat leaves the average unchanged. Possession has only a "for" value.
EXTRA_STATS = {
    "co": ("HC", "AC", 5.0),        # corners
    "fo": ("HF", "AF", 12.0),       # fouls
    "ye": ("HY", "AY", 1.8),        # yellow cards
    "rd": ("HR", "AR", 0.08),       # red cards
    "ht": ("HTHG", "HTAG", 0.6),    # half-time goals
    "po": ("HPoss", "APoss", 50.0),  # possession %
}
STAT_COLUMNS = ["HS", "AS", "HST", "AST"] + [c for h, a, _ in EXTRA_STATS.values() for c in (h, a)]


def _group_features(group: str) -> list[str]:
    if group == "base":
        return list(BASE_FEATURES)
    if group in EXTRA_STATS:
        if group == "po":
            return ["pof_h", "pof_a", "pof_d"]
        return [f"{group}{x}" for x in ("f_h", "a_h", "f_a", "a_a", "f_d", "a_d")]
    if group == "ratio":   # finishing / shot quality / territorial share
        return ["conv_h", "conv_a", "acc_h", "acc_a", "share_h", "share_a", "conv_d", "acc_d", "share_d"]
    if group == "venue":   # home side's home-only form, away side's away-only form
        return ["vgf_h", "vga_h", "vpts_h", "vgf_a", "vga_a", "vpts_a", "vgd_d", "vpts_d"]
    if group == "market":  # rating learnt from earlier games' closing odds (never this game's)
        return ["mr_h", "mr_a", "mr_d", "abs_mr", "mr_n_h", "mr_n_a"]
    if group == "draw":    # close games draw more: |rating gap|
        return ["abs_elo", "abs_elo2"]
    if group == "edge":    # team-specific home / away edge beyond overall form
        return ["hadv_h", "aadv_a", "hadv_d"]
    if group == "adj":     # goals relative to the opponent's defence / attack
        return ["adj_xh", "adj_xa", "adj_d", "att_h", "def_h", "att_a", "def_a"]
    if group == "lghfa":   # league home advantage used in the Elo
        return ["lg_hfa"]
    raise KeyError(group)


# Per-region settings, chosen by season back-test (two test seasons each,
# 2026-12-25; mean log-loss change vs the "base" set, each part alone):
#   mover  re-anchor ratings when a team changes division (promoted -> the new
#          league's 25th-percentile rating, relegated -> 75th, a team new to
#          the data -> 25th): europe -0.0018, womens -0.0019, mls -0.0005,
#          extra +0.0002 (no tracked divisions). Plain promoted/relegated flags
#          did nothing; the old tree model's 0.58 cap / 0.62 floor prior no
#          longer reaches league 1X2.
#   market rating from earlier games' bookmaker odds: mls -0.0039, extra
#          -0.0025, europe -0.0015 (with raw-file odds; 81% coverage)
#   draw   mls -0.0011;  lghfa (league home advantage in the Elo) mls -0.0008,
#          extra -0.0004;  edge (team home / away edge) womens -0.0028;
#          adj (opponent-adjusted goals) womens -0.0020.
#   Not used: point-in-time H2H (europe +0.0001, womens +0.0063), team edge
#   outside womens, corners / fouls / cards / possession (see above).
# Combined back-test (all parts together, leave-one-out): europe market -0.0045
# alone and mover adds nothing once the market rating is in (the odds already
# rate a promoted side); mls draw / mover / lghfa each hurt alongside market;
# extra lghfa -0.0004 on top of market; womens edge, adj and mover each help.
REGION_CONFIG: dict = {
    "europe": {"groups": ("base", "market")},
    "mls": {"groups": ("base", "market")},
    "extra": {"groups": ("base", "market", "lghfa"), "lg_hfa": True},
    "womens": {"groups": ("base", "edge", "adj"), "mover": True},
}
MOVER_UP_Q, MOVER_DOWN_Q, MOVER_NEW_Q = 0.25, 0.75, 0.25
MARKET_HFA = 0.35      # home edge in log(pH / pA) units for the market rating
MARKET_ALPHA = 0.15

# Feature groups per region (legacy; REGION_CONFIG wins).
# 2026-12-25, mean log loss over two test seasons, added to "base":
#   europe (corners, fouls, cards, HT goals; no possession in football-data):
#     every group within +-0.0005 (noise); all together +0.0001
#   womens (corners, fouls, possession from ESPN): co +0.009, fo +0.009,
#     po +0.0035, ratio +0.0027, venue +0.0021, all +0.031 (worse: 1.8k games)
#   mls / extra: no per-match stats in their data (goals only)
# For comparison, shots + SOT are worth -0.0044 in europe (goals-only 1.0071).
# So only "base" is used; the extra groups stay available for back-tests.
DEFAULT_GROUPS = ("base",)
REGION_GROUPS: dict = {}


def region_config(region: str) -> dict:
    return dict(REGION_CONFIG.get(region, {}))


def features_for(region: str, groups: Optional[Iterable[str]] = None) -> list[str]:
    out: list[str] = []
    if groups is None:
        groups = REGION_CONFIG.get(region, {}).get("groups") or REGION_GROUPS.get(region, DEFAULT_GROUPS)
    for g in groups:
        out += [f for f in _group_features(g) if f not in out]
    return out


FEATURES = list(BASE_FEATURES)  # base set (kept for callers / tests)

# Processed-data folder -> app competition names that mean the same league.
COMPETITION_ALIASES = {
    "England/WSL": ("England/Women's Super League",),
}

_SEASON_RE = re.compile(r"(\d{4})(?:-(\d{2}))?\.csv$", re.IGNORECASE)
_lock = threading.Lock()
_models: dict = {}


def enabled() -> bool:
    return os.environ.get("BTS_PIT_MODEL", "1").strip().lower() not in {"0", "false", "no", "off"}


def _fold(text) -> str:
    import unicodedata

    text = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]", "", text)


# ---------------------------------------------------------------- data
def _season_files(processed_dir: str) -> list[tuple[str, str, int]]:
    out = []
    for path in glob.glob(os.path.join(processed_dir, "*", "*", "*.csv")):
        m = _SEASON_RE.search(os.path.basename(path))
        if not m:
            continue
        comp = os.path.relpath(os.path.dirname(path), processed_dir).replace(os.sep, "/")
        out.append((path, comp, int(m.group(1))))
    return sorted(out)


def fingerprint(processed_dir: str) -> str:
    h = hashlib.sha1((MODEL_VERSION + repr(sorted(REGION_CONFIG.items()))).encode())
    for path, _comp, _season in _season_files(processed_dir):
        try:
            st = os.stat(path)
        except OSError:
            continue
        h.update(f"{path}|{st.st_size}|{int(st.st_mtime)}".encode())
    return h.hexdigest()


def load_matches(processed_dir: str):
    """All played matches of a region, oldest first."""
    import numpy as np
    import pandas as pd

    frames = []
    need = {"Date", "HomeTeam", "AwayTeam", "FTHG", "FTAG", "FTR"}
    for path, comp, season in _season_files(processed_dir):
        try:
            df = pd.read_csv(path)
        except Exception:
            continue
        if not need <= set(df.columns):
            continue
        if "HasStats" in df.columns:
            # Rows where the source had no shot data carry filled defaults.
            mask = pd.to_numeric(df["HasStats"], errors="coerce").fillna(1) == 0
            for c in ("HS", "AS", "HST", "AST"):
                if c in df.columns:
                    df[c] = df[c].astype(float)
                    df.loc[mask, c] = np.nan
        mk = _implied_odds(df)
        if mk.isna().any(axis=None):
            raw = _raw_odds(path)
            if raw is not None:
                keys = list(zip(pd.to_datetime(df["Date"], errors="coerce").dt.strftime("%Y-%m-%d"),
                                df["HomeTeam"].astype(str).str.strip(), df["AwayTeam"].astype(str).str.strip()))
                fill = pd.DataFrame([raw.get(k, (np.nan, np.nan, np.nan)) for k in keys],
                                    columns=list(mk.columns), index=mk.index)
                missing = mk.isna().any(axis=1)
                mk.loc[missing] = fill.loc[missing].values
        df = df[[c for c in df.columns if c in need | set(STAT_COLUMNS)]].copy()
        df[["mk_h", "mk_d", "mk_a"]] = mk.values
        df["competition"] = comp
        df["season"] = season
        frames.append(df)
    if not frames:
        return pd.DataFrame(columns=sorted(need | {"competition", "season"}))
    d = pd.concat(frames, ignore_index=True)
    d["Date"] = pd.to_datetime(d["Date"], errors="coerce")
    for c in ("FTHG", "FTAG", *STAT_COLUMNS, "mk_h", "mk_d", "mk_a"):
        if c not in d.columns:
            d[c] = np.nan
        d[c] = pd.to_numeric(d[c], errors="coerce")
    d["FTR"] = d["FTR"].astype(str).str.strip().str.upper()
    d = d.dropna(subset=["Date", "FTHG", "FTAG"])
    d = d[d["FTR"].isin(["H", "D", "A"])]
    d["HomeTeam"] = d["HomeTeam"].astype(str).str.strip()
    d["AwayTeam"] = d["AwayTeam"].astype(str).str.strip()
    # One row per fixture (season files can overlap at season boundaries).
    d = d.drop_duplicates(subset=["Date", "HomeTeam", "AwayTeam"], keep="last")
    return d.sort_values(["Date", "competition"], kind="stable").reset_index(drop=True)


_ODDS_TRIPLES = (("AvgH", "AvgD", "AvgA"), ("BbAvH", "BbAvD", "BbAvA"), ("PSH", "PSD", "PSA"),
                 ("B365H", "B365D", "B365A"), ("WHH", "WHD", "WHA"), ("AvgCH", "AvgCD", "AvgCA"),
                 ("PSCH", "PSCD", "PSCA"), ("B365CH", "B365CD", "B365CA"))
_PLACEHOLDER_ODDS = (2.0, 3.2, 3.5)   # filled by Process_Data when a source had none


def _implied_from(values) -> Optional[tuple]:
    try:
        o = [float(v) for v in values]
    except (TypeError, ValueError):
        return None
    if any(not math.isfinite(x) or x <= 1.01 for x in o) or tuple(o) == _PLACEHOLDER_ODDS:
        return None
    inv = [1.0 / x for x in o]
    t = sum(inv)
    return tuple(x / t for x in inv)


def _implied_odds(df):
    """Margin-free implied (H, D, A) of each played row, NaN when unknown."""
    import numpy as np
    import pandas as pd

    out = pd.DataFrame(np.nan, index=df.index, columns=["mk_h", "mk_d", "mk_a"])
    for trip in _ODDS_TRIPLES:
        if not set(trip) <= set(df.columns):
            continue
        todo = out["mk_h"].isna()
        if not todo.any():
            break
        for i in df.index[todo]:
            p = _implied_from(df.loc[i, list(trip)])
            if p is not None:
                out.loc[i] = p
    return out


def _raw_odds(processed_path: str) -> Optional[dict]:
    """Odds from the matching Raw_Data file (europe processing keeps only AvgH/D/A,
    which football-data has only from ~2019; older seasons carry B365 / BbAv)."""
    import pandas as pd

    raw_path = processed_path.replace(os.sep + "Processed_Data" + os.sep, os.sep + "Raw_Data" + os.sep)
    if raw_path == processed_path or not os.path.isfile(raw_path):
        return None
    try:
        raw = pd.read_csv(raw_path, encoding="latin-1", on_bad_lines="skip")
    except Exception:
        return None
    home = "HomeTeam" if "HomeTeam" in raw.columns else ("Home" if "Home" in raw.columns else None)
    away = "AwayTeam" if "AwayTeam" in raw.columns else ("Away" if "Away" in raw.columns else None)
    if not home or not away or "Date" not in raw.columns:
        return None
    trips = [t for t in _ODDS_TRIPLES if set(t) <= set(raw.columns)]
    if not trips:
        return None
    dates = pd.to_datetime(raw["Date"], dayfirst=True, errors="coerce", format="mixed")
    out = {}
    for i, r in enumerate(raw.itertuples(index=False)):
        row = raw.iloc[i]
        for t in trips:
            p = _implied_from(row[list(t)])
            if p is not None:
                if not pd.isna(dates.iloc[i]):
                    out[(dates.iloc[i].strftime("%Y-%m-%d"), str(row[home]).strip(), str(row[away]).strip())] = p
                break
    return out


# ---------------------------------------------------------------- state
def _new_team() -> dict:
    return {"gf": 1.3, "ga": 1.3, "sf": 11.0, "sa": 11.0, "tf": 4.0, "ta": 4.0, "pts": 1.35,
            "n": 0, "last": None, "sp": 0, "sg": 0, "sgd": 0, "elo": ELO_START, "comp": "",
            "x": {k: [prior, prior] for k, (_h, _a, prior) in EXTRA_STATS.items()},
            # venue-only form: home games (h*) and away games (a*)
            "hgf": 1.5, "hga": 1.1, "hpts": 1.6, "agf": 1.1, "aga": 1.5, "apts": 1.1,
            "mr": 0.0, "mr_n": 0, "att": 0.0, "def": 0.0, "hadv": 0.0, "aadv": 0.0,
            "seen_comp": "", "moved": 0, "moved_n": 99}


def _finite(v) -> bool:
    try:
        return math.isfinite(float(v))
    except (TypeError, ValueError):
        return False


class _State:
    def __init__(self, cfg: Optional[dict] = None, league_strength: Optional[dict] = None):
        self.teams: dict = {}
        self.leagues: dict = {}
        self.cfg = dict(cfg or {})
        self.league_strength = dict(league_strength or {})
        self.home_score: dict = {}   # comp -> EW home "score" (1 / 0.5 / 0)
        self.goal_avg: dict = {}     # comp -> EW goals per team per game

    def hfa(self, comp) -> float:
        """Elo home advantage: fixed, or the league's own when ``lg_hfa``."""
        if not self.cfg.get("lg_hfa"):
            return ELO_HOME_ADV
        p = min(max(self.home_score.get(comp, 0.58), 0.5), 0.7)
        return 400.0 * math.log10(p / (1.0 - p))

    def _anchor(self, comp, q) -> float:
        import numpy as np

        ratings = [t["elo"] for t in self.teams.values() if t["comp"] == comp and t["n"] > 0]
        return float(np.percentile(ratings, q * 100)) if len(ratings) >= 6 else ELO_START

    def _enter(self, name, comp):
        """Re-anchor a team the first time it plays in ``comp`` (``mover``)."""
        t = self.team(name)
        if t["seen_comp"] == comp:
            return
        prev = t["comp"]
        if self.cfg.get("mover"):
            if t["n"] == 0:
                t["elo"] = self._anchor(comp, MOVER_NEW_Q)
            elif prev and prev != comp:
                new_ls = self.league_strength.get(comp)
                old_ls = self.league_strength.get(prev)
                try:
                    up = float(new_ls) > float(old_ls)
                    down = float(new_ls) < float(old_ls)
                except (TypeError, ValueError):
                    up = down = False
                if up or down:
                    t["elo"] = self._anchor(comp, MOVER_UP_Q if up else MOVER_DOWN_Q)
                    t["moved"] = 1 if up else -1
                    t["moved_n"] = 0
        t["seen_comp"] = comp

    def team(self, name):
        t = self.teams.get(name)
        if t is None:
            t = self.teams[name] = _new_team()
        return t

    def league(self, comp):
        lg = self.leagues.get(comp)
        if lg is None:
            lg = self.leagues[comp] = [0.45, 0.26, 2.6]
        return lg

    @staticmethod
    def _season_view(t, date):
        """(games, points, goal diff) this season as of ``date``."""
        if t["last"] is None or (date - t["last"]).days > NEW_SEASON_GAP_DAYS:
            return 0, 0, 0
        return t["sg"], t["sp"], t["sgd"]

    def features(self, home, away, comp, date) -> dict:
        nan = float("nan")
        self._enter(home, comp)
        self._enter(away, comp)
        th, ta = self.team(home), self.team(away)
        lg = self.league(comp)
        sgh, sph, sdh = self._season_view(th, date)
        sga, spa, sda = self._season_view(ta, date)
        rest_h = (date - th["last"]).days if th["last"] is not None else 14
        rest_a = (date - ta["last"]).days if ta["last"] is not None else 14
        f = {
            "elo_diff": th["elo"] + self.hfa(comp) - ta["elo"], "elo_h": th["elo"], "elo_a": ta["elo"],
            "lg_hfa": self.hfa(comp),
            "gf_h": th["gf"], "ga_h": th["ga"], "gf_a": ta["gf"], "ga_a": ta["ga"],
            "sf_h": th["sf"], "sa_h": th["sa"], "sf_a": ta["sf"], "sa_a": ta["sa"],
            "tf_h": th["tf"], "ta_h": th["ta"], "tf_a": ta["tf"], "ta_a": ta["ta"],
            "pts_h": th["pts"], "pts_a": ta["pts"],
            "sppg_h": sph / sgh if sgh else nan, "sppg_a": spa / sga if sga else nan,
            "sgd_h": sdh / sgh if sgh else nan, "sgd_a": sda / sga if sga else nan,
            "sg_h": sgh, "sg_a": sga,
            "n_h": min(th["n"], 40), "n_a": min(ta["n"], 40),
            "rest_h": max(0, min(rest_h, 30)), "rest_a": max(0, min(rest_a, 30)),
            "lg_hw": lg[0], "lg_dr": lg[1], "lg_goals": lg[2],
        }
        for key in EXTRA_STATS:
            f[f"{key}f_h"], f[f"{key}a_h"] = th["x"][key]
            f[f"{key}f_a"], f[f"{key}a_a"] = ta["x"][key]
        for side, t in (("h", th), ("a", ta)):
            f[f"conv_{side}"] = t["gf"] / max(t["sf"], 1.0)
            f[f"acc_{side}"] = t["tf"] / max(t["sf"], 1.0)
            f[f"share_{side}"] = t["sf"] / max(t["sf"] + t["sa"], 1.0)
        f["vgf_h"], f["vga_h"], f["vpts_h"] = th["hgf"], th["hga"], th["hpts"]
        f["vgf_a"], f["vga_a"], f["vpts_a"] = ta["agf"], ta["aga"], ta["apts"]
        f["vgd_d"] = (th["hgf"] - th["hga"]) - (ta["agf"] - ta["aga"])
        f["mr_h"], f["mr_a"] = th["mr"], ta["mr"]
        f["mr_d"] = th["mr"] - ta["mr"]
        f["abs_mr"] = abs(f["mr_d"])
        f["mr_n_h"], f["mr_n_a"] = min(th["mr_n"], 20), min(ta["mr_n"], 20)
        f["abs_elo"] = abs(f["elo_diff"])
        f["abs_elo2"] = f["abs_elo"] ** 2 / 1e4
        f["hadv_h"], f["aadv_a"] = th["hadv"], ta["aadv"]
        f["hadv_d"] = th["hadv"] + ta["aadv"]
        f["att_h"], f["def_h"], f["att_a"], f["def_a"] = th["att"], th["def"], ta["att"], ta["def"]
        f["adj_xh"] = th["att"] - ta["def"]
        f["adj_xa"] = ta["att"] - th["def"]
        f["adj_d"] = f["adj_xh"] - f["adj_xa"]
        f["vpts_d"] = th["hpts"] - ta["apts"]
        for c in ("gf", "ga", "sf", "sa", "tf", "ta", "pts", "sppg", "sgd", "conv", "acc", "share",
                  *(f"{k}f" for k in EXTRA_STATS), *(f"{k}a" for k in EXTRA_STATS)):
            f[c + "_d"] = f[c + "_h"] - f[c + "_a"]
        return f

    def update(self, home, away, comp, date, hg, ag, hs=None, as_=None, hst=None, ast=None, extra=None,
               market=None):
        self._enter(home, comp)
        self._enter(away, comp)
        th, ta = self.team(home), self.team(away)
        # Market rating from this game's odds — used for *later* games only.
        if market is not None and all(_finite(x) for x in market):
            imp = math.log(max(float(market[0]), 1e-3) / max(float(market[2]), 1e-3))
            err = imp - MARKET_HFA - (th["mr"] - ta["mr"])
            th["mr"] += MARKET_ALPHA * err / 2.0
            ta["mr"] -= MARKET_ALPHA * err / 2.0
            th["mr_n"] += 1
            ta["mr_n"] += 1
        # Opponent-adjusted attack / defence (relative to the league goal rate).
        la = self.goal_avg.get(comp, 1.35)
        h_att, h_def, a_att, a_def = th["att"], th["def"], ta["att"], ta["def"]
        th["att"] += 0.1 * ((hg - la + a_def) - h_att)
        th["def"] += 0.1 * ((la - ag + a_att) - h_def)
        ta["att"] += 0.1 * ((ag - la + h_def) - a_att)
        ta["def"] += 0.1 * ((la - hg + h_att) - a_def)
        self.goal_avg[comp] = la + 0.005 * ((hg + ag) / 2.0 - la)
        # Team home / away edge beyond overall form (shrunk).
        gd = hg - ag
        th["hadv"] += 0.05 * ((gd - (th["gf"] - th["ga"])) - th["hadv"])
        ta["aadv"] += 0.05 * ((-gd - (ta["gf"] - ta["ga"])) - ta["aadv"])
        for t in (th, ta):
            if t["last"] is None or (date - t["last"]).days > NEW_SEASON_GAP_DAYS:
                t["sg"] = t["sp"] = t["sgd"] = 0
        eh, ea = th["elo"], ta["elo"]
        exp_h = 1.0 / (1.0 + 10 ** (-(eh + self.hfa(comp) - ea) / 400.0))
        res = 1.0 if hg > ag else (0.5 if hg == ag else 0.0)
        gd = abs(hg - ag)
        mult = 1.0 if gd <= 1 else (1.5 if gd == 2 else (11 + gd) / 8.0)
        k = ELO_K * mult * (1.5 if th["n"] < 10 or ta["n"] < 10 else 1.0)
        th["elo"] = eh + k * (res - exp_h)
        ta["elo"] = ea - k * (res - exp_h)
        a = EW_ALPHA
        for t, gf, ga, sf, sa, tf, tag in ((th, hg, ag, hs, as_, hst, ast), (ta, ag, hg, as_, hs, ast, hst)):
            pts = 3 if gf > ga else (1 if gf == ga else 0)
            t["gf"] += a * (gf - t["gf"])
            t["ga"] += a * (ga - t["ga"])
            t["pts"] += a * (pts - t["pts"])
            if _finite(sf) and _finite(sa):
                t["sf"] += a * (float(sf) - t["sf"])
                t["sa"] += a * (float(sa) - t["sa"])
            if _finite(tf) and _finite(tag):
                t["tf"] += a * (float(tf) - t["tf"])
                t["ta"] += a * (float(tag) - t["ta"])
            t["n"] += 1
            t["last"] = date
            t["sp"] += pts
            t["sg"] += 1
            t["sgd"] += gf - ga
            t["comp"] = comp
        for key, (vh, va) in (extra or {}).items():
            for t, mine, theirs in ((th, vh, va), (ta, va, vh)):
                if _finite(mine) and _finite(theirs):
                    cur = t["x"][key]
                    cur[0] += a * (float(mine) - cur[0])
                    cur[1] += a * (float(theirs) - cur[1])
        hpts = 3 if hg > ag else (1 if hg == ag else 0)
        apts = 3 if ag > hg else (1 if hg == ag else 0)
        th["hgf"] += a * (hg - th["hgf"]); th["hga"] += a * (ag - th["hga"]); th["hpts"] += a * (hpts - th["hpts"])
        ta["agf"] += a * (ag - ta["agf"]); ta["aga"] += a * (hg - ta["aga"]); ta["apts"] += a * (apts - ta["apts"])
        hsc = 1.0 if hg > ag else (0.5 if hg == ag else 0.0)
        self.home_score[comp] = self.home_score.get(comp, 0.58) + 0.003 * (hsc - self.home_score.get(comp, 0.58))
        for t in (th, ta):
            t["moved_n"] += 1
        lg = self.league(comp)
        lg[0] += 0.01 * ((hg > ag) - lg[0])
        lg[1] += 0.01 * ((hg == ag) - lg[1])
        lg[2] += 0.01 * ((hg + ag) - lg[2])


def build_training_frame(matches, cfg: Optional[dict] = None, league_strength: Optional[dict] = None):
    """(feature frame, final state). Each row uses only earlier matches."""
    import pandas as pd

    state = _State(cfg, league_strength)
    mk = [matches[c].to_numpy() if c in matches.columns else None for c in ("mk_h", "mk_d", "mk_a")]
    rows = []
    cols = {c: (matches[c].to_numpy() if c in matches.columns else None) for c in STAT_COLUMNS}
    for i, r in enumerate(matches.itertuples(index=False)):
        f = state.features(r.HomeTeam, r.AwayTeam, r.competition, r.Date)
        f.update(competition=r.competition, season=r.season, y=r.FTR, date=r.Date,
                 home=r.HomeTeam, away=r.AwayTeam)
        rows.append(f)
        extra = {
            k: (cols[h][i] if cols[h] is not None else None, cols[a][i] if cols[a] is not None else None)
            for k, (h, a, _p) in EXTRA_STATS.items()
        }
        market = None if mk[0] is None else (mk[0][i], mk[1][i], mk[2][i])
        state.update(r.HomeTeam, r.AwayTeam, r.competition, r.Date, int(r.FTHG), int(r.FTAG),
                     r.HS, r.AS, r.HST, r.AST, extra=extra, market=market)
    return pd.DataFrame(rows), state


def _fit(frame, c_value: float, features: Optional[list] = None):
    from sklearn.impute import SimpleImputer
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler

    y = frame["y"].map({"H": 0, "D": 1, "A": 2}).values
    clf = make_pipeline(
        SimpleImputer(strategy="median"), StandardScaler(),
        LogisticRegression(C=c_value, max_iter=3000),
    )
    features = features or FEATURES
    clf.fit(frame[features], y)
    clf.bts_features = list(features)
    return clf


# ---------------------------------------------------------------- model
def league_strength_for(processed_dir: str) -> dict:
    """``Team_Data/league_strength.json`` next to a region's Processed_Data (division order)."""
    import json

    path = os.path.join(os.path.dirname(os.path.abspath(processed_dir)), "Team_Data", "league_strength.json")
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return {}
    return {k: v for k, v in data.items() if isinstance(v, (int, float))} if isinstance(data, dict) else {}


class PitModel:
    def __init__(self, region: str, processed_dir: str):
        self.region = region
        self.processed_dir = processed_dir
        self.fingerprint = fingerprint(processed_dir)
        matches = load_matches(processed_dir)
        frame, self.state = build_training_frame(matches, region_config(region), league_strength_for(processed_dir))
        self.n_matches = len(frame)
        self.competitions = set(matches["competition"].unique()) if len(matches) else set()
        self.clf = None
        if len(frame) >= 300:
            last = int(frame["season"].max())
            train = frame[frame["season"] > last - TRAIN_SEASONS]
            self.clf = _fit(train, LOGREG_C.get(region, DEFAULT_C), features_for(region))
        # name lookup: folded name -> processed-data name (per competition and global)
        self._names: dict = {}
        self._names_by_comp: dict = {}
        for name, t in self.state.teams.items():
            key = _fold(name)
            self._names.setdefault(key, name)
            self._names_by_comp.setdefault((t["comp"], key), name)
        self._comp_alias = {}
        for comp in self.competitions:
            self._comp_alias[comp.lower()] = comp
            for alias in COMPETITION_ALIASES.get(comp, ()):
                self._comp_alias[alias.lower()] = comp

    def competition(self, comp: str) -> Optional[str]:
        return self._comp_alias.get(str(comp or "").strip().lower())

    def team(self, name: str, comp: str = "") -> Optional[str]:
        """Processed-data spelling of ``name`` (direct, folded, or canonical)."""
        text = str(name or "").strip()
        if not text:
            return None
        if text in self.state.teams:
            return text
        key = _fold(text)
        hit = self._names_by_comp.get((comp, key)) or self._names.get(key)
        if hit:
            return hit
        try:
            from competition_rules import canonical_team_name  # type: ignore
        except Exception:
            try:
                from Website.competition_rules import canonical_team_name  # type: ignore
            except Exception:
                canonical_team_name = None
        if canonical_team_name is not None:
            canon = str(canonical_team_name(text, comp) or "").strip()
            if canon and canon != text:
                return self._names_by_comp.get((comp, _fold(canon))) or self._names.get(_fold(canon))
        return None

    def predict(self, home: str, away: str, competition: str, date=None) -> Optional[tuple]:
        """(p_home, p_draw, p_away) or None when the fixture is out of scope."""
        import pandas as pd

        if self.clf is None:
            return None
        comp = self.competition(competition)
        if comp is None:
            return None
        h, a = self.team(home, comp), self.team(away, comp)
        if not h or not a or h == a:
            return None
        if self.state.teams[h]["n"] < MIN_TEAM_GAMES or self.state.teams[a]["n"] < MIN_TEAM_GAMES:
            return None
        when = pd.to_datetime(date, errors="coerce") if date is not None else None
        if when is None or pd.isna(when):
            when = pd.Timestamp.now().normalize()
        if getattr(when, "tzinfo", None) is not None:
            when = when.tz_localize(None)
        f = self.state.features(h, a, comp, when)
        p = self.clf.predict_proba(pd.DataFrame([f])[self.clf.bts_features])[0]
        return float(p[0]), float(p[1]), float(p[2])


def get_model(region: str, processed_dir: str) -> Optional[PitModel]:
    """Fitted model for a region (rebuilt when its processed CSVs change)."""
    if not enabled() or not processed_dir or not os.path.isdir(processed_dir):
        return None
    fp = fingerprint(processed_dir)
    with _lock:
        cached = _models.get((region, processed_dir))
        if cached is not None and cached.fingerprint == fp:
            return cached
        try:
            model = PitModel(region, processed_dir)
        except Exception as exc:  # never break a prediction run
            print(f"[pit-model] {region}: build failed ({exc}); keeping the existing model", flush=True)
            return None
        _models[(region, processed_dir)] = model
        return model


# ---------------------------------------------------------------- frames
def _truthy(v) -> bool:
    return str(v or "").strip().lower() in {"1", "true", "yes"}


def _align_goals(h: float, a: float, outcome: str) -> tuple[float, float]:
    """Smallest nudge of predicted goals so the rounded score shows ``outcome``."""
    h, a = max(0.0, h), max(0.0, a)

    def shown(x, y):
        xi, yi = int(round(x)), int(round(y))
        return "H" if xi > yi else ("A" if yi > xi else "D")

    for _ in range(12):
        h, a = round(h, 2), round(a, 2)
        if shown(h, a) == outcome:
            return h, a
        if outcome == "H":
            h, a = h + 0.15, max(0.0, a - 0.05)
        elif outcome == "A":
            a, h = a + 0.15, max(0.0, h - 0.05)
        else:
            m = (h + a) / 2.0
            h = a = m
    hi, ai = int(round(h)), int(round(a))
    if outcome == "H" and hi <= ai:
        hi = ai + 1
    elif outcome == "A" and ai <= hi:
        ai = hi + 1
    elif outcome == "D":
        ai = hi
    return float(hi), float(ai)


def apply_to_frame(df, region: str, processed_dir: str, *, extra_sources: Iterable[tuple] = (),
                   date_cols: Iterable[str] = ("match_date",), log: bool = True):
    """Replace 1X2 probabilities with the point-in-time model where it applies.

    ``extra_sources`` are further ``(region, processed_dir)`` pairs tried for
    competitions the first source lacks (the extra pipeline also predicts the
    European leagues whose data lives in the Europe tree). Keeps each row's
    probability scale (decimal or percent). Schedule-only, neutral-site, cup
    and unknown-team rows are left untouched. When the favourite changes, the
    predicted goals are nudged so the shown score agrees. ``predicted_result``
    / odds / text are recomputed later by
    ``probability_calibration.calibrate_prediction_frame``.
    """
    if df is None or len(df) == 0 or not enabled():
        return df
    cols = ("prob_home", "prob_draw", "prob_away")
    if not all(c in df.columns for c in cols):
        return df
    models = [m for m in (get_model(r, d) for r, d in [(region, processed_dir), *extra_sources]) if m is not None]
    if not models:
        return df
    replaced = skipped = 0
    for idx, row in df.iterrows():
        try:
            vals = [float(row.get(c)) for c in cols]
        except (TypeError, ValueError):
            continue
        if not all(math.isfinite(v) for v in vals) or sum(vals) <= 0:
            continue
        if _truthy(row.get("schedule_only")) or _truthy(row.get("is_neutral_site")):
            skipped += 1
            continue
        date = None
        for c in date_cols:
            if c in df.columns and str(row.get(c) or "").strip():
                date = str(row.get(c))[:10]
                break
        p = None
        for model in models:
            if model.competition(row.get("competition")) is None:
                continue
            p = model.predict(row.get("home_team"), row.get("away_team"), row.get("competition"), date)
            break
        if p is None:
            skipped += 1
            continue
        scale = 100.0 if sum(vals) > 1.5 else 1.0
        for c, v in zip(cols, p):
            df.at[idx, c] = round(v * scale, 6)
        if "pred_home_goals" in df.columns and "pred_away_goals" in df.columns:
            try:
                hg, ag = float(row.get("pred_home_goals")), float(row.get("pred_away_goals"))
            except (TypeError, ValueError):
                hg = ag = float("nan")
            if math.isfinite(hg) and math.isfinite(ag):
                outcome = "HDA"[max(range(3), key=lambda i: p[i])]
                df.at[idx, "pred_home_goals"], df.at[idx, "pred_away_goals"] = _align_goals(hg, ag, outcome)
        replaced += 1
    if log:
        print(f"[pit-model] {region}: point-in-time 1X2 for {replaced} fixtures "
              f"({skipped} kept on the existing model)", flush=True)
    return df


# ---------------------------------------------------------------- backtest
def backtest(region: str, processed_dir: str, test_season: int, groups: Optional[Iterable[str]] = None,
             frame=None, cfg: Optional[dict] = None) -> dict:
    """Train on seasons before ``test_season``, score it. Returns metrics + frame.

    ``groups`` picks feature groups (default: the region's); ``frame`` reuses a
    prebuilt ``build_training_frame`` result; ``cfg`` overrides the region's
    ``REGION_CONFIG`` (its ``groups`` too, unless ``groups`` is given).
    """
    import numpy as np

    cfg = region_config(region) if cfg is None else dict(cfg)
    if frame is None:
        frame, _ = build_training_frame(load_matches(processed_dir), cfg, league_strength_for(processed_dir))
    feats = features_for(region, groups if groups is not None else cfg.get("groups", ("base",)))
    train = frame[(frame["season"] < test_season) & (frame["season"] >= test_season - TRAIN_SEASONS)]
    test = frame[frame["season"] == test_season].copy()
    if len(train) < 300 or test.empty:
        return {"n": 0}
    clf = _fit(train, LOGREG_C.get(region, DEFAULT_C), feats)
    probs = clf.predict_proba(test[feats])
    y = test["y"].map({"H": 0, "D": 1, "A": 2}).values
    ll = float(np.mean(-np.log(np.clip(probs[np.arange(len(y)), y], 1e-9, 1))))
    hit = float(np.mean(probs.argmax(1) == y))
    test["p_h"], test["p_d"], test["p_a"] = probs[:, 0], probs[:, 1], probs[:, 2]
    return {"n": int(len(test)), "log_loss": ll, "hit_rate": hit, "frame": test}


def pair_probs(region: str, processed_dir: str, home: str, away: str, competition: str,
               *, extra_sources: Iterable[tuple] = (), date=None) -> Optional[dict]:
    """``{"H","D","A"}`` for one pairing (league projections), or None when out of scope."""
    if not enabled():
        return None
    for r, d in [(region, processed_dir), *extra_sources]:
        model = get_model(r, d)
        if model is None or model.competition(competition) is None:
            continue
        p = model.predict(home, away, competition, date)
        if p is None:
            return None
        try:
            from shared import probability_calibration as _pc  # type: ignore
        except Exception:  # pragma: no cover - pipeline dirs on sys.path
            import probability_calibration as _pc  # type: ignore
        return _pc.finalize_probabilities({"H": p[0], "D": p[1], "A": p[2]})
    return None


def cache_tag() -> str:
    """Model tag for caches of match probabilities (empty when the model is off)."""
    return MODEL_VERSION if enabled() else ""
