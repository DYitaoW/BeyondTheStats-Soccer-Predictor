"""Pre-match predictions, model context loading, and data helpers."""
import csv
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import joblib
import numpy as np
import pandas as pd

import config
try:
    import competition_ids
except ImportError:
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import competition_ids
from competition_rules import canonical_team_name, make_match_sync_key
from math_utils import (
    _compute_clean_sheet,
    _compute_correct_score_dist,
    _compute_double_chance,
    _compute_first_to_score,
    _compute_total_goals_dist,
    _safe_float,
)
from team_utils import (
    TEAM_DB_TO_DISPLAY,
    _normalize_team_key,
    _team_name_for_db,
    _team_name_for_display,
    _to_float,
)

# Dynamic pipeline modules
if config.FILES_DIR not in sys.path:
    sys.path.insert(0, config.FILES_DIR)
if config.MLS_FILES_DIR not in sys.path:
    sys.path.insert(0, config.MLS_FILES_DIR)
if config.EXTRA_FILES_DIR not in sys.path:
    sys.path.insert(0, config.EXTRA_FILES_DIR)

# Website prediction modes. "womens" is NWSL + WSL: its own data, Team_Data,
# model and form index; men's modes never read women's data and vice versa.
PREDICTION_MODES = ("global", "mls", "extra", "womens")


def _load_module(module_name, file_path):
    """Dynamically import a module from a specific file path."""
    spec = importlib.util.spec_from_file_location(module_name, file_path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


pm_global = _load_module("predict_match_global", os.path.join(config.FILES_DIR, "Predict_Match.py"))
pm_mls = _load_module("predict_match_mls", os.path.join(config.MLS_FILES_DIR, "Predict_Match.py"))
pm_extra = _load_module("predict_match_extra", os.path.join(config.EXTRA_FILES_DIR, "Predict_Match.py"))
pm_womens = _load_module("predict_match_womens", os.path.join(config.WOMENS_FILES_DIR, "Predict_Match.py"))
uefa = _load_module("uefa_data_manager", os.path.join(config.FILES_DIR, "UEFA_Data_Manager.py"))

_h2h_form_cache: dict[str, tuple[float, tuple[dict, dict]]] = {}
_ctx_lock = threading.Lock()
_ctx_global = None
_ctx_mls = None
_ctx_extra = None
_ctx_womens = None
_static_predictions_cache = {}
_static_team_cache = {}
_last_pipeline_run = None

_LAST_5_FORM_CACHE: dict = {}
_LAST_5_FORM_CACHE_TIME: float = 0.0  # legacy; per-mode times live below
_LAST_5_FORM_CACHE_TIMES: dict = {}
# Settled results overlaid onto the CSV last-5 index (finished live games land
# in past_games immediately, Processed_Data CSVs only refresh nightly).
_LAST_5_OVERLAY_DAYS = 120
_STRENGTH_CACHE: dict = {}
_STRENGTH_CACHE_TIME: float = 0.0

class AveragedProbaClassifier:
    # Cache compatibility shim for previously pickled wrappers.
    def __init__(self, models):
        """Store underlying ensemble members and expose shared classes."""
        self.models = models
        self.classes_ = models[0].classes_

    def predict_proba(self, X):
        """Average probability outputs from all wrapped models."""
        matrices = [model.predict_proba(X) for model in self.models]
        return sum(matrices) / len(matrices)

    def predict(self, X):
        """Predict class labels from averaged probabilities."""
        avg = self.predict_proba(X)
        idx = avg.argmax(axis=1)
        return self.classes_[idx]

def _save_last_refresh() -> None:
    """Persist _last_pipeline_run to a file so it survives server restarts."""
    dt = _last_pipeline_run
    if dt is None:
        return
    try:
        os.makedirs(os.path.dirname(config.LAST_REFRESH_FILE), exist_ok=True)
        with open(config.LAST_REFRESH_FILE, "w") as f:
            json.dump({"last_refresh_utc": dt.isoformat()}, f)
    except Exception:
        pass


def _write_backend_run_status(ok: bool, trigger: str = "website") -> None:
    """Persist the finished-pipeline status the API serves (/api/pipeline/status)."""
    try:
        os.makedirs(os.path.dirname(config.BACKEND_RUN_STATUS_FILE), exist_ok=True)
        with open(config.BACKEND_RUN_STATUS_FILE, "w", encoding="utf-8") as f:
            json.dump({
                "finished_utc": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
                "return_code": 0 if ok else 1,
                "ok": ok,
                "trigger": trigger,
                "log_file": "",
            }, f, indent=2)
    except Exception:
        pass


def _load_last_refresh() -> datetime | None:
    """Load the persisted last-refresh timestamp from disk."""
    if not os.path.exists(config.LAST_REFRESH_FILE):
        return None
    try:
        with open(config.LAST_REFRESH_FILE, "r") as f:
            data = json.load(f)
        raw = data.get("last_refresh_utc", "")
        if raw:
            return datetime.fromisoformat(raw)
    except Exception:
        pass
    return None


def _save_last_data_refresh() -> None:
    """Persist the last data refresh timestamp (for any pipeline run)."""
    dt = datetime.now(ZoneInfo("America/New_York"))
    try:
        os.makedirs(os.path.dirname(config.LAST_DATA_REFRESH_FILE), exist_ok=True)
        with open(config.LAST_DATA_REFRESH_FILE, "w") as f:
            json.dump({"last_data_refresh_utc": dt.isoformat()}, f)
    except Exception:
        pass


def _load_last_data_refresh() -> datetime | None:
    """Load the persisted last data refresh timestamp from disk."""
    if not os.path.exists(config.LAST_DATA_REFRESH_FILE):
        return None
    try:
        with open(config.LAST_DATA_REFRESH_FILE, "r") as f:
            data = json.load(f)
        raw = data.get("last_data_refresh_utc", "")
        if raw:
            return datetime.fromisoformat(raw)
    except Exception:
        pass
    return None


# Initialize from persisted file so the timestamp survives server restarts.
_last_pipeline_run = _load_last_refresh()


def get_last_pipeline_run():
    """Return the in-memory last pipeline run timestamp."""
    return _last_pipeline_run


def set_last_pipeline_run(dt) -> None:
    """Update the in-memory last pipeline run timestamp (used by BackendServer)."""
    global _last_pipeline_run
    _last_pipeline_run = dt

class PredictorContext:
    pm: object
    clf: object
    result_label_encoder: object
    home_goal_reg: object
    away_goal_reg: object
    home_shot_reg: object
    away_shot_reg: object
    home_sot_reg: object
    away_sot_reg: object
    train_columns: pd.Index
    overall_teams: dict
    season_teams: dict
    head_to_head: dict
    current_form: dict
    league_strength: dict
    latest_season: str
    latest_start_year: int
    team_competition_map: dict
    available_teams: list
    market_value_data: dict

def _get_goal_prob(row, col_name):
    """Return goal probability from CSV column or compute from predicted goals."""
    val = row.get(col_name)
    if val is not None:
        try:
            f = float(val)
            if not pd.isna(f):
                return round(f, 6)
        except Exception:
            pass
    try:
        hg = float(row.get("pred_home_goals", 0))
        ag = float(row.get("pred_away_goals", 0))
    except Exception:
        return None
    try:
        probs = pm_global.compute_goal_probabilities(hg, ag)
        return round(float(probs.get(col_name, 0)), 6)
    except Exception:
        return None

def _build_last5_form_index(mode):
    """Build a cached index of last-5 matches per team for a given mode.
    
    Returns dict mapping team name (str) -> list of last-5 match dicts:
        {"opponent": str, "date": str, "result": str, "home_score": int,
         "away_score": int, "is_home": bool}
    """
    global _LAST_5_FORM_CACHE_TIME
    now = time.time()
    cache_key = mode
    cached = _LAST_5_FORM_CACHE.get(cache_key)
    if cached is not None and (now - _LAST_5_FORM_CACHE_TIMES.get(cache_key, 0.0)) < 300:
        return cached

    # Map mode to processed data directory
    mode_dirs = {
        "global": config.EUROPE_PROCESSED_DIR,
        "mls": config.MLS_PROCESSED_DIR,
        "extra": config.EXTRA_PROCESSED_DIR,
        "womens": config.WOMENS_PROCESSED_DIR,
    }
    processed_dir = mode_dirs.get(mode)
    team_matches = defaultdict(list)
    if not processed_dir or not os.path.exists(processed_dir):
        processed_dir = None

    # Walk CSVs and build team -> matches. Sort files descending so the latest
    # seasons are read first, and cap to the latest 3 files per league folder.
    for root, _, files in (os.walk(processed_dir) if processed_dir else ()):
        csv_files = [f for f in sorted(files, reverse=True) if f.endswith(".csv")][:3]
        for name in csv_files:
            path = os.path.join(root, name)
            comp = os.path.basename(root) or "Unknown"
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as f:
                    reader = csv.DictReader(f)
                    for r in reader:
                        home = str(r.get("HomeTeam", "")).strip()
                        away = str(r.get("AwayTeam", "")).strip()
                        if not home or not away:
                            continue
                        date_str = str(r.get("Date", ""))
                        result = str(r.get("FTR", ""))
                        try:
                            hg = int(float(r.get("FTHG", 0) or 0))
                            ag = int(float(r.get("FTAG", 0) or 0))
                        except (ValueError, TypeError):
                            continue
                        team_matches[home].append({
                            "opponent": away,
                            "date": date_str,
                            "result": result,
                            "home_score": hg,
                            "away_score": ag,
                            "is_home": True,
                            "venue": "home",
                            "competition": comp,
                        })
                        team_matches[away].append({
                            "opponent": home,
                            "date": date_str,
                            "result": "H" if result == "A" else ("A" if result == "H" else result),
                            "home_score": hg,
                            "away_score": ag,
                            "is_home": False,
                            "venue": "away",
                            "competition": comp,
                        })
            except Exception:
                continue

    # Overlay settled results (incl. games finished today via the live poller)
    # so form updates at the final whistle, not at the next pipeline run.
    _overlay_recent_settled_results(team_matches, womens=(mode == "womens"))

    # A completed match can never be dated after today (guards against
    # day/month-swapped pipeline dates and placeholder future rows).
    try:
        from shared.sqlite_store import _latest_completed_date_iso

        latest_date = _latest_completed_date_iso()
    except Exception:
        latest_date = "9999-12-31"
    for team in list(team_matches.keys()):
        team_matches[team] = [m for m in team_matches[team] if str(m.get("date", ""))[:10] <= latest_date]

    # Keep only last-5 per team, sorted by date descending. A team plays at
    # most once per day, so one entry per date removes CSV/ESPN duplicates
    # that spell the opponent differently.
    result_index = {}
    for team, matches in team_matches.items():
        matches.sort(key=lambda x: (x["date"], 1 if x.get("source") == "settled" else 0), reverse=True)
        by_date = []
        seen_dates = set()
        for m in matches:
            d = str(m.get("date", ""))[:10]
            if d in seen_dates:
                continue
            seen_dates.add(d)
            by_date.append(m)
            if len(by_date) >= 5:
                break
        result_index[team] = by_date

    _LAST_5_FORM_CACHE[cache_key] = result_index
    _LAST_5_FORM_CACHE_TIMES[cache_key] = now
    _LAST_5_FORM_CACHE_TIME = now
    return result_index


def _overlay_recent_settled_results(team_matches, womens: bool = False) -> None:
    """Append recent settled past_games rows to a team -> matches index.

    Entries use the same shape as the CSV index (``result`` is from the
    team's perspective: H = won, A = lost, D = draw) and are filed under the
    raw *and* canonical team names so lookups by either spelling see them.
    Only rows of one side are used: men's indexes never see women's results
    and the women's index never sees men's.
    """
    from shared.gender import is_womens_competition

    try:
        from shared import sqlite_store

        cutoff = (
            datetime.now(ZoneInfo("America/New_York")).date()
            - timedelta(days=_LAST_5_OVERLAY_DAYS)
        ).isoformat()
        rows = sqlite_store.load_past_games(from_date=cutoff)
    except Exception:
        return
    for p in rows:
        if not isinstance(p, dict):
            continue
        comp = str(p.get("competition", "")).strip()
        if "friendl" in comp.lower():
            continue
        if is_womens_competition(comp) != bool(womens):
            continue
        date_str = str(p.get("match_date_iso") or p.get("match_date") or "")[:10]
        home = str(p.get("home_team", "")).strip()
        away = str(p.get("away_team", "")).strip()
        if not date_str or not home or not away:
            continue
        hg = p.get("actual_home_goals") if p.get("actual_home_goals") is not None else p.get("home_score")
        ag = p.get("actual_away_goals") if p.get("actual_away_goals") is not None else p.get("away_score")
        try:
            hg = int(float(hg))
            ag = int(float(ag))
        except (TypeError, ValueError):
            continue
        ftr = "H" if hg > ag else ("A" if ag > hg else "D")
        c_home = str(p.get("canonical_home_team") or canonical_team_name(home, comp) or home)
        c_away = str(p.get("canonical_away_team") or canonical_team_name(away, comp) or away)
        opp_home, opp_away = home, away
        if womens:
            # WSL rows store bare club names; show the women's side ("Arsenal Women").
            from shared.gender import has_womens_team_marker

            opp_home = c_home if has_womens_team_marker(c_home) else home
            opp_away = c_away if has_womens_team_marker(c_away) else away
        home_entry = {
            "opponent": opp_away, "date": date_str, "result": ftr,
            "home_score": hg, "away_score": ag, "is_home": True,
            "venue": "home", "competition": comp, "source": "settled",
        }
        away_entry = {
            "opponent": opp_home, "date": date_str,
            "result": "H" if ftr == "A" else ("A" if ftr == "H" else "D"),
            "home_score": hg, "away_score": ag, "is_home": False,
            "venue": "away", "competition": comp, "source": "settled",
        }
        home_keys, away_keys = _form_index_keys(home, c_home, comp), _form_index_keys(away, c_away, comp)
        for key in home_keys:
            team_matches[key].append(dict(home_entry))
        for key in away_keys:
            team_matches[key].append(dict(away_entry))


def _form_index_keys(raw: str, canonical: str, competition: str) -> set:
    """Names a settled row is filed under in the last-5 index.

    Men's and women's sides never meet, so a women's result is filed only
    under women's names: a WSL row stores the bare club name ("Chelsea"),
    which used to put women's games into the men's Chelsea form.
    """
    from shared.gender import has_womens_team_marker, is_womens_competition

    names = {n for n in (raw, canonical) if n}
    if not is_womens_competition(competition):
        return {n for n in names if not has_womens_team_marker(n)}
    # Women's rows only reach the women's index, so the bare spelling is safe
    # there (NWSL and "London City Lionesses" carry no marker); the " Women"
    # spelling matches WSL CSV / pipeline names.
    out = set(names)
    for n in names:
        if not has_womens_team_marker(n):
            out.add(f"{n} Women")
    return out


def _last5_for(form_index: dict, *names) -> list:
    """Merge last-5 entries for every spelling of a team (raw + canonical)."""
    merged = []
    seen_dates = set()
    pools = [form_index.get(n) or [] for n in dict.fromkeys(n for n in names if n)]
    for m in sorted((m for pool in pools for m in pool), key=lambda x: str(x.get("date", "")), reverse=True):
        d = str(m.get("date", ""))[:10]
        if d in seen_dates:
            continue
        seen_dates.add(d)
        merged.append(m)
        if len(merged) >= 5:
            break
    return merged


def clear_team_form_caches() -> None:
    """Drop last-5, recent-match, and upcoming rows caches (called when a match finishes)."""
    _LAST_5_FORM_CACHE.clear()
    _LAST_5_FORM_CACHE_TIMES.clear()
    _RECENT_MATCHES_CACHE.clear()
    clear_upcoming_rows_cache()


def _build_strength_index(mode):
    """Build cached attack/defence strength ratings per team for a mode.
    
    Returns dict mapping team name -> {"attack_rating": float, "defence_rating": float}.
    Ratings are relative to league average (1.0 = average).
    Computed from current_form.json when available.
    """
    global _STRENGTH_CACHE_TIME
    now = time.time()
    cache_key = f"strength_{mode}"
    cached = _STRENGTH_CACHE.get(cache_key)
    if cached and (now - _STRENGTH_CACHE_TIME) < 300:
        return cached

    # Map mode to Predict_Match module and TEAM_DATA_DIR
    mode_info = {
        "global": (pm_global, "global"),
        "mls": (pm_mls, "mls"),
        "extra": (pm_extra, "extra"),
        "womens": (pm_womens, "womens"),
    }
    entry = mode_info.get(mode)
    if not entry:
        _STRENGTH_CACHE[cache_key] = {}
        _STRENGTH_CACHE_TIME = now
        return {}

    pm_mod, _ = entry
    form_path = os.path.join(pm_mod.TEAM_DATA_DIR, "current_form.json")
    try:
        current_form = pm_mod.load_json_if_exists(form_path) or {}
    except Exception:
        current_form = {}

    teams_data = current_form.get("teams", {}) if isinstance(current_form, dict) else {}
    if not teams_data:
        _STRENGTH_CACHE[cache_key] = {}
        _STRENGTH_CACHE_TIME = now
        return {}

    # Compute league averages for goals for and against
    gf_vals = [t.get("avg_goals_for_last_10", 0) or 0 for t in teams_data.values() if isinstance(t, dict)]
    ga_vals = [t.get("avg_goals_against_last_10", 0) or 0 for t in teams_data.values() if isinstance(t, dict)]
    avg_gf = (sum(gf_vals) / len(gf_vals)) if gf_vals else 1.0
    avg_ga = (sum(ga_vals) / len(ga_vals)) if ga_vals else 1.0
    if avg_gf <= 0:
        avg_gf = 1.0
    if avg_ga <= 0:
        avg_ga = 1.0

    result = {}
    for team, stats in teams_data.items():
        if not isinstance(stats, dict):
            continue
        gf = stats.get("avg_goals_for_last_10", 0) or 0
        ga = stats.get("avg_goals_against_last_10", 0) or 0
        result[team] = {
            "attack_rating": round(float(gf) / avg_gf, 4),
            "defence_rating": round(float(ga) / avg_ga, 4),
        }

    _STRENGTH_CACHE[cache_key] = result
    _STRENGTH_CACHE_TIME = now
    return result

def _load_static_predictions(path):
    if not path or not os.path.exists(path):
        return {}, set()
    try:
        df = pd.read_csv(path)
    except Exception:
        return {}, set()
    if df.empty:
        return {}, set()

    lower_cols = {str(col).strip().lower(): col for col in df.columns}
    def find_col(*names):
        for name in names:
            col = lower_cols.get(name)
            if col is not None:
                return col
        return None

    home_col = find_col("home_team", "hometeam", "home")
    away_col = find_col("away_team", "awayteam", "away")
    if home_col is None or away_col is None:
        return {}, set()

    comp_col = find_col("competition", "league")
    result_col = find_col("predicted_result", "prediction", "result")
    ph_col = find_col("prob_home", "prob_h", "home_prob")
    pd_col = find_col("prob_draw", "prob_d", "draw_prob")
    pa_col = find_col("prob_away", "prob_a", "away_prob")
    hg_col = find_col("pred_home_goals", "home_goals")
    ag_col = find_col("pred_away_goals", "away_goals")
    hs_col = find_col("pred_home_shots", "home_shots")
    as_col = find_col("pred_away_shots", "away_shots")
    hst_col = find_col("pred_home_sot", "home_sot")
    ast_col = find_col("pred_away_sot", "away_sot")

    lookup = {}
    teams = set()
    for _, row in df.iterrows():
        home_raw = row.get(home_col)
        away_raw = row.get(away_col)
        home = str(home_raw or "").strip()
        away = str(away_raw or "").strip()
        if not home or not away:
            continue
        key = (_normalize_team_key(home), _normalize_team_key(away))
        record = {
            "home_team": home,
            "away_team": away,
            "competition": str(row.get(comp_col, "")).strip() if comp_col else "",
            "predicted_result": str(row.get(result_col, "")).strip().upper() if result_col else "",
            "prob_home": _to_float(row.get(ph_col)) if ph_col else 0.0,
            "prob_draw": _to_float(row.get(pd_col)) if pd_col else 0.0,
            "prob_away": _to_float(row.get(pa_col)) if pa_col else 0.0,
            "pred_home_goals": _to_float(row.get(hg_col)) if hg_col else 0.0,
            "pred_away_goals": _to_float(row.get(ag_col)) if ag_col else 0.0,
            "pred_home_shots": _to_float(row.get(hs_col)) if hs_col else 0.0,
            "pred_away_shots": _to_float(row.get(as_col)) if as_col else 0.0,
            "pred_home_sot": _to_float(row.get(hst_col)) if hst_col else 0.0,
            "pred_away_sot": _to_float(row.get(ast_col)) if ast_col else 0.0,
        }
        hg = record.get("pred_home_goals", 0.0)
        ag = record.get("pred_away_goals", 0.0)
        try:
            goal_probs = pm_global.compute_goal_probabilities(float(hg), float(ag))
        except Exception:
            goal_probs = {}
        for gp_key in ["prob_home_goals_0", "prob_home_goals_1plus", "prob_home_goals_2plus",
                        "prob_away_goals_0", "prob_away_goals_1plus", "prob_away_goals_2plus",
                        "prob_both_score", "prob_over_1_5", "prob_over_2_5", "prob_over_3_5"]:
            record[gp_key] = goal_probs.get(gp_key, None)
        lookup[key] = record
        teams.add(home)
        teams.add(away)

    return lookup, teams


def _get_static_predictions(mode):
    if mode == "mls":
        path = config.STATIC_PREDICTIONS_MLS_FILE
    elif mode == "extra":
        path = config.STATIC_PREDICTIONS_EXTRA_FILE
    elif mode == "womens":
        path = config.STATIC_PREDICTIONS_WOMENS_FILE
    else:
        path = config.STATIC_PREDICTIONS_GLOBAL_FILE
    if not path or not os.path.exists(path):
        return {}, set()
    mtime = os.path.getmtime(path)
    if config.STATIC_PREDICTIONS_CACHE:
        cache = _static_predictions_cache.get(mode)
        if cache and cache.get("path") == path and cache.get("mtime") == mtime:
            return cache["lookup"], cache["teams"]

    lookup, teams = _load_static_predictions(path)
    if config.STATIC_PREDICTIONS_CACHE:
        _static_predictions_cache[mode] = {"path": path, "mtime": mtime, "lookup": lookup, "teams": teams}
    return lookup, teams


def _load_teams_from_team_data(pm_mod):
    overall = pm_mod.load_json_if_exists(os.path.join(pm_mod.TEAM_DATA_DIR, "overall_teams.json")) or {}
    teams = []
    if isinstance(overall, dict):
        teams = list(overall.keys())
    if not teams:
        season_teams = pm_mod.load_json_if_exists(os.path.join(pm_mod.TEAM_DATA_DIR, "season_teams.json")) or {}
        if isinstance(season_teams, dict):
            for season_map in season_teams.values():
                if isinstance(season_map, dict):
                    teams.extend(list(season_map.keys()))
    return sorted({str(team).strip() for team in teams if str(team).strip()})


def _load_h2h_and_form(pm_mod, use_cache=True):
    """Load head-to-head + current-form maps for one predictor mode.

    Prefers on-disk ``head_to_head.json`` / ``current_form.json`` so the
    ``/api/h2h`` path stays fast. Only falls back to scanning processed
    training CSVs when those JSON files are missing or invalid.
    """
    cache_key = pm_mod.TEAM_DATA_DIR
    h2h_path = os.path.join(pm_mod.TEAM_DATA_DIR, "head_to_head.json")
    form_path = os.path.join(pm_mod.TEAM_DATA_DIR, "current_form.json")

    def _mtime_sum():
        total = 0.0
        for path in (h2h_path, form_path):
            try:
                total += os.path.getmtime(path)
            except Exception:
                pass
        return total

    if use_cache and cache_key in _h2h_form_cache:
        mtime_sum, result = _h2h_form_cache[cache_key]
        if _mtime_sum() == mtime_sum:
            return result

    head_to_head = pm_mod.load_json_if_exists(h2h_path)
    current_form = pm_mod.load_json_if_exists(form_path)

    json_ok = (
        isinstance(head_to_head, dict)
        and isinstance(current_form, dict)
        and isinstance(current_form.get("teams"), dict)
    )
    if json_ok:
        try:
            head_to_head = pm_mod.replace_nan_with_sentinel(head_to_head)
            current_form = pm_mod.replace_nan_with_sentinel(current_form)
        except Exception:
            pass
        result = (head_to_head or {}, current_form)
        if use_cache:
            _h2h_form_cache[cache_key] = (_mtime_sum(), result)
        return result

    # Slow path: rebuild from processed matches when JSON is missing/invalid.
    try:
        matches, season_files = pm_mod.load_training_matches(pm_mod.PROCESSED_DIR)
    except (ValueError, FileNotFoundError, OSError):
        result = (head_to_head or {}, current_form if isinstance(current_form, dict) else {"teams": {}})
        if use_cache:
            _h2h_form_cache[cache_key] = (_mtime_sum(), result)
        return result

    dynamic_form = pm_mod.build_dynamic_form_from_matches(matches)

    if (
        head_to_head is None
        or current_form is None
        or not isinstance(head_to_head, dict)
        or not isinstance(current_form, dict)
    ):
        _, _, head_to_head, current_form = pm_mod.build_fallback_data(matches, season_files)

    try:
        head_to_head = pm_mod.replace_nan_with_sentinel(head_to_head)
        current_form = pm_mod.replace_nan_with_sentinel(current_form)
    except Exception:
        pass

    if not isinstance(current_form, dict):
        current_form = {"teams": {}}
    if "teams" not in current_form or not isinstance(current_form["teams"], dict):
        current_form["teams"] = {}

    current_form_teams = current_form["teams"]
    for team, stats in dynamic_form.items():
        if team not in current_form_teams or not isinstance(current_form_teams.get(team), dict):
            current_form_teams[team] = stats
            continue

        for key, value in stats.items():
            if key not in current_form_teams[team] or current_form_teams[team][key] is None:
                current_form_teams[team][key] = value

    result = (head_to_head or {}, current_form)
    if use_cache:
        _h2h_form_cache[cache_key] = (_mtime_sum(), result)
    return result

def _load_context(pm_mod):
    """Load cached model bundle and supporting team data for one predictor mode."""
    matches, season_files = pm_mod.load_training_matches(pm_mod.PROCESSED_DIR)

    if not os.path.exists(pm_mod.MODEL_CACHE):
        raise FileNotFoundError(
            f"Model cache not found at {pm_mod.MODEL_CACHE}. Run Predict_Match.py once first."
        )

    bundle = joblib.load(pm_mod.MODEL_CACHE)
    fingerprint = pm_mod.data_fingerprint(season_files)
    if bundle.get("fingerprint") != fingerprint:
        print(f"[predictions] Model cache fingerprint mismatch; using cached models (full retrain runs Tue/Fri)")

    overall_teams = pm_mod.load_json_if_exists(os.path.join(pm_mod.TEAM_DATA_DIR, "overall_teams.json"))
    season_teams = pm_mod.load_json_if_exists(os.path.join(pm_mod.TEAM_DATA_DIR, "season_teams.json"))
    head_to_head = pm_mod.load_json_if_exists(os.path.join(pm_mod.TEAM_DATA_DIR, "head_to_head.json"))
    current_form = pm_mod.load_json_if_exists(os.path.join(pm_mod.TEAM_DATA_DIR, "current_form.json"))
    league_strength = pm_mod.load_json_if_exists(os.path.join(pm_mod.TEAM_DATA_DIR, "league_strength.json")) or {}
    market_value_data = pm_mod.load_json_if_exists(
        os.path.join(pm_mod.TEAM_DATA_DIR, "mls_squad_values.json")
    ) or {}
    if not market_value_data or not market_value_data.get("teams"):
        try:
            from shared import sqlite_store
            db_squad = sqlite_store.load_squad_values(competition="United States/MLS")
            if db_squad and db_squad.get("teams"):
                market_value_data = db_squad
        except Exception:
            pass
    dynamic_form = pm_mod.build_dynamic_form_from_matches(matches)

    if (
        overall_teams is None
        or season_teams is None
        or head_to_head is None
        or current_form is None
        or not isinstance(overall_teams, dict)
        or len(overall_teams) == 0
    ):
        overall_teams, season_teams, head_to_head, current_form = pm_mod.build_fallback_data(matches, season_files)

    overall_teams = pm_mod.replace_nan_with_sentinel(overall_teams)
    season_teams = pm_mod.replace_nan_with_sentinel(season_teams)
    head_to_head = pm_mod.replace_nan_with_sentinel(head_to_head)
    current_form = pm_mod.replace_nan_with_sentinel(current_form)
    league_strength = pm_mod.replace_nan_with_sentinel(league_strength)

    if not isinstance(current_form, dict):
        current_form = {"teams": {}}
    if "teams" not in current_form or not isinstance(current_form["teams"], dict):
        current_form["teams"] = {}
    current_form_teams = current_form["teams"]
    for team, stats in dynamic_form.items():
        if team not in current_form_teams or not isinstance(current_form_teams.get(team), dict):
            current_form_teams[team] = stats
            continue
        existing = current_form_teams[team]
        for key, value in stats.items():
            if key not in existing or existing.get(key) in (None, "", 0, 0.0):
                existing[key] = value

    team_competition_map = {}
    for _, row in matches.iterrows():
        team_competition_map[row["HomeTeam"]] = row["competition"]
        team_competition_map[row["AwayTeam"]] = row["competition"]

    latest_season = season_files[-1].replace(".csv", "")
    csv_latest_year = max(pm_mod.parse_start_year_from_key(key) for key in season_teams.keys())
    latest_start_year = max(csv_latest_year, pm_mod.expected_current_latest_start_year())
    available_teams = sorted(set(matches["HomeTeam"].dropna()) | set(matches["AwayTeam"].dropna()))

    return PredictorContext(
        pm=pm_mod,
        clf=bundle["clf"],
        result_label_encoder=bundle["result_label_encoder"],
        home_goal_reg=bundle["home_goal_reg"],
        away_goal_reg=bundle["away_goal_reg"],
        home_shot_reg=bundle["home_shot_reg"],
        away_shot_reg=bundle["away_shot_reg"],
        home_sot_reg=bundle["home_sot_reg"],
        away_sot_reg=bundle["away_sot_reg"],
        train_columns=bundle["train_columns"],
        overall_teams=overall_teams,
        season_teams=season_teams,
        head_to_head=head_to_head,
        current_form=current_form,
        league_strength=league_strength,
        latest_season=latest_season,
        latest_start_year=latest_start_year,
        team_competition_map=team_competition_map,
        available_teams=available_teams,
        market_value_data=market_value_data,
    )


def _latest_season_for_competition(season_teams, competition, fallback, parse_start_year):
    """Return latest season key for competition or fallback when unknown."""
    competition = str(competition or "").strip()
    if not competition:
        return fallback
    best_key = None
    best_year = -1
    prefix = f"{competition}/"
    for season_key in season_teams.keys():
        if not str(season_key).startswith(prefix):
            continue
        year = parse_start_year(season_key)
        if year > best_year:
            best_year = year
            best_key = season_key
    return best_key or fallback


def pm_for_mode(mode):
    """Predict_Match module for a website prediction mode."""
    return {"mls": pm_mls, "extra": pm_extra, "womens": pm_womens}.get(str(mode or "").strip().lower(), pm_global)


_WOMENS_ROSTER_CACHE: dict = {}


def womens_team_names() -> set:
    """Lower-cased names on the women's pipeline roster (NWSL + WSL)."""
    path = os.path.join(pm_womens.TEAM_DATA_DIR, "overall_teams.json")
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return set()
    if _WOMENS_ROSTER_CACHE.get("mtime") != mtime:
        names = {str(t).strip().lower() for t in _load_teams_from_team_data(pm_womens)}
        _WOMENS_ROSTER_CACHE.update(mtime=mtime, names=names)
    return _WOMENS_ROSTER_CACHE.get("names", set())


def is_womens_team(name, competition: str = "") -> bool:
    """True for a women's side: women's competition, "Women" marker, or on the women's roster."""
    from shared.gender import is_womens_query

    text = str(name or "").strip()
    if is_womens_query(text, competition):
        return True
    if not text:
        return False
    low = text.lower()
    roster = womens_team_names()
    if low in roster:
        return True
    canon = str(canonical_team_name(text) or "").strip().lower()
    return bool(canon) and canon in roster and not has_mens_team(text)


def has_mens_team(name) -> bool:
    """True when ``name`` is on any men's roster (global / MLS / extra)."""
    low = str(name or "").strip().lower()
    if not low:
        return False
    for pm_mod in (pm_global, pm_mls, pm_extra):
        key = f"mens:{pm_mod.TEAM_DATA_DIR}"
        path = os.path.join(pm_mod.TEAM_DATA_DIR, "overall_teams.json")
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            continue
        cached = _WOMENS_ROSTER_CACHE.get(key)
        if not cached or cached[0] != mtime:
            cached = (mtime, {str(t).strip().lower() for t in _load_teams_from_team_data(pm_mod)})
            _WOMENS_ROSTER_CACHE[key] = cached
        if low in cached[1]:
            return True
    return False


def resolve_prediction_mode(mode, *teams, competition: str = "") -> str:
    """Website mode for a request: women's teams always use the women's mode.

    Men's and women's sides never play each other, so a women's team is never
    looked up in a men's model, form or H2H file (and vice versa).
    """
    mode = str(mode or "global").strip().lower()
    if mode not in PREDICTION_MODES:
        mode = "global"
    named = [t for t in teams if str(t or "").strip()]
    if named and any(is_womens_team(t, competition) for t in named):
        return "womens"
    if mode == "womens" and named and not any(is_womens_team(t, competition) for t in named):
        return "global"
    return mode


def _utc_to_et(utc_str):
    """Convert a UTC datetime string to ET; return empty string on failure."""
    try:
        if not utc_str:
            return ""
        from shared.fast_dates import parse_utc
        dt = parse_utc(str(utc_str))
        if dt is None:
            return ""
        return dt.astimezone(ZoneInfo("America/New_York")).strftime("%Y-%m-%dT%H:%M:%S%z")
    except Exception:
        return ""

def get_context(mode="global"):
    """Return lazily initialized prediction context for global or MLS mode."""
    global _ctx_global, _ctx_mls, _ctx_extra, _ctx_womens
    if mode == "womens":
        if _ctx_womens is None:
            with _ctx_lock:
                if _ctx_womens is None:
                    _ctx_womens = _load_context(pm_womens)
        return _ctx_womens
    if mode == "mls":
        if _ctx_mls is None:
            with _ctx_lock:
                if _ctx_mls is None:
                    _ctx_mls = _load_context(pm_mls)
        return _ctx_mls
    if mode == "extra":
        if _ctx_extra is None:
            with _ctx_lock:
                if _ctx_extra is None:
                    _ctx_extra = _load_context(pm_extra)
        return _ctx_extra

    if _ctx_global is None:
        with _ctx_lock:
            if _ctx_global is None:
                _ctx_global = _load_context(pm_global)
    return _ctx_global


def _predict(home_raw, away_raw, mode="global"):
    """Run a single match prediction and return probabilities plus stat projections."""
    if config.STATIC_PREDICTIONS:
        lookup, _ = _get_static_predictions(mode)
        key = (_normalize_team_key(home_raw), _normalize_team_key(away_raw))
        record = lookup.get(key)
        if not record:
            raise ValueError("Prediction not available in static data.")
        prediction = record.get("predicted_result") or ""
        if prediction not in {"H", "D", "A"}:
            probs = {"H": record.get("prob_home", 0.0), "D": record.get("prob_draw", 0.0), "A": record.get("prob_away", 0.0)}
            prediction = max(probs, key=probs.get)
        home_display = _team_name_for_display(record["home_team"])
        away_display = _team_name_for_display(record["away_team"])
        return {
            "home_team": home_display,
            "away_team": away_display,
            "competition": record.get("competition") or "",
            "predicted_result": prediction,
            "winner_label": {"H": f"{home_display} win", "D": "Draw", "A": f"{away_display} win"}[prediction],
            "prob_home": round(_to_float(record.get("prob_home", 0.0)) * 100, 3),
            "prob_draw": round(_to_float(record.get("prob_draw", 0.0)) * 100, 3),
            "prob_away": round(_to_float(record.get("prob_away", 0.0)) * 100, 3),
            "pred_home_goals": int(round(_to_float(record.get("pred_home_goals", 0.0)))),
            "pred_away_goals": int(round(_to_float(record.get("pred_away_goals", 0.0)))),
            "pred_home_shots": round(_to_float(record.get("pred_home_shots", 0.0)), 2),
            "pred_away_shots": round(_to_float(record.get("pred_away_shots", 0.0)), 2),
            "pred_home_sot": round(_to_float(record.get("pred_home_sot", 0.0)), 2),
            "pred_away_sot": round(_to_float(record.get("pred_away_sot", 0.0)), 2),
            "prob_home_goals_0": _get_goal_prob(record, "prob_home_goals_0"),
            "prob_home_goals_1plus": _get_goal_prob(record, "prob_home_goals_1plus"),
            "prob_home_goals_2plus": _get_goal_prob(record, "prob_home_goals_2plus"),
            "prob_away_goals_0": _get_goal_prob(record, "prob_away_goals_0"),
            "prob_away_goals_1plus": _get_goal_prob(record, "prob_away_goals_1plus"),
            "prob_away_goals_2plus": _get_goal_prob(record, "prob_away_goals_2plus"),
            "prob_both_score": _get_goal_prob(record, "prob_both_score"),
            "prob_over_1_5": _get_goal_prob(record, "prob_over_1_5"),
            "prob_over_2_5": _get_goal_prob(record, "prob_over_2_5"),
            "prob_over_3_5": _get_goal_prob(record, "prob_over_3_5"),
            "correct_score_dist": _compute_correct_score_dist(
                record.get("pred_home_goals"), record.get("pred_away_goals"),
            ),
            "double_chance": _compute_double_chance(
                _to_float(record.get("prob_home", 0.0)),
                _to_float(record.get("prob_draw", 0.0)),
                _to_float(record.get("prob_away", 0.0)),
            ),
        }

    ctx = get_context(mode)
    pm = ctx.pm
    home_input = _team_name_for_db(home_raw)
    away_input = _team_name_for_db(away_raw)
    home_team = pm.resolve_team_name(home_input, ctx.available_teams)
    away_team = pm.resolve_team_name(away_input, ctx.available_teams)
    if not home_team or not away_team:
        raise ValueError("One or both team names were not recognized.")
    if home_team == away_team:
        raise ValueError("Home and away teams must be different.")

    home_comp = str(ctx.team_competition_map.get(home_team, "")).strip()
    away_comp = str(ctx.team_competition_map.get(away_team, "")).strip()
    competition_hint = home_comp if home_comp and home_comp == away_comp else (home_comp or away_comp)
    competition_fallback = _latest_season_for_competition(
        ctx.season_teams,
        competition_hint,
        ctx.latest_season,
        pm.parse_start_year_from_key,
    )
    prediction_season = pm.choose_season_for_teams(home_team, away_team, ctx.season_teams, competition_fallback)
    competition_key = os.path.dirname(prediction_season).replace("\\", "/") or "Unknown"
    feature_competition = competition_hint or competition_key
    prediction_start_year = pm.parse_start_year_from_key(prediction_season)
    season_coeff = pm.season_recency_coefficient(ctx.latest_start_year, prediction_start_year)
    home_comp = ctx.team_competition_map.get(home_team, feature_competition)
    away_comp = ctx.team_competition_map.get(away_team, feature_competition)

    match_input = pm.build_match_input(home_team, away_team)
    X_match = pm.build_features(
        match_input,
        prediction_season,
        feature_competition,
        season_coeff,
        ctx.overall_teams,
        ctx.season_teams,
        ctx.head_to_head,
        ctx.current_form,
        ctx.league_strength,
        home_competition_override=home_comp,
        away_competition_override=away_comp,
    )
    X_match = pd.get_dummies(X_match, columns=["competition"], dtype=float)
    X_match = X_match.reindex(columns=ctx.train_columns, fill_value=0.0)

    probabilities = {"H": 0.0, "D": 0.0, "A": 0.0}
    proba_values = ctx.clf.predict_proba(X_match)[0]
    for idx, encoded_label in enumerate(ctx.clf.classes_):
        label = ctx.result_label_encoder.inverse_transform([encoded_label])[0]
        probabilities[label] = float(proba_values[idx])
    if mode == "mls":
        home_league_strength = float(ctx.league_strength.get(home_comp, 0.85))
        away_league_strength = float(ctx.league_strength.get(away_comp, 0.85))
        probabilities, _, _ = pm.apply_league_strength_adjustment(
            probabilities, home_league_strength, away_league_strength
        )

        home_adv_shift = pm.mls_home_advantage_shift(home_team, prediction_season, ctx.season_teams)
        transfer = min(home_adv_shift, probabilities.get("A", 0.0))
        probabilities["H"] = max(0.0, probabilities.get("H", 0.0) + transfer)
        probabilities["A"] = max(0.0, probabilities.get("A", 0.0) - transfer)
        total_prob = probabilities.get("H", 0.0) + probabilities.get("D", 0.0) + probabilities.get("A", 0.0)
        if total_prob > 0:
            probabilities["H"] /= total_prob
            probabilities["D"] /= total_prob
            probabilities["A"] /= total_prob

        market_shift, _, _ = pm.market_value_probability_shift(
            home_team, away_team, ctx.market_value_data
        )
        if market_shift != 0.0:
            if market_shift > 0:
                transfer = min(market_shift, probabilities.get("A", 0.0))
                probabilities["H"] += transfer
                probabilities["A"] -= transfer
            else:
                transfer = min(abs(market_shift), probabilities.get("H", 0.0))
                probabilities["A"] += transfer
                probabilities["H"] -= transfer
            total_prob = probabilities.get("H", 0.0) + probabilities.get("D", 0.0) + probabilities.get("A", 0.0)
            if total_prob > 0:
                probabilities["H"] /= total_prob
                probabilities["D"] /= total_prob
                probabilities["A"] /= total_prob

        probabilities = pm.apply_home_advantage_boost(probabilities)
        probabilities = pm.reduce_draw_probability(probabilities)
        seed = pm.prediction_randomizer_seed(home_team, away_team, feature_competition, prediction_season)
        probabilities = pm.apply_probability_randomizer(
            probabilities,
            pm.MLS_RANDOMIZER_MAX_DELTA,
            seed=seed,
        )
    else:
        probabilities = pm.reduce_draw_probability(probabilities)
        seed = pm.prediction_randomizer_seed(home_team, away_team, feature_competition, prediction_season)
        max_delta = getattr(pm, "EU_RANDOMIZER_MAX_DELTA", None)
        if max_delta is None:
            max_delta = getattr(pm, "MLS_RANDOMIZER_MAX_DELTA", 0.12)
        probabilities = pm.apply_probability_randomizer(
            probabilities,
            max_delta,
            seed=seed,
        )

    prediction = max(probabilities, key=probabilities.get)
    home_goals = max(0.0, float(ctx.home_goal_reg.predict(X_match)[0]))
    away_goals = max(0.0, float(ctx.away_goal_reg.predict(X_match)[0]))
    home_shots = max(0.0, float(ctx.home_shot_reg.predict(X_match)[0]))
    away_shots = max(0.0, float(ctx.away_shot_reg.predict(X_match)[0]))
    home_sot = max(0.0, float(ctx.home_sot_reg.predict(X_match)[0]))
    away_sot = max(0.0, float(ctx.away_sot_reg.predict(X_match)[0]))

    home_display = _team_name_for_display(home_team)
    away_display = _team_name_for_display(away_team)

    goal_probs = pm.compute_goal_probabilities(home_goals, away_goals)
    aligned_home, aligned_away = pm.align_predicted_score(home_goals, away_goals, prediction)

    return {
        "home_team": home_display,
        "away_team": away_display,
        "competition": home_comp if home_comp == away_comp else f"{home_comp} vs {away_comp}",
        "predicted_result": prediction,
        "winner_label": {"H": f"{home_display} win", "D": "Draw", "A": f"{away_display} win"}[prediction],
        "prob_home": round(probabilities["H"] * 100, 3),
        "prob_draw": round(probabilities["D"] * 100, 3),
        "prob_away": round(probabilities["A"] * 100, 3),
        "pred_home_goals": int(round(home_goals)),
        "pred_away_goals": int(round(away_goals)),
        "pred_home_shots": round(home_shots, 2),
        "pred_away_shots": round(away_shots, 2),
        "pred_home_sot": round(home_sot, 2),
        "pred_away_sot": round(away_sot, 2),
        "prob_home_goals_0": round(goal_probs.get("prob_home_goals_0", 0), 6),
        "prob_home_goals_1plus": round(goal_probs.get("prob_home_goals_1plus", 0), 6),
        "prob_home_goals_2plus": round(goal_probs.get("prob_home_goals_2plus", 0), 6),
        "prob_away_goals_0": round(goal_probs.get("prob_away_goals_0", 0), 6),
        "prob_away_goals_1plus": round(goal_probs.get("prob_away_goals_1plus", 0), 6),
        "prob_away_goals_2plus": round(goal_probs.get("prob_away_goals_2plus", 0), 6),
        "prob_both_score": round(goal_probs.get("prob_both_score", 0), 6),
        "prob_over_1_5": round(goal_probs.get("prob_over_1_5", 0), 6),
        "prob_over_2_5": round(goal_probs.get("prob_over_2_5", 0), 6),
        "prob_over_3_5": round(goal_probs.get("prob_over_3_5", 0), 6),
        "correct_score_dist": _compute_correct_score_dist(home_goals, away_goals),
        "double_chance": _compute_double_chance(
            probabilities.get("H", 0), probabilities.get("D", 0), probabilities.get("A", 0),
        ),
    }

def _winner_label(code, home_team, away_team):
    """Convert H/D/A code to a display winner label."""
    code = str(code).strip().upper()
    if code == "H":
        return f"{home_team}"
    if code == "A":
        return f"{away_team}"
    return "Draw"


def _format_percent_value(value):
    """Format percent values and clamp tiny non-zero values to '<1'."""
    try:
        v = float(value)
    except Exception:
        return "0"
    if 0.0 < v < 1.0:
        return "<1"
    return f"{v:.1f}"


def _prediction_quality_message(quality: str) -> str:
    messages = {
        "prediction": "",
        "provisional": "",
        "fallback": "Fallback league averages used for unmapped cup teams.",
        "no_prediction": "No model prediction available for this fixture.",
    }
    return messages.get(quality, "")


def _row_has_model_prediction(row, schedule_only: bool = False) -> bool:
    if schedule_only:
        return False
    predicted = str(row.get("predicted_result", "")).strip().upper()
    if predicted not in {"H", "D", "A"}:
        return False
    try:
        total_prob = (
            float(row.get("prob_home") or 0)
            + float(row.get("prob_draw") or 0)
            + float(row.get("prob_away") or 0)
        )
    except (TypeError, ValueError):
        return False
    return total_prob > 0.001


def _infer_prediction_quality(row, schedule_only: bool = False) -> tuple[str, str]:
    stored = str(row.get("prediction_quality", "")).strip().lower()
    if stored in {"prediction", "provisional", "fallback", "no_prediction"}:
        return stored, _prediction_quality_message(stored)

    if schedule_only or not _row_has_model_prediction(row, schedule_only=False):
        return "no_prediction", _prediction_quality_message("no_prediction")

    home_disp = str(row.get("display_home_team") or row.get("home_team") or "")
    away_disp = str(row.get("display_away_team") or row.get("away_team") or "")
    if "(P)" in home_disp or "(P)" in away_disp:
        return "provisional", _prediction_quality_message("provisional")

    reasoning = str(row.get("probability_reasoning") or "").lower()
    if any(token in reasoning for token in ("unknown team", "unmapped", "not in database", "schedule only")):
        return "no_prediction", _prediction_quality_message("no_prediction")

    return "prediction", ""


def _live_updates_eligible(competition: str, schedule_only: bool = False) -> bool:
    if schedule_only:
        return False
    comp = str(competition or "").strip()
    if not comp:
        return False
    return config.resolve_live_competition(comp) is not None


def _build_live_games_index() -> tuple[dict[tuple[str, str, str], dict], dict[str, dict], dict[str, dict]]:
    """Index in-memory live games by team pair, ESPN match_id, and sync_key."""
    try:
        from competition_rules import canonical_team_name, make_match_sync_key
        from live_prediction import _normalize_team_for_live
        from live_poller import _live_scores, _live_scores_lock, _stamp_game_sync_fields
    except Exception:
        return {}, {}, {}

    team_index: dict[tuple[str, str, str], dict] = {}
    id_index: dict[str, dict] = {}
    sync_index: dict[str, dict] = {}
    with _live_scores_lock:
        for comp_name, comp_data in _live_scores.items():
            for game in comp_data.get("games", []) or []:
                match_id = str(game.get("match_id") or "").strip()
                if match_id:
                    id_index[match_id] = game
                sync_key = str(game.get("sync_key") or "").strip()
                if not sync_key:
                    try:
                        _stamp_game_sync_fields(game, comp_name)
                        sync_key = str(game.get("sync_key") or "").strip()
                    except Exception:
                        pass
                if sync_key:
                    sync_index[sync_key] = game
                home = _normalize_team_for_live(
                    canonical_team_name(game.get("home_team"), comp_name)
                )
                away = _normalize_team_for_live(
                    canonical_team_name(game.get("away_team"), comp_name)
                )
                if not home or not away:
                    continue
                for alias in config.competition_live_aliases(comp_name):
                    team_index[(home, away, alias)] = game

    # Also preload recent completed/scheduled matches from SQLite live_score_history
    try:
        from shared import sqlite_store
        for h_game in sqlite_store.load_live_score_history(limit=500):
            h_mid = str(h_game.get("match_id") or "").strip()
            if h_mid and h_mid not in id_index:
                id_index[h_mid] = h_game
            h_sync = str(h_game.get("sync_key") or "").strip()
            if h_sync and h_sync not in sync_index:
                sync_index[h_sync] = h_game
    except Exception:
        pass

    return team_index, id_index, sync_index


def _find_live_game_for_row(
    row: dict,
    live_index: dict[tuple[str, str, str], dict],
    live_id_index: dict[str, dict] | None = None,
    sync_index: dict[str, dict] | None = None,
) -> dict | None:
    try:
        from competition_rules import canonical_team_name, make_match_sync_key
        from live_prediction import _normalize_team_for_live
    except Exception:
        return None

    match_id = str(row.get("match_id") or "").strip()
    if match_id and live_id_index and match_id in live_id_index:
        return live_id_index[match_id]

    # Fast O(1) sync_key matching
    row_sync_key = str(row.get("sync_key") or "").strip()
    if row_sync_key and sync_index and row_sync_key in sync_index:
        return sync_index[row_sync_key]

    comp = str(row.get("competition", "")).strip()
    home = _normalize_team_for_live(canonical_team_name(row.get("home_team"), comp))
    away = _normalize_team_for_live(canonical_team_name(row.get("away_team"), comp))
    if not home or not away:
        return None

    # Fallback to computing sync key if row did not have it stored
    if sync_index:
        calc_sync_key = make_match_sync_key(
            row.get("match_date_iso") or row.get("match_date"),
            comp,
            row.get("home_team", ""),
            row.get("away_team", ""),
        )
        if calc_sync_key and calc_sync_key in sync_index:
            return sync_index[calc_sync_key]

    for alias in config.competition_live_aliases(comp):
        game = live_index.get((home, away, alias))
        if game:
            return game
        game = live_index.get((away, home, alias))
        if game:
            return game

    # Fuzzy fallback for ESPN vs CSV naming differences (e.g. Man United).
    for (idx_home, idx_away, idx_alias), game in live_index.items():
        if idx_alias not in config.competition_live_aliases(comp):
            continue
        if len(home) >= 4 and len(away) >= 4 and len(idx_home) >= 4 and len(idx_away) >= 4:
            if (home in idx_home or idx_home in home) and (away in idx_away or idx_away in away):
                return game
            if (home in idx_away or idx_away in home) and (away in idx_home or idx_home in away):
                return game

    return None


def _apply_live_scores_to_row(row: dict, live_game: dict, eligible: bool, comp: str) -> None:
    """Merge ESPN live game fields onto an upcoming row."""
    match_id = str(live_game.get("match_id") or "").strip()
    if match_id:
        row["match_id"] = match_id

    status = str(live_game.get("status") or "").strip().lower()
    uefa_blocked = (
        any(alias in config.UEFA_LIVE_SCORE_COMPETITIONS for alias in config.competition_live_aliases(comp))
        and not config.uefa_live_scoring_allowed()
    )
    if uefa_blocked:
        row["live_updates"] = False
        row["live_status"] = "final_only" if status == "post" else "qualifying"
        if status == "post" and row.get("actual_home_goals") is None:
            home_score = live_game.get("home_score")
            away_score = live_game.get("away_score")
            if home_score is not None and away_score is not None:
                row["actual_home_goals"] = home_score
                row["actual_away_goals"] = away_score
        return

    home_score = live_game.get("home_score")
    away_score = live_game.get("away_score")
    if status in {"in", "post"} and home_score is not None and away_score is not None:
        row["actual_home_goals"] = home_score
        row["actual_away_goals"] = away_score

    if status == "in":
        row["live_clock"] = str(live_game.get("clock") or live_game.get("match_minute") or "").strip()
        row["live_period"] = str(live_game.get("period") or "").strip()

    row["live_updates"] = eligible and status in {"pre", "in"}
    if status == "post":
        row["live_status"] = "final"
    else:
        row["live_status"] = status or None

    if status == "in" and live_game.get("live_prediction"):
        row["live_prediction"] = live_game.get("live_prediction")


def _annotate_upcoming_rows_with_live(rows: list[dict]) -> list[dict]:
    team_index, id_index, sync_index = _build_live_games_index()
    for row in rows:
        comp = str(row.get("competition", "")).strip()
        schedule_only = bool(row.get("schedule_only"))
        quality, note = _infer_prediction_quality(row, schedule_only=schedule_only)
        row["prediction_quality"] = quality
        row["has_prediction"] = quality in {"prediction", "provisional"}
        row["prediction_note"] = note
        if schedule_only and quality == "no_prediction":
            row["winner_label"] = "No prediction"

        eligible = _live_updates_eligible(comp, schedule_only=schedule_only)
        row["live_updates_eligible"] = eligible
        live_game = _find_live_game_for_row(row, team_index, id_index, sync_index)
        if not live_game:
            row["live_updates"] = False
            # Keep a status already applied from the ESPN scoreboard (final /
            # in-play) when this competition is not on the live board.
            if row.get("live_status") in (None, "", "scheduled"):
                row["live_status"] = "scheduled" if row.get("match_id") else None
            continue

        _apply_live_scores_to_row(row, live_game, eligible, comp)
    return rows


_UPCOMING_ROWS_CACHE: dict[tuple, tuple[list[dict], dict, dict]] = {}
_UPCOMING_ROWS_CACHE_LOCK = threading.Lock()


def clear_upcoming_rows_cache() -> None:
    with _UPCOMING_ROWS_CACHE_LOCK:
        _UPCOMING_ROWS_CACHE.clear()


def _load_upcoming_rows(
    csv_path,
    mode=None,
    date_range="upcoming",
    window_days=None,
    fixtures_only=False,
    competition_filter=None,
    from_date=None,
    to_date=None,
):
    """Load prediction rows from CSV filtered by date range.
    
    Args:
        csv_path: Path to the prediction CSV.
        mode: Source mode ("global", "mls", "extra", "cups", "national").
        date_range: ``"upcoming"`` — today onward, all future fixtures (default).
                    ``"completed"`` — previous 30 days through today.
        window_days: If set, only load rows within ``window_days`` from today.
        from_date: Optional lower date bound (YYYY-MM-DD). If provided, rows before this are dropped early.
        to_date: Optional upper date bound (YYYY-MM-DD). If provided, rows after this are dropped early.
    """
    from accuracy_tracker import _compute_accuracy_stats, _compute_league_accuracy_stats

    if not os.path.exists(csv_path):
        empty = pd.DataFrame()
        target_mode = mode or "global"
        return [], _compute_accuracy_stats(empty), _compute_league_accuracy_stats(empty)

    try:
        file_mtime = os.path.getmtime(csv_path)
    except Exception:
        file_mtime = 0.0

    today_et_str = datetime.now(ZoneInfo("America/New_York")).date().isoformat()
    cache_key = (
        os.path.normpath(csv_path),
        file_mtime,
        str(mode),
        str(date_range),
        str(window_days),
        bool(fixtures_only),
        tuple(sorted(competition_filter)) if isinstance(competition_filter, (list, tuple, set)) else str(competition_filter or ""),
        str(from_date or ""),
        str(to_date or ""),
        today_et_str,
    )
    with _UPCOMING_ROWS_CACHE_LOCK:
        if cache_key in _UPCOMING_ROWS_CACHE:
            cached_rows, cached_acc, cached_league_acc = _UPCOMING_ROWS_CACHE[cache_key]
            copied_rows = [dict(r) for r in cached_rows]
            if not fixtures_only:
                copied_rows = _annotate_upcoming_rows_with_live(copied_rows)
                copied_rows = [_sanitize_for_json(row) for row in copied_rows]
            return (
                copied_rows,
                dict(cached_acc) if isinstance(cached_acc, dict) else cached_acc,
                list(cached_league_acc) if isinstance(cached_league_acc, list) else cached_league_acc,
            )
    try:
        if config.LOW_MEMORY_STATIC:
            allowed = {
                "match_date",
                "competition",
                "home_team",
                "away_team",
                "display_home_team",
                "display_away_team",
                "predicted_result",
                "prob_home",
                "prob_draw",
                "prob_away",
                "pred_home_goals",
                "pred_away_goals",
                "pred_home_shots",
                "pred_away_shots",
                "pred_home_sot",
                "pred_away_sot",
                "probability_reasoning",
                "prob_home_goals_0",
                "prob_home_goals_1plus",
                "prob_home_goals_2plus",
                "prob_away_goals_0",
                "prob_away_goals_1plus",
                "prob_away_goals_2plus",
                "prob_both_score",
                "prob_over_1_5",
                "prob_over_2_5",
                "prob_over_3_5",
                "actual_result",
                "actual_home_goals",
                "actual_away_goals",
                "schedule_only",
                "probability_reasoning",
                "odds_home",
                "odds_draw",
                "odds_away",
                "live_tracking",
                "prediction_quality",
                "match_datetime_utc",
                "match_datetime_et",
            }
            frame = pd.read_csv(
                csv_path,
                usecols=lambda c: c in allowed,
                dtype={
                    "match_date": "string",
                    "competition": "string",
                    "home_team": "string",
                    "away_team": "string",
                    "display_home_team": "string",
                    "display_away_team": "string",
                    "predicted_result": "string",
                    "probability_reasoning": "string",
                    "actual_result": "string",
                    "schedule_only": "string",
                    "live_tracking": "string",
                    "prediction_quality": "string",
                    "match_datetime_utc": "string",
                    "match_datetime_et": "string",
                },
            )
        else:
            frame = pd.read_csv(csv_path)
    except Exception:
        empty = pd.DataFrame()
        target_mode = mode or "global"
        return [], _compute_accuracy_stats(empty), _compute_league_accuracy_stats(empty)
    if frame.empty:
        target_mode = mode or "global"
        return [], _compute_accuracy_stats(frame), _compute_league_accuracy_stats(frame)

    required = ["match_date", "competition", "home_team", "away_team"]
    for col in required:
        if col not in frame.columns:
            return [], _compute_accuracy_stats(frame), _compute_league_accuracy_stats(frame)

    frame["competition"] = (
        frame["competition"].astype(str).str.strip().map(competition_ids.canonical_competition_id)
    )
    if "schedule_only" not in frame.columns:
        frame["schedule_only"] = "0"
    if "match_datetime_utc" not in frame.columns:
        frame["match_datetime_utc"] = ""
    if "match_datetime_et" not in frame.columns:
        frame["match_datetime_et"] = ""
    prediction_required = ["predicted_result", "prob_home", "prob_draw", "prob_away"]
    for col in prediction_required:
        if col not in frame.columns:
            frame[col] = ""

    frame = frame.copy()
    frame["parsed_date"] = pd.to_datetime(frame["match_date"], errors="coerce").dt.normalize()
    frame = frame[frame["parsed_date"].notna()].reset_index(drop=True)
    
    if frame.empty:
        return [], _compute_accuracy_stats(frame), _compute_league_accuracy_stats(frame)

    # Fast slicing if explicit from_date or to_date were requested
    if from_date:
        try:
            lo_parsed = pd.to_datetime(str(from_date)[:10]).normalize()
            frame = frame[frame["parsed_date"] >= lo_parsed].reset_index(drop=True)
        except Exception:
            pass
    if to_date:
        try:
            hi_parsed = pd.to_datetime(str(to_date)[:10]).normalize()
            frame = frame[frame["parsed_date"] <= hi_parsed].reset_index(drop=True)
        except Exception:
            pass

    if frame.empty:
        return [], _compute_accuracy_stats(frame), _compute_league_accuracy_stats(frame)

    today_et = datetime.now(ZoneInfo("America/New_York")).date()
    if from_date or to_date:
        # Date bounds already applied directly above
        pass
    elif date_range == "completed":
        # Previous 30 days → today
        lo = pd.Timestamp(today_et - timedelta(days=30))
        hi = pd.Timestamp(today_et + timedelta(days=1))
        frame = frame[(frame["parsed_date"] >= lo) & (frame["parsed_date"] < hi)].reset_index(drop=True)
    elif date_range == "all":
        # All available rows (no date filter)
        pass
    else:
        # Upcoming: today onward (full season — no upper date bound)
        lo = pd.Timestamp(today_et)
        frame = frame[frame["parsed_date"] >= lo].reset_index(drop=True)

    # Optional tight window: only keep rows within window_days of today
    if window_days and not frame.empty and not (from_date or to_date):
        hi = pd.Timestamp(today_et + timedelta(days=int(window_days)))
        frame = frame[frame["parsed_date"] <= hi].reset_index(drop=True)
    
    if competition_filter:
        comp_set = {str(c).strip() for c in (competition_filter if isinstance(competition_filter, (list, tuple, set)) else [competition_filter]) if str(c).strip()}
        if comp_set:
            frame = frame[frame["competition"].astype(str).str.strip().isin(comp_set)].reset_index(drop=True)

    if frame.empty:
        return [], _compute_accuracy_stats(frame), _compute_league_accuracy_stats(frame)
    
    # Now safely convert dates for display
    frame["match_date"] = frame["parsed_date"].dt.strftime("%Y-%m-%d")
    frame = frame.drop(columns=["parsed_date"])

    frame = frame.sort_values(["match_date", "competition", "match_datetime_utc", "home_team", "away_team"])
    target_mode = mode or ("mls" if os.path.normpath(csv_path) == os.path.normpath(config.MLS_UPCOMING_FILE) else "global")
    if os.path.normpath(csv_path) == os.path.normpath(config.FRIENDLIES_UPCOMING_FILE):
        target_mode = "friendlies"
    is_mls_file = target_mode == "mls"

    if fixtures_only:
        rows = []
        for row in frame.to_dict(orient="records"):
            comp = str(row.get("competition", "")).strip()
            home = _team_name_for_display(str(row.get("display_home_team") or row.get("home_team", "")).strip())
            away = _team_name_for_display(str(row.get("display_away_team") or row.get("away_team", "")).strip())
            c_home = canonical_team_name(home, comp) or home
            c_away = canonical_team_name(away, comp) or away
            date_for_sync = str(row.get("match_datetime_et", "") or row.get("match_datetime_utc", "") or row.get("match_date", ""))
            sync_k = make_match_sync_key(date_for_sync, comp, c_home, c_away)
            rows.append({
                "match_date": str(row.get("match_date", "")),
                "match_date_iso": str(row.get("match_date", "")),
                "competition": comp,
                "home_team": home,
                "away_team": away,
                "canonical_home_team": c_home,
                "canonical_away_team": c_away,
                "sync_key": sync_k,
                "predicted_result": str(row.get("predicted_result", "")).strip(),
                "prob_home": _to_float(row.get("prob_home")),
                "prob_draw": _to_float(row.get("prob_draw")),
                "prob_away": _to_float(row.get("prob_away")),
            })
        empty = pd.DataFrame()
        acc_s = _compute_accuracy_stats(empty)
        lg_s = _compute_league_accuracy_stats(empty)
        with _UPCOMING_ROWS_CACHE_LOCK:
            _UPCOMING_ROWS_CACHE[cache_key] = (rows, acc_s, lg_s)
        return [dict(r) for r in rows], acc_s, lg_s

    # Pre-build form & strength indices (only for modes that have processed data)
    form_index = _build_last5_form_index(target_mode) if target_mode in PREDICTION_MODES else {}
    strength_index = _build_strength_index(target_mode) if target_mode in PREDICTION_MODES else {}

    rows = []
    for row in frame.to_dict(orient="records"):
        # Prefer display labels so provisional cup teams can be marked without affecting tracking keys.
        home = _team_name_for_display(str(row.get("display_home_team") or row.get("home_team", "")).strip())
        away = _team_name_for_display(str(row.get("display_away_team") or row.get("away_team", "")).strip())
        comp_str = str(row.get("competition", "")).strip()
        c_home = canonical_team_name(home, comp_str) or home
        c_away = canonical_team_name(away, comp_str) or away
        raw_date = str(row.get("match_date", ""))
        time_label = ""
        mls_dt_raw = str(row.get("match_datetime_et", "")).strip()
        utc_dt_raw = str(row.get("match_datetime_utc", "")).strip()
        if utc_dt_raw.lower() in ("none", "nan", "null"):
            utc_dt_raw = ""
        if mls_dt_raw.lower() in ("none", "nan", "null"):
            mls_dt_raw = ""
        match_dt_et = ""

        # Convert match_datetime_utc to Eastern time for display and as match_dt_et
        if utc_dt_raw:
            date_val = pd.to_datetime(utc_dt_raw, utc=True, errors="coerce")
            if pd.notna(date_val):
                try:
                    date_val = date_val.tz_convert("America/New_York")
                    time_label = date_val.strftime("%I:%M %p ET").lstrip("0")
                    match_dt_et = date_val.strftime("%Y-%m-%dT%H:%M:%S%z")
                except Exception:
                    pass
        elif mls_dt_raw:
            date_val = pd.to_datetime(mls_dt_raw, errors="coerce")
            if pd.notna(date_val):
                try:
                    if date_val.tzinfo is None:
                        date_val = date_val.tz_localize("America/New_York")
                    else:
                        date_val = date_val.tz_convert("America/New_York")
                    time_label = date_val.strftime("%I:%M %p ET").lstrip("0")
                    match_dt_et = date_val.strftime("%Y-%m-%dT%H:%M:%S%z")
                    if not utc_dt_raw:
                        utc_dt_raw = date_val.tz_convert("UTC").strftime("%Y-%m-%dT%H:%M:%SZ")
                except Exception:
                    pass
        elif is_mls_file and len(raw_date) == 10 and raw_date.count("-") == 2:
            date_val = pd.to_datetime(raw_date, errors="coerce")
        else:
            date_val = pd.to_datetime(raw_date, utc=True, errors="coerce")
            if pd.notna(date_val):
                try:
                    date_val = date_val.tz_convert("America/New_York")
                    match_dt_et = date_val.strftime("%Y-%m-%dT%H:%M:%S%z")
                except Exception:
                    pass

        date_for_sync = match_dt_et or utc_dt_raw or mls_dt_raw or raw_date
        sync_k = make_match_sync_key(date_for_sync, comp_str, c_home, c_away)
        if pd.isna(date_val):
            weekday = ""
            date_label = str(row["match_date"])
        else:
            weekday = date_val.strftime("%A")
            date_label = date_val.strftime("%B %d, %Y")
        try:
            ph_raw = float(row["prob_home"])
            pdv_raw = float(row["prob_draw"])
            pa_raw = float(row["prob_away"])
            if ph_raw <= 1.0 and pdv_raw <= 1.0 and pa_raw <= 1.0 and (ph_raw + pdv_raw + pa_raw) <= 1.05:
                ph_raw *= 100
                pdv_raw *= 100
                pa_raw *= 100
            ph = round(ph_raw, 3)
            pdv = round(pdv_raw, 3)
            pa = round(pa_raw, 3)
        except Exception:
            ph_raw, pdv_raw, pa_raw = 0.0, 0.0, 0.0
            ph, pdv, pa = 0.0, 0.0, 0.0
        schedule_only = str(row.get("schedule_only", "")).strip().lower() in {"1", "true", "yes"}
        quality, note = _infer_prediction_quality(row, schedule_only=schedule_only)
        has_prediction = quality in {"prediction", "provisional", "fallback"}
        actual_home_goals = pd.to_numeric(row.get("actual_home_goals"), errors="coerce")
        actual_away_goals = pd.to_numeric(row.get("actual_away_goals"), errors="coerce")
        rows.append(
            {
                "match_date": date_label if is_mls_file else str(row["match_date"]),
                "match_date_iso": str(row["match_date"]),
                "match_datetime_et": match_dt_et,
                "weekday": weekday,
                "date_label": date_label,
                "time_label": time_label,
                "competition": comp_str,
                "home_team": home,
                "away_team": away,
                "canonical_home_team": c_home,
                "canonical_away_team": c_away,
                "sync_key": sync_k,
                "unmapped_teams": str(row.get("unmapped_teams", "")).strip(),
                "schedule_only": schedule_only,
                "prediction_quality": quality,
                "has_prediction": has_prediction,
                "prediction_note": note,
                "winner_label": (
                    _winner_label(row["predicted_result"], home, away)
                    if has_prediction
                    else ("Schedule only" if schedule_only else "No prediction")
                ),
                "prob_home": ph,
                "prob_draw": pdv,
                "prob_away": pa,
                "prob_home_text": _format_percent_value(ph_raw),
                "prob_draw_text": _format_percent_value(pdv_raw),
                "prob_away_text": _format_percent_value(pa_raw),
                "pred_home_goals": int(pd.to_numeric(row.get("pred_home_goals"), errors="coerce")) if pd.notna(pd.to_numeric(row.get("pred_home_goals"), errors="coerce")) else None,
                "pred_away_goals": int(pd.to_numeric(row.get("pred_away_goals"), errors="coerce")) if pd.notna(pd.to_numeric(row.get("pred_away_goals"), errors="coerce")) else None,
                "prob_home_goals_0": _get_goal_prob(row, "prob_home_goals_0"),
                "prob_home_goals_1plus": _get_goal_prob(row, "prob_home_goals_1plus"),
                "prob_home_goals_2plus": _get_goal_prob(row, "prob_home_goals_2plus"),
                "prob_away_goals_0": _get_goal_prob(row, "prob_away_goals_0"),
                "prob_away_goals_1plus": _get_goal_prob(row, "prob_away_goals_1plus"),
                "prob_away_goals_2plus": _get_goal_prob(row, "prob_away_goals_2plus"),
                "prob_both_score": _get_goal_prob(row, "prob_both_score"),
                "prob_over_1_5": _get_goal_prob(row, "prob_over_1_5"),
                "prob_over_2_5": _get_goal_prob(row, "prob_over_2_5"),
                "prob_over_3_5": _get_goal_prob(row, "prob_over_3_5"),
                "correct_score_dist": _compute_correct_score_dist(
                    row.get("pred_home_goals"), row.get("pred_away_goals"),
                ),
                "double_chance": _compute_double_chance(
                    ph_raw / 100.0 if ph_raw else 0,
                    pdv_raw / 100.0 if pdv_raw else 0,
                    pa_raw / 100.0 if pa_raw else 0,
                ),
                # Last-5 form with opponent details
                "last_5_home": _last5_for(form_index, home, c_home),
                "last_5_away": _last5_for(form_index, away, c_away),
                # Attack / defence strength ratings (relative to league avg)
                "home_attack_rating": strength_index.get(home, {}).get("attack_rating"),
                "home_defence_rating": strength_index.get(home, {}).get("defence_rating"),
                "away_attack_rating": strength_index.get(away, {}).get("attack_rating"),
                "away_defence_rating": strength_index.get(away, {}).get("defence_rating"),
                # Additional Poisson-derived markets
                "total_goals_dist": _compute_total_goals_dist(
                    row.get("pred_home_goals"), row.get("pred_away_goals"),
                ),
                "first_to_score": _compute_first_to_score(
                    row.get("pred_home_goals"), row.get("pred_away_goals"),
                ),
                "clean_sheet": _compute_clean_sheet(
                    row.get("pred_home_goals"), row.get("pred_away_goals"),
                ),
                "pred_home_shots": _to_float(row.get("pred_home_shots")),
                "pred_away_shots": _to_float(row.get("pred_away_shots")),
                "pred_home_sot": _to_float(row.get("pred_home_sot")),
                "pred_away_sot": _to_float(row.get("pred_away_sot")),
                "probability_reasoning": str(row.get("probability_reasoning", "")).strip(),
                "reasoning": str(row.get("probability_reasoning", "")).strip(),
                "odds_home": _to_float(row.get("odds_home") or row.get("home_odds")),
                "odds_draw": _to_float(row.get("odds_draw") or row.get("draw_odds")),
                "odds_away": _to_float(row.get("odds_away") or row.get("away_odds")),
                "predicted_result": str(row.get("predicted_result", "")).strip(),
                "prediction_key": str(row.get("prediction_key", "")).strip(),
                "match_datetime_utc": (
                    utc_dt_raw
                    if utc_dt_raw and str(utc_dt_raw).lower() not in ("none", "nan", "null")
                    else ""
                ),
                "actual_home_goals": int(actual_home_goals) if pd.notna(actual_home_goals) else None,
                "actual_away_goals": int(actual_away_goals) if pd.notna(actual_away_goals) else None,
                "actual_result": str(row.get("actual_result", "")).strip(),
                "is_correct": (
                    "1"
                    if str(row.get("actual_result", "")).strip().upper() in {"H", "D", "A"}
                    and str(row.get("predicted_result", "")).strip().upper()
                    == str(row.get("actual_result", "")).strip().upper()
                    else (
                        "0"
                        if str(row.get("actual_result", "")).strip().upper() in {"H", "D", "A"}
                        else ""
                    )
                ),
                "source": target_mode,
            }
        )
    from accuracy_tracker import _build_persistent_accuracy_stats
    persistent_stats, persistent_league_stats = _build_persistent_accuracy_stats(target_mode, rows)
    sanitized_stats = _sanitize_for_json(persistent_stats)
    sanitized_league_stats = _sanitize_for_json(persistent_league_stats)
    with _UPCOMING_ROWS_CACHE_LOCK:
        _UPCOMING_ROWS_CACHE[cache_key] = (rows, sanitized_stats, sanitized_league_stats)
    rows_copy = [dict(r) for r in rows]
    rows_copy = _annotate_upcoming_rows_with_live(rows_copy)
    rows_copy = [_sanitize_for_json(row) for row in rows_copy]
    return (
        rows_copy,
        sanitized_stats,
        sanitized_league_stats,
    )


def _load_all_fixtures_by_competition(csv_path):
    """Load all fixtures from a predictions CSV grouped by competition.

    Returns a dict ``{competition_name: [row_dict, …]}`` where each row
    has the same enriched format as ``_load_upcoming_rows()`` output.
    """
    rows, _st, _ls = _load_upcoming_rows(csv_path, date_range="all")
    grouped = {}
    for r in rows:
        comp = str(r.get("competition", "")).strip()
        if not comp:
            continue
        grouped.setdefault(comp, []).append(r)
    return grouped


def _load_current_season_tables():
    """Load projected tables from ``current_season_teams.json`` when no
    pipeline-generated CSV exists yet for the new season.

    Returns the same shape as ``_load_projected_tables``:
    ``{"leagues": [str, ...], "tables": {name: [row, ...]}}``
    where every team starts on 0-0-0-0 with zero probabilities.
    """
    if not os.path.exists(config.CURRENT_SEASON_TEAMS_FILE):
        return None
    try:
        with open(config.CURRENT_SEASON_TEAMS_FILE, "r", encoding="utf-8") as f:
            roster = json.load(f)
    except Exception:
        return None
    if not isinstance(roster, dict):
        return None
    leagues = []
    tables = {}
    for comp_name, teams in roster.items():
        if not teams:
            continue
        leagues.append(comp_name)
        entries = []
        for pos, team in enumerate(sorted(teams), start=1):
            entries.append({
                "position": pos, "team": team,
                "P": 0, "W": 0, "D": 0, "L": 0,
                "GF": 0, "GA": 0, "GD": 0, "Pts": 0,
                "PlayedReal": 0, "PlayedPred": 0,
                "win_league_pct": 0.0, "top4_pct": 0.0, "bottom3_pct": 0.0,
                "most_likely_position": 0, "most_likely_position_pct": 0.0,
                "position_odds": {}, "sim_runs": 0,
            })
        tables[comp_name] = entries
    return {"leagues": sorted(leagues), "tables": tables}


_projected_tables_cache: dict[str, tuple[float, dict]] = {}


def _copy_projected_result(data):
    """Defensive shallow copy: new top dict + tables/leagues/position_odds copies.

    Callers may mutate the returned containers (e.g. app.py pops World Cup from
    ``tables``), but row dicts are only read, so they are shared.
    """
    return {
        "leagues": list(data.get("leagues") or []),
        "tables": dict(data.get("tables") or {}),
        "position_odds": dict(data.get("position_odds") or {}),
    }


def _load_projected_tables(csv_path):
    """Load projected table CSV into API-ready league/table structure.

    Results are memoized per (path, mtime) since this is called once per
    source per competition during league-data builds.
    """
    try:
        mtime = os.path.getmtime(csv_path)
    except OSError:
        return {"leagues": [], "tables": {}}
    cached = _projected_tables_cache.get(os.path.normpath(csv_path))
    if cached is not None and cached[0] == mtime:
        return _copy_projected_result(cached[1])
    if not os.path.exists(csv_path):
        return {"leagues": [], "tables": {}}
    try:
        if config.LOW_MEMORY_STATIC:
            allowed = {
                "competition",
                "position",
                "team",
                "P",
                "W",
                "D",
                "L",
                "GF",
                "GA",
                "GD",
                "Pts",
                "PlayedReal",
                "PlayedPred",
                "win_league_pct",
                "top4_pct",
                "bottom3_pct",
                "most_likely_position",
                "most_likely_position_pct",
                "position_odds_json",
                "sim_runs",
                "remaining_games",
            }
            frame = pd.read_csv(
                csv_path,
                usecols=lambda c: c in allowed,
                dtype={"competition": "string", "team": "string"},
            )
        else:
            frame = pd.read_csv(csv_path)
    except Exception:
        return {"leagues": [], "tables": {}}

    required = {
        "competition",
        "position",
        "team",
        "P",
        "W",
        "D",
        "L",
        "GF",
        "GA",
        "GD",
        "Pts",
    }
    if frame.empty or not required.issubset(frame.columns):
        return {"leagues": [], "tables": {}}

    frame = frame.copy()
    frame["competition"] = (
        frame["competition"].astype(str).str.strip().map(competition_ids.canonical_competition_id)
    )
    frame = frame[frame["competition"] != ""]
    if frame.empty:
        return {"leagues": [], "tables": {}}

    frame = frame[~frame["competition"].map(config.is_national_team_competition)]
    if frame.empty:
        return {"leagues": [], "tables": {}}

    frame["position"] = pd.to_numeric(frame["position"], errors="coerce")
    frame = frame.sort_values(["competition", "position", "team"], na_position="last")

    tables = {}
    position_odds_tables = {}
    for competition, comp_frame in frame.groupby("competition", dropna=False):
        rows = []
        pos_odds_rows = []
        for _, row in comp_frame.iterrows():
            win_league_pct_raw = pd.to_numeric(row.get("win_league_pct"), errors="coerce")
            top4_pct_raw = pd.to_numeric(row.get("top4_pct"), errors="coerce")
            bottom3_pct_raw = pd.to_numeric(row.get("bottom3_pct"), errors="coerce")
            most_likely_position_raw = pd.to_numeric(row.get("most_likely_position"), errors="coerce")
            most_likely_position_pct_raw = pd.to_numeric(row.get("most_likely_position_pct"), errors="coerce")
            sim_runs_raw = pd.to_numeric(row.get("sim_runs"), errors="coerce")
            position_odds = {}
            position_odds_raw = row.get("position_odds_json")
            if pd.notna(position_odds_raw):
                try:
                    parsed_position_odds = json.loads(str(position_odds_raw))
                    if isinstance(parsed_position_odds, dict):
                        for pos_key, pct_value in parsed_position_odds.items():
                            pos_num = pd.to_numeric(pos_key, errors="coerce")
                            pct_num = pd.to_numeric(pct_value, errors="coerce")
                            if pd.notna(pos_num) and pd.notna(pct_num):
                                position_odds[int(pos_num)] = float(pct_num)
                except Exception:
                    position_odds = {}
            team_name = _team_name_for_display(str(row["team"]))
            rows.append(
                {
                    "position": int(row["position"]) if pd.notna(row["position"]) else 0,
                    "team": team_name,
                    "P": int(pd.to_numeric(row.get("P"), errors="coerce")) if pd.notna(pd.to_numeric(row.get("P"), errors="coerce")) else 0,
                    "W": int(pd.to_numeric(row.get("W"), errors="coerce")) if pd.notna(pd.to_numeric(row.get("W"), errors="coerce")) else 0,
                    "D": int(pd.to_numeric(row.get("D"), errors="coerce")) if pd.notna(pd.to_numeric(row.get("D"), errors="coerce")) else 0,
                    "L": int(pd.to_numeric(row.get("L"), errors="coerce")) if pd.notna(pd.to_numeric(row.get("L"), errors="coerce")) else 0,
                    "GF": int(pd.to_numeric(row.get("GF"), errors="coerce")) if pd.notna(pd.to_numeric(row.get("GF"), errors="coerce")) else 0,
                    "GA": int(pd.to_numeric(row.get("GA"), errors="coerce")) if pd.notna(pd.to_numeric(row.get("GA"), errors="coerce")) else 0,
                    "GD": int(pd.to_numeric(row.get("GD"), errors="coerce")) if pd.notna(pd.to_numeric(row.get("GD"), errors="coerce")) else 0,
                    "Pts": int(pd.to_numeric(row.get("Pts"), errors="coerce")) if pd.notna(pd.to_numeric(row.get("Pts"), errors="coerce")) else 0,
                    "PlayedReal": int(pd.to_numeric(row.get("PlayedReal"), errors="coerce")) if pd.notna(pd.to_numeric(row.get("PlayedReal"), errors="coerce")) else 0,
                    "PlayedPred": int(pd.to_numeric(row.get("PlayedPred"), errors="coerce")) if pd.notna(pd.to_numeric(row.get("PlayedPred"), errors="coerce")) else 0,
                    "win_league_pct": float(win_league_pct_raw) if pd.notna(win_league_pct_raw) else 0.0,
                    "top4_pct": float(top4_pct_raw) if pd.notna(top4_pct_raw) else 0.0,
                    "bottom3_pct": float(bottom3_pct_raw) if pd.notna(bottom3_pct_raw) else 0.0,
                    "most_likely_position": int(most_likely_position_raw) if pd.notna(most_likely_position_raw) else 0,
                    "most_likely_position_pct": float(most_likely_position_pct_raw) if pd.notna(most_likely_position_pct_raw) else 0.0,
                    "position_odds": position_odds,
                    "sim_runs": int(sim_runs_raw) if pd.notna(sim_runs_raw) else 0,
                }
            )
            # Build position odds row: team + odds for each position
            if position_odds:
                odds_entry: dict = {"team": team_name}
                for pos, pct in position_odds.items():
                    odds_entry[str(pos)] = pct
                pos_odds_rows.append(odds_entry)
        tables[str(competition)] = rows
        if pos_odds_rows:
            position_odds_tables[str(competition)] = pos_odds_rows

    leagues = sorted(tables.keys(), key=lambda name: name.lower())
    result = {"leagues": leagues, "tables": tables, "position_odds": position_odds_tables}
    if os.path.normpath(csv_path) == os.path.normpath(config.MLS_PROJECTED_TABLE_FILE):
        _normalize_mls_conference_tables(result)
    _projected_tables_cache[os.path.normpath(csv_path)] = (mtime, result)
    return result


PROJECTED_TABLE_SOURCES = (
    config.GLOBAL_PROJECTED_TABLE_FILE,
    config.MLS_PROJECTED_TABLE_FILE,
    config.EXTRA_PROJECTED_TABLE_FILE,
    config.WOMENS_PROJECTED_TABLE_FILE,
    config.CUP_PROJECTED_TABLE_FILE,
)

PROJECTED_WINNER_COMP_ALIASES = {
    "United States/MLS": "United States/MLS - Supporters Shield Table",
}

MLS_SHIELD_TABLE = "United States/MLS - Supporters Shield Table"
MLS_EAST_TABLE = "United States/MLS - Eastern Conference"
MLS_WEST_TABLE = "United States/MLS - Western Conference"
MLS_CONFERENCE_STAT_FIELDS = ("P", "W", "D", "L", "GF", "GA", "GD", "Pts", "PlayedReal", "PlayedPred")


def _normalize_mls_conference_tables(data: dict) -> dict:
    """Ensure MLS conference projected rows reuse Supporters Shield season stats."""
    from competition_rules import mls_conference

    tables = data.get("tables") or {}
    shield_rows = tables.get(MLS_SHIELD_TABLE)
    if not shield_rows:
        return data

    shield_by_team = {str(row.get("team", "")).strip(): row for row in shield_rows if row.get("team")}
    for conf_name, target_conf in ((MLS_EAST_TABLE, "east"), (MLS_WEST_TABLE, "west")):
        conf_rows = tables.get(conf_name)
        if not conf_rows:
            continue
        synced_rows = []
        for row in conf_rows:
            team = str(row.get("team", "")).strip()
            base = shield_by_team.get(team)
            if not base or mls_conference(team) != target_conf:
                continue
            synced = dict(row)
            for field in MLS_CONFERENCE_STAT_FIELDS:
                if field in base:
                    synced[field] = base[field]
            synced_rows.append(synced)
        synced_rows.sort(
            key=lambda item: (
                -(int(item.get("Pts") or 0)),
                -(int(item.get("GD") or 0)),
                -(int(item.get("GF") or 0)),
                str(item.get("team", "")),
            )
        )
        for pos, row in enumerate(synced_rows, start=1):
            row["position"] = pos
        tables[conf_name] = synced_rows
    data["tables"] = tables
    return data


def _build_mls_winners_odds_bundle() -> dict:
    """Return separate winner odds for Shield, East, West, and MLS Cup."""
    bundle: dict = {}
    for key, comp_name in config.MLS_WINNER_VIEWS.items():
        table = _load_projected_competition_table(comp_name)
        if table:
            payload = _build_winner_probability_payload(table)
            if payload.get("winner_probabilities"):
                bundle[key] = {
                    "competition": comp_name,
                    "winner_probabilities": payload.get("winner_probabilities", {}),
                    "winners_odds": payload.get("winners_odds", []),
                    "champion": payload.get("champion"),
                    "simulations_run": payload.get("simulations_run"),
                }

    if "mls_cup" not in bundle:
        bracket = _load_json_payload(config.MLS_PROJECTED_BRACKET_FILE)
        if isinstance(bracket, dict):
            cup_probs = bracket.get("mls_cup_winner_probabilities") or {}
            if cup_probs:
                winners_odds = [
                    {
                        "team": team,
                        "win_league_pct": round(float(pct), 2),
                        "top4_pct": None,
                        "bottom3_pct": None,
                        "most_likely_position": None,
                        "most_likely_position_pct": None,
                    }
                    for team, pct in sorted(cup_probs.items(), key=lambda x: -float(x[1] or 0))
                    if float(pct or 0) > 0
                ]
                champion = winners_odds[0]["team"] if winners_odds else (bracket.get("mls_cup") or {}).get("winner")
                cup_view = {
                    "competition": config.MLS_CUP_COMPETITION,
                    "winner_probabilities": {k: round(float(v), 2) for k, v in cup_probs.items() if float(v or 0) > 0},
                    "winners_odds": winners_odds,
                    "champion": champion,
                    "simulations_run": bracket.get("simulations_run"),
                }
                make_playoffs = bracket.get("make_playoffs_probabilities") or {}
                if make_playoffs:
                    cup_view["make_playoffs_probabilities"] = {
                        k: round(float(v), 2) for k, v in make_playoffs.items() if float(v or 0) > 0
                    }
                round_reach = bracket.get("round_reach_probabilities") or {}
                if isinstance(round_reach, dict) and round_reach:
                    cup_view["round_reach_probabilities"] = {
                        rnd: {
                            team: round(float(pct), 2)
                            for team, pct in (team_map or {}).items()
                            if float(pct or 0) > 0
                        }
                        for rnd, team_map in round_reach.items()
                        if isinstance(team_map, dict)
                    }
                elim = bracket.get("elimination_round_probabilities") or {}
                if isinstance(elim, dict) and elim:
                    cup_view["elimination_round_probabilities"] = elim
                bundle["mls_cup"] = cup_view
    return bundle


def _slugify_competition_for_leagueresult(competition: str) -> str:
    out = (competition or "").strip().lower()
    out = out.replace("/", "_").replace(" ", "_").replace("-", "_")
    out = out.replace(".", "").replace(",", "").replace("'", "")
    while "__" in out:
        out = out.replace("__", "_")
    return out.strip("_") or "unknown"


def _parse_league_result_generated_at(payload: dict) -> datetime | None:
    raw = str(
        (payload or {}).get("generated_at_utc")
        or (payload or {}).get("generated_at")
        or ""
    ).strip()
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except Exception:
        return None


def _league_result_is_current_season(payload: dict, competition: str = "") -> bool:
    """Reject prior-season LeagueResult JSON after the season flip.

    Without this, a missing ``projected_league_tables.csv`` made the website
    keep serving finished 2025-26 tables (e.g. June finals with 100% title odds)
    well into the new season.
    """
    generated = _parse_league_result_generated_at(payload)
    if generated is None:
        return False
    try:
        import season_calendar as sc
    except ImportError:
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        import season_calendar as sc

    gen_date = generated.date() if hasattr(generated, "date") else generated
    name = str(competition or (payload or {}).get("competition") or "")
    if sc.competition_uses_calendar_year(name):
        return int(gen_date.year) >= int(sc.expected_season_start_year(name))
    season_start = int(sc.european_season_start_year())
    flip = datetime(
        season_start,
        sc.EUROPEAN_SEASON_FLIP_MONTH,
        sc.EUROPEAN_SEASON_FLIP_DAY,
        tzinfo=timezone.utc,
    ).date()
    return gen_date >= flip


def _rows_from_leagueresult_json(comp_name: str) -> list[dict]:
    """Load published LeagueResult JSON rows when projected CSV is missing."""
    lookup_names = [str(comp_name or "").strip()]
    alias = PROJECTED_WINNER_COMP_ALIASES.get(lookup_names[0])
    if alias and alias not in lookup_names:
        lookup_names.append(alias)
    # MLS base → Supporters Shield published file.
    if lookup_names[0] == "United States/MLS":
        lookup_names.append(MLS_SHIELD_TABLE)

    slugs = []
    for name in lookup_names:
        if not name:
            continue
        slug = _slugify_competition_for_leagueresult(name)
        if slug and slug not in slugs:
            slugs.append(slug)

    for region in ("Other", "Europe", "National"):
        for slug in slugs:
            path = os.path.join(config.PROJECT_DIR, "Output", region, "LeagueResult", f"{slug}.json")
            if not os.path.exists(path):
                continue
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    payload = json.load(fh)
            except Exception:
                continue
            if not isinstance(payload, dict):
                continue
            if not _league_result_is_current_season(payload, lookup_names[0] or payload.get("competition", "")):
                continue
            teams_raw = payload.get("teams")
            if not isinstance(teams_raw, list) or not teams_raw:
                continue
            rows = []
            for entry in teams_raw:
                if not isinstance(entry, dict):
                    continue
                team = str(entry.get("team") or "").strip()
                if not team:
                    continue
                row = dict(entry)
                row["team"] = team
                # LeagueResult already stores position_odds as a dict.
                if isinstance(row.get("position_odds"), str):
                    try:
                        row["position_odds"] = json.loads(row["position_odds"])
                    except Exception:
                        row["position_odds"] = {}
                rows.append(row)
            if rows:
                return rows
    return []


def _load_projected_competition_table(comp_name: str) -> list[dict]:
    """Return projected table rows for a competition from any pipeline CSV."""
    lookup_names = [str(comp_name or "").strip()]
    alias = PROJECTED_WINNER_COMP_ALIASES.get(lookup_names[0])
    if alias and alias not in lookup_names:
        lookup_names.append(alias)
    for lookup in lookup_names:
        if not lookup:
            continue
        for csv_path in PROJECTED_TABLE_SOURCES:
            proj = _load_projected_tables(csv_path)
            table = (proj.get("tables") or {}).get(lookup)
            if table:
                return table
    # CSV may be absent after a killed Extra/MLS projection step; LeagueResult
    # is the published artifact Daily_Pipeline already wrote from a good run.
    return _rows_from_leagueresult_json(comp_name)


def _build_winner_probability_payload(comp_table: list[dict], competition: str = "") -> dict:
    """Build World Cup-style winner odds fields from projected table rows."""
    from competition_rules import canonical_team_name, leagues_cup_table_side
    from competition_rules import LEAGUES_CUP_TABLE_LIGA_MX, LEAGUES_CUP_TABLE_MLS
    from competition_rules import normalize_team_key

    comp = str(competition or "").strip()
    filtered_table = list(comp_table or [])
    if comp == "North America/Leagues Cup":
        filtered_table = [
            row for row in filtered_table
            if leagues_cup_table_side(str(row.get("team", "")).strip()) in {
                LEAGUES_CUP_TABLE_MLS, LEAGUES_CUP_TABLE_LIGA_MX,
            }
        ]

    winner_probabilities: dict[str, float] = {}
    winners_odds: list[dict] = []
    champion = None
    sim_runs = None
    best_pct = -1.0
    seen_keys: set[str] = set()

    for row in filtered_table:
        team = canonical_team_name(str(row.get("team", "")).strip(), comp) if comp else str(row.get("team", "")).strip()
        if not team:
            continue
        key = normalize_team_key(team)
        if key and key in seen_keys:
            continue
        if key:
            seen_keys.add(key)
        if sim_runs is None and row.get("sim_runs") is not None:
            sim_runs = row.get("sim_runs")
        try:
            pct_f = float(row.get("win_league_pct") or 0)
        except (TypeError, ValueError):
            pct_f = 0.0
        entry = {
            "team": team,
            "win_league_pct": round(pct_f, 2),
            "top4_pct": row.get("top4_pct"),
            "bottom3_pct": row.get("bottom3_pct"),
            "most_likely_position": row.get("most_likely_position"),
            "most_likely_position_pct": row.get("most_likely_position_pct"),
        }
        if pct_f > 0:
            winner_probabilities[team] = round(pct_f, 2)
            winners_odds.append(entry)
            if pct_f > best_pct:
                best_pct = pct_f
                champion = team

    # Keep each odds table on a single 100% pie (Shield / East / West / Cup separately).
    total = sum(winner_probabilities.values())
    if total > 0 and abs(total - 100.0) > 0.05:
        scale = 100.0 / total
        winner_probabilities = {
            team: round(pct * scale, 2) for team, pct in winner_probabilities.items()
        }
        drift = round(100.0 - sum(winner_probabilities.values()), 2)
        if champion and champion in winner_probabilities and drift:
            winner_probabilities[champion] = round(winner_probabilities[champion] + drift, 2)
        for entry in winners_odds:
            team = entry.get("team")
            if team in winner_probabilities:
                entry["win_league_pct"] = winner_probabilities[team]

    winners_odds.sort(key=lambda x: x.get("win_league_pct") or 0, reverse=True)
    payload: dict = {"winners_odds": winners_odds}
    if winner_probabilities:
        payload["winner_probabilities"] = winner_probabilities
    if champion:
        payload["champion"] = champion
    if sim_runs is not None:
        payload["simulations_run"] = sim_runs
    return payload


# mtime-keyed process cache for large prediction JSON (cup brackets, etc.).
_JSON_PAYLOAD_CACHE: dict[str, tuple[float, object]] = {}
_JSON_PAYLOAD_CACHE_LOCK = threading.Lock()


def _load_json_payload(path):
    """Safely load JSON payload from disk, returning None on failure.

    Memoized by (path, mtime) so cup-data / league-data cold builds do not
    re-parse the same multi-MB bracket files on every helper call.
    """
    if not path or not os.path.exists(path):
        return None
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return None
    key = os.path.normpath(path)
    with _JSON_PAYLOAD_CACHE_LOCK:
        cached = _JSON_PAYLOAD_CACHE.get(key)
        if cached is not None and cached[0] == mtime:
            return cached[1]
    try:
        with open(path, "r", encoding="utf-8-sig") as fh:
            payload = json.load(fh)
    except Exception:
        return None
    with _JSON_PAYLOAD_CACHE_LOCK:
        _JSON_PAYLOAD_CACHE[key] = (mtime, payload)
    return payload


def clear_json_payload_cache() -> None:
    """Drop memoized JSON payloads (call after pipeline publishes new brackets)."""
    with _JSON_PAYLOAD_CACHE_LOCK:
        _JSON_PAYLOAD_CACHE.clear()


def _file_mtime_utc(path):
    """Return file modification time as ISO-8601 UTC string, or None."""
    try:
        ts = os.path.getmtime(path)
        return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
    except Exception:
        return None


def _to_int(value):
    """Best-effort integer coercion for display-safe counters."""
    try:
        num = float(value)
    except Exception:
        return 0
    if pd.isna(num):
        return 0
    return int(round(num))


def _normalize_h2h_payload(payload):
    """Normalize head-to-head stats to whole-number counters."""
    if not isinstance(payload, dict):
        return {}
    out = dict(payload)
    int_fields = {
        "games",
        "wins",
        "draws",
        "losses",
        "goals_scored",
        "goals_conceded",
        "home_games",
        "away_games",
        "home_wins",
        "home_draws",
        "home_losses",
        "away_wins",
        "away_draws",
        "away_losses",
    }
    for key in int_fields:
        if key in out:
            out[key] = _to_int(out.get(key))
    return out


def _to_float_or_none(value):
    """Best-effort float coercion for optional stat fields."""
    try:
        num = float(value)
    except Exception:
        return None
    if pd.isna(num):
        return None
    return float(num)


_RECENT_MATCHES_CACHE = {}
_RECENT_MATCHES_CACHE_TIME = 0


def _load_team_recent_matches(team, processed_dir, limit=10):
    """Return last N matches for a team from Processed_Data CSVs with dates and opponents."""
    now = time.time()
    cache_key = f"{team}|{limit}"
    cached = _RECENT_MATCHES_CACHE.get(cache_key)
    # Each entry carries its own timestamp; a single shared timestamp let new
    # entries keep older teams' results "fresh" indefinitely.
    if cached and (now - cached[0]) < 300:
        return cached[1]

    try:
        from shared import sqlite_store
        db_matches = sqlite_store.load_team_recent_matches(team, limit=limit)
        if db_matches:
            _RECENT_MATCHES_CACHE[cache_key] = (now, db_matches)
            return db_matches
    except Exception:
        pass

    if not os.path.exists(processed_dir):
        return []
    rows = []
    for root, _, files in os.walk(processed_dir):
        for name in sorted(files):
            if not name.endswith(".csv"):
                continue
            path = os.path.join(root, name)
            try:
                df = pd.read_csv(path, usecols=lambda c: c in {"Date", "HomeTeam", "AwayTeam", "FTHG", "FTAG", "FTR"})
            except Exception:
                continue
            if "HomeTeam" not in df.columns or "AwayTeam" not in df.columns:
                continue
            mask = (df["HomeTeam"] == team) | (df["AwayTeam"] == team)
            if not mask.any():
                continue
            sub = df[mask]
            for _, r in sub.iterrows():
                is_home = r["HomeTeam"] == team
                rows.append({
                    "date": str(r.get("Date", "")),
                    "competition": os.path.basename(os.path.dirname(path)) or "Unknown",
                    "home_team": r["HomeTeam"],
                    "away_team": r["AwayTeam"],
                    "home_score": int(r["FTHG"]) if pd.notna(r.get("FTHG")) else None,
                    "away_score": int(r["FTAG"]) if pd.notna(r.get("FTAG")) else None,
                    "result": str(r.get("FTR", "")),
                    "is_home": bool(is_home),
                    "opponent": str(r["AwayTeam"]) if is_home else str(r["HomeTeam"]),
                })
    rows.sort(key=lambda x: x["date"], reverse=True)
    result = rows[:limit]
    _RECENT_MATCHES_CACHE[cache_key] = (now, result)
    return result


def _normalize_recent_form_payload(payload):
    """Normalize recent-form payload for H2H card display."""
    src = payload if isinstance(payload, dict) else {}
    out = {
        "points_last_10": _to_int(src.get("points_last_10")),
        "wins_last_10": _to_int(src.get("wins_last_10")),
        "draws_last_10": _to_int(src.get("draws_last_10")),
        "losses_last_10": _to_int(src.get("losses_last_10")),
        "avg_goals_for_last_10": _to_float_or_none(src.get("avg_goals_for_last_10")),
        "avg_goals_against_last_10": _to_float_or_none(src.get("avg_goals_against_last_10")),
        "avg_shots_for_last_10": _to_float_or_none(src.get("avg_shots_for_last_10")),
        "avg_shots_against_last_10": _to_float_or_none(src.get("avg_shots_against_last_10")),
    }
    return out

def run_live_results_updater():
    """Run the live-results updater script once at app startup."""
    if not os.path.exists(config.LIVE_RESULTS_UPDATER):
        print(f"[startup] Live updater not found: {config.LIVE_RESULTS_UPDATER}")
        return
    try:
        proc = subprocess.run(
            [sys.executable, config.LIVE_RESULTS_UPDATER],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        if proc.stdout:
            print(proc.stdout.strip())
        if proc.returncode != 0:
            print("[startup] Live updater failed.")
            if proc.stderr:
                print(proc.stderr.strip())
    except Exception as exc:
        print(f"[startup] Live updater error: {exc}")


def _invalidate_prediction_caches(*, reload_contexts: bool = False) -> None:
    """Clear in-memory predictor state and Redis API caches after a pipeline run."""
    global _ctx_global, _ctx_mls, _ctx_extra, _ctx_womens, _PAST_GAME_PREDICTION_LOOKUP_CACHE
    with _ctx_lock:
        _ctx_global = None
        _ctx_mls = None
        _ctx_extra = None
        _ctx_womens = None
    with _PAST_GAME_PREDICTION_LOOKUP_LOCK:
        _PAST_GAME_PREDICTION_LOOKUP_CACHE = None
    _static_predictions_cache.clear()
    _static_team_cache.clear()
    try:
        from cache import _cache_clear_pattern
        _cache_clear_pattern()
    except Exception:
        pass
    try:
        from standings import _clear_all_real_data_caches
        _clear_all_real_data_caches()
    except Exception:
        pass
    # Drop sticky LeagueData mem/disk entries; full rebuild happens in the
    # pipeline process after publish_to_output. Here we only clear so the
    # website worker does not serve pre-pipeline empties from memory.
    try:
        from league_data import clear_league_data_caches
        clear_league_data_caches()
    except Exception:
        pass
    if reload_contexts and not config.STATIC_PREDICTIONS:
        try:
            get_context("global")
            get_context("mls")
            get_context("extra")
            get_context("womens")
            print("[refresh] Model contexts reloaded successfully.")
        except Exception as exc:
            print(f"[refresh] Context reload warning: {exc}")


def _notify_ops_refresh(event: str, title: str, *, description: str = "", level: str = "info", fields=None) -> None:
    try:
        from shared.discord_ops import notify_ops_event

        notify_ops_event(event, title, description=description, level=level, fields=fields or {})
    except Exception:
        pass


def _run_full_pipeline_once(*, full_retrain: bool = True):
    """Run data/model refresh pipeline and reload in-memory predictor contexts."""
    global _last_pipeline_run
    if not os.path.exists(config.RUN_ALL_PIPELINE):
        print(f"[refresh] Pipeline runner not found: {config.RUN_ALL_PIPELINE}")
        return False
    cmd = [sys.executable, config.RUN_ALL_PIPELINE]
    if not full_retrain:
        cmd.append("--skip-model-train")
    from shared.discord_ops import pipeline_event_label

    label = pipeline_event_label("website", full_retrain=full_retrain)
    _notify_ops_refresh(
        "pipeline_started",
        f"{label} started",
        description="On-demand website refresh is running (no BackendServer hook).",
        level="info",
        fields={"Trigger": "website", "Full retrain": str(full_retrain)},
    )
    try:
        proc = subprocess.run(
            cmd,
            cwd=config.PROJECT_DIR,
            timeout=3600,
            check=False,
        )
        if proc.returncode != 0:
            print(f"[refresh] Pipeline failed with rc={proc.returncode}.")
            _last_pipeline_run = datetime.now(ZoneInfo("America/New_York"))
            _save_last_refresh()
            _write_backend_run_status(False, trigger="website")
            _notify_ops_refresh(
                "pipeline_finished",
                f"{label} failed",
                description="Inline website refresh exited with a non-zero status.",
                level="error",
                fields={"Trigger": "website", "Return code": proc.returncode, "Full retrain": str(full_retrain)},
            )
            return False
        print(f"[refresh] Pipeline finished successfully (full_retrain={full_retrain}).")
    except subprocess.TimeoutExpired:
        print("[refresh] Pipeline timed out after 3600s.")
        _write_backend_run_status(False, trigger="website")
        _notify_ops_refresh(
            "pipeline_finished",
            f"{label} timed out",
            description="Inline website refresh exceeded 3600s.",
            level="error",
            fields={"Trigger": "website", "Full retrain": str(full_retrain)},
        )
        return False
    except Exception as exc:
        print(f"[refresh] Pipeline error: {exc}")
        _write_backend_run_status(False, trigger="website")
        _notify_ops_refresh(
            "pipeline_finished",
            f"{label} failed",
            description=str(exc),
            level="error",
            fields={"Trigger": "website", "Full retrain": str(full_retrain)},
        )
        return False

    _last_pipeline_run = datetime.now(ZoneInfo("America/New_York"))
    _save_last_refresh()
    _save_last_data_refresh()
    _invalidate_prediction_caches(reload_contexts=True)
    _write_backend_run_status(True, trigger="website")
    _notify_ops_refresh(
        "pipeline_finished",
        f"{label} finished",
        description="Inline website refresh completed successfully.",
        level="ok",
        fields={"Trigger": "website", "Full retrain": str(full_retrain)},
    )
    return True


# Scheduler removed — BackendServer handles pipeline scheduling.
# Previously _seconds_until_next_refresh, _daily_refresh_loop, and start_daily_refresh_scheduler were here.


def _should_run_startup_tasks(debug_mode):
    """Avoid running startup jobs twice when Flask reloader is enabled."""
    return (not debug_mode) or os.environ.get("WERKZEUG_RUN_MAIN") == "true"


def _valid_date_iso(s):
    """Return True if s matches YYYY-MM-DD (ISO 8601 date)."""
    return bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", s))


def _parse_utc_datetime_et(raw):
    """Parse a UTC timestamp to ET using stdlib only (avoids pandas/pytz).

    Returns (et_iso_str, et_time_label) or (None, None) when unparseable.
    """
    from datetime import datetime as _dt, timezone as _tz
    from zoneinfo import ZoneInfo as _ZoneInfo

    text = str(raw or "").strip()
    if not text:
        return None, None
    try:
        dt = _dt.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None, None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_tz.utc)
    et = dt.astimezone(_ZoneInfo("America/New_York"))
    et_iso = et.strftime("%Y-%m-%dT%H:%M:%S%z")
    time_label = et.strftime("%I:%M %p ET").lstrip("0")
    return et_iso, time_label


def _enrich_json_past_row(r):
    """Add display fields to a raw past_games.json row so it matches upcoming format."""
    comp = str(r.get("competition", "")).strip()
    home = str(r.get("home_team", "")).strip()
    away = str(r.get("away_team", "")).strip()
    c_home = r.get("canonical_home_team") or canonical_team_name(home, comp) or home
    c_away = r.get("canonical_away_team") or canonical_team_name(away, comp) or away
    r["canonical_home_team"] = c_home
    r["canonical_away_team"] = c_away
    if not r.get("sync_key"):
        m_date = (
            r.get("match_datetime_et")
            or r.get("match_datetime_utc")
            or r.get("match_date_iso")
            or r.get("match_date")
            or _past_row_date_iso(r)
        )
        r["sync_key"] = make_match_sync_key(m_date, comp, c_home, c_away)

    pred = str(r.get("predicted_result", "")).strip().upper()
    r["winner_label"] = (
        f"Pred: {home}" if pred == "H" else
        f"Pred: {away}" if pred == "A" else
        "Pred: Draw" if pred == "D" else ""
    )
    actual = str(r.get("actual_result", "")).strip().upper()
    if actual in {"H", "D", "A"}:
        r["is_correct"] = "1" if pred == actual else "0"
    else:
        r["is_correct"] = ""

    try:
        ph = float(r.get("prob_home", 0) or 0)
        pdv = float(r.get("prob_draw", 0) or 0)
        pa = float(r.get("prob_away", 0) or 0)
    except Exception:
        ph = pdv = pa = 0.0
    # Stored probabilities are usually percentages (13.5) but older rows hold
    # decimals (0.135): scale only decimal triples. Multiplying percentages
    # produced "1353.0" for a 13.53% probability.
    if 0.0 < ph + pdv + pa <= 1.0001:
        ph, pdv, pa = ph * 100, pdv * 100, pa * 100
    r["prob_home_text"] = _format_percent_value(ph)
    r["prob_draw_text"] = _format_percent_value(pdv)
    r["prob_away_text"] = _format_percent_value(pa)

    md = str(r.get("match_date", "")).strip()
    if md:
        try:
            dt = None
            if len(md) >= 10 and md[4] == "-" and md[7] == "-":
                try:
                    dt = datetime.strptime(md[:10], "%Y-%m-%d")
                except ValueError:
                    dt = None
            if dt is None:
                dt = pd.to_datetime(md, errors="coerce")
            if dt is not None and pd.notna(dt):
                r["weekday"] = dt.strftime("%A")
                r["date_label"] = dt.strftime("%B %d, %Y")
        except Exception:
            r["weekday"] = ""
            r["date_label"] = md
    else:
        r["weekday"] = ""
        r["date_label"] = ""

    utc_dt = str(r.get("match_datetime_utc", "")).strip()
    if utc_dt:
        et_iso, time_label = _parse_utc_datetime_et(utc_dt)
        if et_iso:
            r["match_datetime_et"] = et_iso
            r["time_label"] = time_label
        else:
            try:
                dt = pd.to_datetime(utc_dt, utc=True, errors="coerce")
                if pd.notna(dt):
                    dt = dt.tz_convert("America/New_York")
                    r["match_datetime_et"] = dt.strftime("%Y-%m-%dT%H:%M:%S%z")
                    r["time_label"] = dt.strftime("%I:%M %p ET").lstrip("0")
            except Exception:
                pass
    if "time_label" not in r:
        r["time_label"] = ""

    for score_key in ("actual_home_goals", "actual_away_goals", "home_score", "away_score"):
        v = r.get(score_key)
        if v is not None:
            try:
                r[score_key] = int(float(v))
            except (ValueError, TypeError):
                pass

    if r.get("home_score") is not None and r.get("actual_home_goals") is None:
        r["actual_home_goals"] = r["home_score"]
    if r.get("away_score") is not None and r.get("actual_away_goals") is None:
        r["actual_away_goals"] = r["away_score"]
    if r.get("actual_home_goals") is not None and r.get("home_score") is None:
        r["home_score"] = r["actual_home_goals"]
    if r.get("actual_away_goals") is not None and r.get("away_score") is None:
        r["away_score"] = r["actual_away_goals"]


def _past_row_date_iso(row: dict) -> str:
    """Normalize any past-game row to an ISO date (YYYY-MM-DD) in US/Eastern."""
    for key in (
        "match_date_iso",
        "match_date",
        "kickoff_utc",
        "kickoff_et",
        "match_datetime_utc",
        "completed_at",
        "scoreboard_date",
    ):
        raw = str(row.get(key, "") or "").strip()
        if not raw:
            continue
        # Pure calendar dates only — do not slice datetime stamps (UTC vs ET).
        if len(raw) == 10 and _valid_date_iso(raw):
            return raw
        # ESPN scoreboard stamps use YYYYMMDD.
        if len(raw) == 8 and raw.isdigit():
            try:
                return datetime.strptime(raw, "%Y%m%d").date().isoformat()
            except ValueError:
                pass
        try:
            from datetime import datetime as _dt, timezone as _tz

            text = raw.replace("Z", "+00:00")
            # Accept offsets like -0400 from ESPN ET stamps.
            if len(text) >= 5 and text[-5] in "+-" and text[-3] != ":":
                text = text[:-2] + ":" + text[-2:]
            parsed = _dt.fromisoformat(text)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=_tz.utc)
            return parsed.astimezone(ZoneInfo("America/New_York")).date().isoformat()
        except Exception:
            pass
        try:
            parsed = pd.to_datetime(raw, errors="coerce", utc=True)
            if pd.notna(parsed):
                if parsed.tzinfo is None:
                    parsed = parsed.tz_localize("UTC")
                return parsed.tz_convert("America/New_York").date().isoformat()
        except Exception:
            continue
    return ""


from shared.espn_status import NOT_PLAYED_STATUS_WORDS as _NOT_PLAYED_STATUS_WORDS  # noqa: E402


def _live_game_to_past_row(game: dict, competition: str | None = None) -> dict | None:
    """Convert a completed live-score game into a past-games API row.

    Only real finals qualify. ESPN reports postponed / cancelled / abandoned /
    suspended games with state ``post`` and a 0-0 placeholder score; those
    used to be archived as 0-0 results (an extra game + point for both sides,
    then the real result appeared again on the rescheduled date).
    """
    from accuracy_tracker import _compute_actual_result

    status_type = str(game.get("status_type") or "").strip().upper()
    if any(word in status_type for word in _NOT_PLAYED_STATUS_WORDS):
        return None
    status = str(game.get("status") or "").strip().lower()
    if status and status not in ("post", "final", "ft", "full_time", "finished", "completed"):
        return None

    try:
        hs = int(float(game.get("home_score")))
        aws = int(float(game.get("away_score")))
    except (TypeError, ValueError):
        return None
    actual = _compute_actual_result(hs, aws)
    if not actual:
        return None

    match_date_iso = _past_row_date_iso(game)
    if not match_date_iso:
        return None

    home = str(game.get("home_team", "")).strip()
    away = str(game.get("away_team", "")).strip()
    comp = str(competition or game.get("competition", "")).strip()
    if not home or not away:
        return None

    c_home = game.get("canonical_home_team") or canonical_team_name(home, comp) or home
    c_away = game.get("canonical_away_team") or canonical_team_name(away, comp) or away
    sync_k = game.get("sync_key") or make_match_sync_key(
        game.get("match_datetime_et") or game.get("kickoff_utc") or match_date_iso,
        comp,
        c_home,
        c_away,
    )

    row = {
        "match_date": match_date_iso,
        "match_date_iso": match_date_iso,
        "competition": comp,
        "home_team": home,
        "away_team": away,
        "canonical_home_team": c_home,
        "canonical_away_team": c_away,
        "sync_key": sync_k,
        "match_id": str(game.get("match_id", "") or "").strip(),
        "actual_home_goals": hs,
        "actual_away_goals": aws,
        "actual_result": actual,
        "home_score": hs,
        "away_score": aws,
        "match_datetime_utc": str(game.get("kickoff_utc", "") or game.get("match_datetime_utc", "")).strip(),
        "source": "live_score_history",
    }
    # Carry the stage (ESPN season slug) so league tables can exclude playoffs.
    for key in ("stage", "round", "season_slug"):
        value = str(game.get(key, "") or "").strip()
        if value:
            row[key] = value
    _enrich_json_past_row(row)
    return row


def _collect_live_past_game_rows(cutoff: str) -> list[dict]:
    """Return completed games from persisted and in-memory live scores."""
    from standings import _load_live_score_history

    rows: list[dict] = []
    seen: set[str] = set()

    def add_game(game: dict, competition: str | None = None) -> None:
        if str(game.get("status", "")).lower() != "post":
            return
        if str(game.get("match_id", "")).strip().lower().startswith("test-"):
            return
        row = _live_game_to_past_row(game, competition)
        if not row:
            return
        date_iso = _past_row_date_iso(row)
        if not date_iso or date_iso < cutoff:
            return
        if _is_placeholder_game(row):
            return
        ck = "|".join(
            [
                date_iso,
                str(row.get("competition", "")).strip().lower(),
                str(row.get("home_team", "")).strip().lower(),
                str(row.get("away_team", "")).strip().lower(),
            ]
        )
        if not ck or ck in seen:
            return
        seen.add(ck)
        rows.append(row)

    for game in _load_live_score_history(from_date=cutoff):
        add_game(game)

    try:
        from live_poller import _live_scores, _live_scores_lock

        with _live_scores_lock:
            for comp_name, comp_data in _live_scores.items():
                for game in comp_data.get("games", []):
                    add_game(game, comp_name)
    except Exception:
        pass

    return rows


_PAST_GAME_PREDICTION_LOOKUP_CACHE: dict[str, dict] | None = None
_PAST_GAME_PREDICTION_LOOKUP_CACHE_TIME: float = 0.0
_PAST_GAME_PREDICTION_LOOKUP_LOCK = threading.Lock()
_PAST_GAME_PREDICTION_LOOKUP_TTL: float = 300.0


def _build_past_game_prediction_lookup() -> dict[str, dict]:
    """Index prediction rows by match key for enriching live results.

    Prefers API-shaped SQLite upcoming rows when present, then CSV enrichment.
    Cached for up to 300 seconds or until pipeline cache invalidation.
    """
    global _PAST_GAME_PREDICTION_LOOKUP_CACHE, _PAST_GAME_PREDICTION_LOOKUP_CACHE_TIME
    now = time.time()
    with _PAST_GAME_PREDICTION_LOOKUP_LOCK:
        if (
            _PAST_GAME_PREDICTION_LOOKUP_CACHE is not None
            and (now - _PAST_GAME_PREDICTION_LOOKUP_CACHE_TIME) < _PAST_GAME_PREDICTION_LOOKUP_TTL
        ):
            return _PAST_GAME_PREDICTION_LOOKUP_CACHE

    lookup: dict[str, dict] = {}

    def _index_row(row: dict) -> None:
        date_iso = _past_row_date_iso(row)
        if not date_iso:
            return
        comp = str(row.get("competition", "")).strip()
        home = str(row.get("home_team", "")).strip()
        away = str(row.get("away_team", "")).strip()
        c_home = row.get("canonical_home_team") or canonical_team_name(home, comp) or home
        c_away = row.get("canonical_away_team") or canonical_team_name(away, comp) or away
        sync_k = row.get("sync_key") or make_match_sync_key(date_iso, comp, c_home, c_away)

        keys_to_index = []
        mid_val = str(row.get("match_id", "") or "").strip()
        if mid_val:
            keys_to_index.append(f"mid:{mid_val}")
        if sync_k:
            keys_to_index.append(sync_k)
        if date_iso and c_home and c_away:
            keys_to_index.append(f"{date_iso}|{c_home.lower()}|{c_away.lower()}")
        legacy_ck = "|".join([date_iso, comp.lower(), home.lower(), away.lower()])
        if legacy_ck.strip("|"):
            keys_to_index.append(legacy_ck)

        from shared.sqlite_store import _row_has_prediction

        row_has_pred = _row_has_prediction(row)
        for k in keys_to_index:
            existing = lookup.get(k)
            if existing and _past_row_looks_api_complete(existing) and not _past_row_looks_api_complete(row):
                continue
            # A settled result without odds (cup ESPN backfill) must never hide
            # the fixture's stored prediction.
            if existing and not row_has_pred and _row_has_prediction(existing):
                continue
            lookup[k] = row

    has_sqlite = False
    try:
        from shared import sqlite_store as store

        store.ensure_store()
        if store.count_rows("upcoming_games") > 0:
            for row in store.load_upcoming_games():
                if isinstance(row, dict):
                    _index_row(row)
            has_sqlite = True
        # For past games, only load the last 30 days to enrich recent live games without scanning historical archive
        if store.count_rows("past_games") > 0:
            cutoff_date = (datetime.now(timezone.utc).date() - timedelta(days=30)).isoformat()
            for row in store.load_past_games(from_date=cutoff_date):
                if isinstance(row, dict):
                    _index_row(row)
            has_sqlite = True
    except Exception:
        has_sqlite = False

    if not has_sqlite or not lookup:
        for source, csv_path in (
            ("global", config.GLOBAL_UPCOMING_FILE),
            ("mls", config.MLS_UPCOMING_FILE),
            ("extra", config.EXTRA_UPCOMING_FILE),
            ("cups", config.CUP_UPCOMING_FILE),
            ("national", config.NATIONAL_UPCOMING_FILE),
            ("friendlies", config.FRIENDLIES_UPCOMING_FILE),
        ):
            pred_rows, _, _ = _load_upcoming_rows(csv_path, source, date_range="completed", fixtures_only=True)
            for row in pred_rows:
                _index_row(row)

    with _PAST_GAME_PREDICTION_LOOKUP_LOCK:
        _PAST_GAME_PREDICTION_LOOKUP_CACHE = lookup
        _PAST_GAME_PREDICTION_LOOKUP_CACHE_TIME = now
    return lookup


def _merge_prediction_onto_past_row(row: dict, lookup: dict[str, dict]) -> dict:
    """Attach pre-match prediction fields when a CSV/SQLite row exists for the fixture.

    Copies the full upcoming API field set so past-games responses match
    ``/api/upcoming`` row shape (probs, markets, form, ratings, etc.).
    """
    date_iso = _past_row_date_iso(row)
    if not date_iso:
        return row
    comp = str(row.get("competition", "")).strip()
    home = str(row.get("home_team", "")).strip()
    away = str(row.get("away_team", "")).strip()
    c_home = row.get("canonical_home_team") or canonical_team_name(home, comp) or home
    c_away = row.get("canonical_away_team") or canonical_team_name(away, comp) or away
    sync_k = row.get("sync_key") or make_match_sync_key(date_iso, comp, c_home, c_away)

    pred = lookup.get(sync_k) if sync_k else None
    if not pred and date_iso and c_home and c_away:
        pred = lookup.get(f"{date_iso}|{c_home.lower()}|{c_away.lower()}")
    if not pred:
        legacy_ck = "|".join([date_iso, comp.lower(), home.lower(), away.lower()])
        pred = lookup.get(legacy_ck)
    if not pred:
        return row
    merged = dict(row)
    # Prefer non-empty prediction fields; keep live actual scores / results.
    preserve = {
        "actual_home_goals",
        "actual_away_goals",
        "actual_result",
        "home_score",
        "away_score",
        "is_correct",
        "match_id",
        "status",
        "completed_at",
    }
    for key, value in pred.items():
        if key in preserve:
            continue
        if value in (None, "", [], {}):
            continue
        if merged.get(key) in (None, "", [], {}):
            merged[key] = value
        elif key.startswith("prob_") or key.startswith("pred_") or key in {
            "winner_label",
            "predicted_result",
            "prediction_key",
            "prediction_quality",
            "has_prediction",
            "prediction_note",
            "reasoning",
            "correct_score_dist",
            "double_chance",
            "total_goals_dist",
            "first_to_score",
            "clean_sheet",
            "last_5_home",
            "last_5_away",
            "home_attack_rating",
            "home_defence_rating",
            "away_attack_rating",
            "away_defence_rating",
            "prob_home_text",
            "prob_draw_text",
            "prob_away_text",
            "weekday",
            "date_label",
            "time_label",
            "match_datetime_et",
            "match_datetime_utc",
            "schedule_only",
            "probability_reasoning",
            "odds_home",
            "odds_draw",
            "odds_away",
        }:
            merged[key] = value
    merged["upcoming_prediction"] = dict(pred)
    merged["prematch_prediction"] = dict(pred)
    _enrich_json_past_row(merged)
    return merged


def _past_row_looks_api_complete(row: dict) -> bool:
    """True when a stored row already has the upcoming/past-games API shape."""
    if not isinstance(row, dict):
        return False
    if row.get("prob_home_text") not in (None, ""):
        return True
    if row.get("has_prediction") is not None and row.get("winner_label") not in (None, ""):
        return True
    if row.get("correct_score_dist") not in (None, {}, []):
        return True
    return False


_CSV_ONLY_UPCOMING_SOURCES = frozenset({"global", "mls", "extra", "national", "friendlies"})


def _prune_superseded_upcoming_rows(store, source: str, synced_since: str, synced_rows: list[dict]) -> int:
    """Delete stored rows of ``source`` that this sync replaced under another key.

    A stored future row (tomorrow ET onward) that this sync did not rewrite is
    removed only when the sync wrote the same fixture (date, competition,
    canonical club pair) under a different key, or when it is schedule-only
    and a synced row on that date / competition shares one of its clubs (an
    old name for the other side, e.g. "Racing Club" for Racing Genk, which
    showed every Genk game twice, once without a prediction). The CSVs are
    windowed, so rows with no synced counterpart are kept.
    """
    tomorrow = (datetime.now(ZoneInfo("America/New_York")).date() + timedelta(days=1)).isoformat()
    stale = store.load_untouched_upcoming_rows(source, synced_since, tomorrow)
    if not stale:
        return 0

    def _canon(team, comp):
        return (canonical_team_name(str(team or ""), comp) or str(team or "")).strip().lower()

    pairs = set()
    sides: dict = {}
    for r in synced_rows:
        d = str(r.get("match_date_iso") or "")[:10]
        comp = str(r.get("competition") or "")
        h, a = _canon(r.get("home_team"), comp), _canon(r.get("away_team"), comp)
        pairs.add((d, comp, frozenset({h, a})))
        sides.setdefault((d, comp), set()).update({h, a})
    doomed = []
    for r in stale:
        d, comp = str(r.get("match_date_iso") or "")[:10], str(r.get("competition") or "")
        h, a = _canon(r.get("home_team"), comp), _canon(r.get("away_team"), comp)
        if (d, comp, frozenset({h, a})) in pairs:
            doomed.append(r["storage_key"])
            continue
        schedule_only = str(r.get("schedule_only") or "").strip().lower() in {"1", "true"} or \
            str(r.get("has_prediction") or "").strip().lower() in {"0", "false"}
        if schedule_only and ({h, a} & sides.get((d, comp), set())):
            doomed.append(r["storage_key"])
    return store.delete_upcoming_rows(doomed)


def sync_api_shaped_predictions_to_sqlite() -> dict:
    """Upsert full upcoming-API-shaped rows into SQLite from prediction CSVs.

    Uses the same ``_load_upcoming_rows`` enrichment as ``/api/upcoming`` and
    ``/api/past-games`` so the DB stores (and can later serve) identical fields.
    """
    try:
        from shared import sqlite_store as store
    except Exception as exc:
        return {"ok": False, "error": str(exc)}

    sources = (
        ("global", config.GLOBAL_UPCOMING_FILE),
        ("mls", config.MLS_UPCOMING_FILE),
        ("extra", config.EXTRA_UPCOMING_FILE),
        ("cups", config.CUP_UPCOMING_FILE),
        ("national", config.NATIONAL_UPCOMING_FILE),
        ("friendlies", config.FRIENDLIES_UPCOMING_FILE),
        ("womens", config.WOMENS_UPCOMING_FILE),
    )
    totals = {"ok": True, "upserted": 0, "by_source": {}, "past_upserted": 0}
    store.ensure_store()
    for source, csv_path in sources:
        if not csv_path or not os.path.exists(csv_path):
            totals["by_source"][source] = {"missing": True}
            continue
        try:
            rows, _, _ = _load_upcoming_rows(csv_path, source, date_range="all")
        except Exception as exc:
            totals["by_source"][source] = {"error": str(exc)}
            continue
        api_rows = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            stored = _json_safe_row(dict(row))
            if not stored.get("match_date_iso"):
                stored["match_date_iso"] = _past_row_date_iso(stored)
            stored["source"] = source
            _enrich_json_past_row(stored)
            api_rows.append(stored)
        synced_since = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        result = store.upsert_upcoming_games(api_rows, source=source)
        # The CSV is the only writer for these sources: drop their future rows
        # this sync did not rewrite (renamed / removed fixtures). Cups also
        # gets rows from Project_UEFA_Cups, women's replaces its own set.
        if api_rows and result.get("upserted", 0) > 0 and source in _CSV_ONLY_UPCOMING_SOURCES:
            try:
                totals.setdefault("pruned_superseded", {})[source] = _prune_superseded_upcoming_rows(
                    store, source, synced_since, api_rows)
            except Exception as exc:
                totals.setdefault("pruned_superseded_errors", {})[source] = str(exc)
        settled = [r for r in api_rows if str(r.get("actual_result", "")).strip().upper() in {"H", "D", "A"}]
        past_result = store.upsert_past_games(settled) if settled else {"upserted": 0}
        totals["upserted"] += result.get("upserted", 0)
        totals["past_upserted"] += past_result.get("upserted", 0)
        totals["by_source"][source] = {
            "rows": len(api_rows),
            "upserted": result.get("upserted", 0),
            "settled": len(settled),
            "past_upserted": past_result.get("upserted", 0),
        }
    try:
        totals["pruned_stale_upcoming"] = store.prune_stale_upcoming_games()
    except Exception as exc:
        totals["pruned_stale_upcoming_error"] = str(exc)
    try:
        import accuracy_metrics

        totals["accuracy_snapshot_rows"] = accuracy_metrics.record_daily_snapshot()
    except Exception as exc:
        totals["accuracy_snapshot_error"] = str(exc)
    return totals


def _past_game_storage_key(row: dict) -> str:
    """Stable dedupe key for past_games.json rows."""
    date_iso = _past_row_date_iso(row)
    if not date_iso:
        return ""
    return "|".join(
        [
            date_iso,
            str(row.get("competition", "")).strip().lower(),
            str(row.get("home_team", "")).strip().lower(),
            str(row.get("away_team", "")).strip().lower(),
        ]
    )


_JSON_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _sanitize_for_json(value):
    """Recursively coerce API payloads into strict JSON-safe Python values.

    NaN / inf -> None, numpy scalars -> Python numbers, datetimes -> ISO
    strings, control characters (except tab / newline / CR) stripped from
    strings. Strings are checked with one regex search instead of being
    rebuilt character by character (this ran ~4M times per cold
    ``/api/past-games``).
    """
    if value is None:
        return None
    if isinstance(value, str):
        if _JSON_CONTROL_CHARS.search(value) is None:
            return value
        return _JSON_CONTROL_CHARS.sub("", value)
    if isinstance(value, dict):
        return {str(key): _sanitize_for_json(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_for_json(item) for item in value]
    if isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            return None
        return value
    if isinstance(value, np.floating):
        number = float(value)
        if number != number or number in (float("inf"), float("-inf")):
            return None
        return number
    if isinstance(value, np.integer):
        return int(value)
    if isinstance(value, np.bool_):
        return bool(value)
    if isinstance(value, (datetime, pd.Timestamp)):
        return value.isoformat()
    return value


def _json_safe_row(row: dict) -> dict:
    """Make an upcoming API row JSON-serializable for past_games.json."""
    sanitized = _sanitize_for_json(row)
    return sanitized if isinstance(sanitized, dict) else {}


def archive_todays_games_to_past_games_file() -> int:
    """Append enriched completed rows to past_games.json.

    Runs a full consolidate every 10 calls; intermediate runs merge new unique
    rows. Storage retention defaults to forever (``BTS_PAST_GAMES_RETENTION_DAYS``);
    a never-pruned JSONL journal and ``past_games.prev.json`` backup protect
    against accidental loss. The ``/api/past-games`` display window is separate.
    """
    today_str = datetime.now(ZoneInfo("America/New_York")).date().isoformat()
    # Collection window for *sourcing* settled rows from upcoming CSVs (not
    # storage retention). Look back far enough that a missed day still archives.
    collection_cutoff = (
        datetime.now(ZoneInfo("America/New_York")).date() - timedelta(days=30)
    ).isoformat()

    csv_sources = [
        ("global", config.GLOBAL_UPCOMING_FILE),
        ("mls", config.MLS_UPCOMING_FILE),
        ("extra", config.EXTRA_UPCOMING_FILE),
        ("cups", config.CUP_UPCOMING_FILE),
        ("national", config.NATIONAL_UPCOMING_FILE),
        ("friendlies", config.FRIENDLIES_UPCOMING_FILE),
    ]
    extra_sources = [
        ("global", os.path.join(config.PROJECT_DIR, "Output", "Upcoming", "all_upcoming.csv")),
        ("global", os.path.join(config.PROJECT_DIR, "Output", "Europe", "Upcoming", "europe_upcoming.csv")),
        ("global", os.path.join(config.PROJECT_DIR, "Output", "National", "Upcoming", "national_upcoming.csv")),
    ]

    all_rows: list[dict] = []
    seen: set[str] = set()
    for source, csv_path in csv_sources + extra_sources:
        if not csv_path or not os.path.exists(csv_path):
            continue
        try:
            rows, _, _ = _load_upcoming_rows(csv_path, source, date_range="completed")
        except Exception:
            continue
        for row in rows:
            date_iso = _past_row_date_iso(row)
            if not date_iso or date_iso < collection_cutoff or date_iso > today_str:
                continue
            actual = str(row.get("actual_result", "")).strip().upper()
            if actual not in {"H", "D", "A"}:
                continue
            if _is_placeholder_game(row):
                continue
            ck = _past_game_storage_key(row)
            if not ck or ck in seen:
                continue
            seen.add(ck)
            stored = _json_safe_row(dict(row))
            stored["match_date_iso"] = date_iso
            _enrich_json_past_row(stored)
            all_rows.append(stored)

    # Second, authoritative source: completed rows from live_history.json so
    # standalone competitions (UCL/UEL/Conference League, national-team
    # friendlies) that never appear in the upcoming CSVs are never lost.
    prediction_lookup = _build_past_game_prediction_lookup()
    for row in _collect_live_past_game_rows(collection_cutoff):
        date_iso = _past_row_date_iso(row)
        if not date_iso or date_iso < collection_cutoff or date_iso > today_str:
            continue
        actual = str(row.get("actual_result", "")).strip().upper()
        if actual not in {"H", "D", "A"}:
            continue
        if _is_placeholder_game(row):
            continue
        ck = _past_game_storage_key(row)
        if not ck or ck in seen:
            continue
        seen.add(ck)
        enriched = _merge_prediction_onto_past_row(dict(row), prediction_lookup)
        stored = _json_safe_row(enriched)
        stored["match_date_iso"] = date_iso
        _enrich_json_past_row(stored)
        all_rows.append(stored)

    if not all_rows:
        return 0

    past_dir = os.path.dirname(config.PAST_GAMES_FILE)
    counter_path = os.path.join(past_dir, ".past_games_counter")

    # Read existing key index for dedup
    existing_by_key: dict[str, dict] = {}
    if os.path.exists(config.PAST_GAMES_FILE):
        try:
            with open(config.PAST_GAMES_FILE, "r", encoding="utf-8-sig") as fh:
                existing = json.load(fh)
            if not isinstance(existing, list):
                raise ValueError("past_games.json must contain a JSON list")
        except Exception as exc:
            print(f"[past-games] Refusing to overwrite unreadable archive: {exc}")
            return 0
        for row in existing:
            if isinstance(row, dict):
                ck = _past_game_storage_key(row)
                if ck:
                    existing_by_key[ck] = row

    inserted = 0
    journal_rows = []
    for row in all_rows:
        ck = _past_game_storage_key(row)
        if not ck:
            continue
        if ck not in existing_by_key:
            existing_by_key[ck] = row
            journal_rows.append(row)
            inserted += 1

    if not inserted:
        return 0

    # Read consolidation counter; consolidate (full rewrite) every 10 runs
    run_count = 1
    try:
        if os.path.exists(counter_path):
            with open(counter_path, "r") as f:
                run_count = int(f.read().strip()) + 1
    except Exception:
        run_count = 1

    retention_days = 0
    try:
        retention_days = max(0, int(os.environ.get("BTS_PAST_GAMES_RETENTION_DAYS", "0").strip() or "0"))
    except ValueError:
        retention_days = 0

    if run_count >= 10:
        before = len(existing_by_key)
        if retention_days > 0:
            cutoff_str = (
                datetime.now(ZoneInfo("America/New_York")).date() - timedelta(days=retention_days)
            ).isoformat()
            merged = [
                r for r in existing_by_key.values()
                if not _past_row_date_iso(r) or _past_row_date_iso(r) >= cutoff_str
            ]
        else:
            merged = list(existing_by_key.values())
        pruned = before - len(merged)
        run_count = 0
        label = f"consolidated ({inserted} new, {pruned} pruned)"
    else:
        merged = list(existing_by_key.values())
        pruned = 0
        label = f"inserted {inserted} new rows (skipping prune; next consolidate in {10 - run_count} runs)"

    # Append-only journal + previous snapshot before rewrite.
    try:
        journal_path = getattr(config, "PAST_GAMES_JOURNAL_FILE", "") or os.path.join(
            past_dir, "past_games_journal.jsonl"
        )
        os.makedirs(past_dir, exist_ok=True)
        with open(journal_path, "a", encoding="utf-8") as fh:
            for row in journal_rows:
                fh.write(json.dumps(row, ensure_ascii=False, default=str))
                fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
    except Exception as exc:
        print(f"[past-games] journal append skipped: {exc}")

    backup_path = getattr(config, "PAST_GAMES_BACKUP_FILE", "") or os.path.join(
        past_dir, "past_games.prev.json"
    )
    if os.path.exists(config.PAST_GAMES_FILE):
        try:
            import shutil

            shutil.copy2(config.PAST_GAMES_FILE, backup_path)
        except Exception as exc:
            print(f"[past-games] backup skipped: {exc}")

    os.makedirs(past_dir, exist_ok=True)
    fd, temporary_path = tempfile.mkstemp(
        prefix=".past-games-", suffix=".json", dir=past_dir
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(merged, fh, indent=2, ensure_ascii=False, default=str)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(temporary_path, config.PAST_GAMES_FILE)
    finally:
        if os.path.exists(temporary_path):
            os.unlink(temporary_path)

    try:
        with open(counter_path, "w") as f:
            f.write(str(run_count))
    except Exception:
        pass

    try:
        from shared import sqlite_store as _sqlite_store

        # Upsert only newly inserted rows; full merge already lives in JSON.
        _sqlite_store.upsert_past_games(journal_rows)
    except Exception as exc:
        print(f"[past-games] sqlite upsert skipped: {exc}")

    print(f"[past-games] {label} → past_games.json ({len(merged)} total)")
    return inserted


def _is_test_live_game(r) -> bool:
    """Return True for synthetic live-score rows that should never surface in the UI."""
    match_id = str(r.get("match_id", "")).strip().lower()
    if match_id.startswith("test-") or "test-past-games" in match_id:
        return True
    source = str(r.get("source", "")).strip().lower()
    if source == "test":
        return True
    return False


def _is_placeholder_game(r):
    """Return True if a game dict is a placeholder (not a real match)."""
    if _is_test_live_game(r):
        return True
    for key in ("home_team", "away_team"):
        val = str(r.get(key, "")).lower()
        if "group" in val or "third place" in val or "winner" in val or "runner" in val:
            return True
    return False


def _week_based_cutoff():
    """Return ISO date string for the retention cutoff (30 days ago)."""
    today_local = datetime.now(ZoneInfo("America/New_York")).date()
    return (today_local - timedelta(days=30)).isoformat()
