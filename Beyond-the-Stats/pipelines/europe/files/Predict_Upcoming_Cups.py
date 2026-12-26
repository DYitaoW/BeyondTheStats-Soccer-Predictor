
import os as _os_paths_setup
import sys as _sys_paths_setup
_FILES_DIR = _os_paths_setup.path.dirname(_os_paths_setup.path.abspath(__file__))
_REGION_DIR = _os_paths_setup.path.dirname(_FILES_DIR)  # pipelines/europe
_SP_DIR = _os_paths_setup.path.dirname(_os_paths_setup.path.dirname(_REGION_DIR))  # Beyond-the-Stats
if _SP_DIR not in _sys_paths_setup.path:
    _sys_paths_setup.path.insert(0, _SP_DIR)
from shared import paths as _bts_paths
if str(_bts_paths.SHARED_DIR) not in _sys_paths_setup.path:
    _sys_paths_setup.path.insert(0, str(_bts_paths.SHARED_DIR))
BASE_DIR = str(_bts_paths.SP_DIR)  # europe uses project-level Data/
PREDICTIONS_DIR = str(_bts_paths.OUTPUT_PRED_CUPS)
PROJECT_DIR = str(_bts_paths.SP_DIR)
import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
import unicodedata
from datetime import UTC, datetime
from zoneinfo import ZoneInfo
import requests
import joblib
import pandas as pd
from shared import probability_calibration as _prob_calibration  # noqa: E402

sys.path.insert(0, os.path.dirname(__file__))
# PROJECT_DIR kept from shared.paths bootstrap
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import Download_Latest_Data as download_latest
import espn_api_cache
import Predict_Match as pm
import season_calendar
import team_mapping_groups as tmg
import UEFA_Data_Manager as uefa

# --- CONFIGURATION CONSTANTS ---

#needs to be changed in the future for predictions using sklearn before next season start!!!

# BASE_DIR set by shared.paths bootstrap above
RAW_DATA_DIR = os.path.join(BASE_DIR, "Data", "Raw_Data")

PREDICTIONS_FILE = os.path.join(PREDICTIONS_DIR, "upcoming_cup_predictions.csv") # NEW OUTPUT FILE
PRESEASON_DIR = os.path.join(os.path.dirname(__file__), "preseason")
PRESEASON_CUP_FIXTURES_FILE = os.path.join(PRESEASON_DIR, "2026_27_cup_fixture_fallback.json")
PRESEASON_LEAGUE_FALLBACK_FILE = os.path.join(PRESEASON_DIR, "2026_27_league_team_fallback.json")
TEAM_MAPPING_FILE = str(_bts_paths.TEAM_NAME_MAPPING_MASTER)
FOOTBALL_DATA_API_BASE = "https://api.football-data.org/v4"


def rebuild_model_cache_once():
    """Rebuild the global model cache in non-interactive mode."""
    predict_script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "Predict_Match.py")
    proc = subprocess.run(
        [sys.executable, predict_script, "--build-cache-only"],
        cwd=BASE_DIR,
        text=True,
        capture_output=True,
        check=False,
        timeout=3600,
    )
    if proc.returncode != 0:
        stderr = (proc.stderr or "").strip()
        stdout = (proc.stdout or "").strip()
        message = stderr or stdout or f"exit code {proc.returncode}"
        raise RuntimeError(f"Auto-rebuild of model cache failed: {message}")


# ESPN scoreboard API template for each competition
ESPN_SCOREBOARD_API = "https://site.api.espn.com/apis/site/v2/sports/soccer/{espn_id}/scoreboard"
EASTERN_TZ = ZoneInfo("America/New_York")

# TheSportsDB API
THESPORTSDB_API_BASE = "https://www.thesportsdb.com/api/v1/json/123"
DEFAULT_CUP_FIXTURE_WINDOW_DAYS = 180
LEAGUES_CUP_COMPETITION = "North America/Leagues Cup"

# Map cup names to TheSportsDB league IDs (these IDs must be correct for each cup)
THESPORTSDB_LEAGUE_IDS = {
    "England/FA Cup": "4482",           # English FA Cup 4482
    "England/League Cup": "4570",     # English League Cup (EFL Cup) 4570
    "Europe/Champions League": "4480",             # UEFA Champions League 4480
    "Europe/Europa League": "4481",             # UEFA Europa League  4481
    "Europe/Conference League": "5071",            # UEFA Europa Conference League 5071
    "Italy/Coppa Italia": "4506",
    "Spain/Copa del Rey": "4483",
    "Germany/DFB-Pokal": "4485",
    "France/Coupe de France": "4484",
}

# --- TheSportsDB fixtures fetcher ---
def load_upcoming_matchweek_fixtures_from_thesportsdb(window_days, competition_name):
    league_id = THESPORTSDB_LEAGUE_IDS.get(competition_name)
    if not league_id:
        print(f"TheSportsDB: No league ID for {competition_name}")
        return pd.DataFrame()
    url = f"{THESPORTSDB_API_BASE}/eventsnextleague.php?id={league_id}"
    try:
        resp = requests.get(url, timeout=30)
        resp.raise_for_status()
        data = resp.json()
    except Exception as e:
        print(f"TheSportsDB API error for {competition_name}: {e}")
        return pd.DataFrame()
    events = data.get("events") or []
    if not events:
        print(f"TheSportsDB: No events found for {competition_name}")
        return pd.DataFrame()
    today = pd.Timestamp(datetime.now(UTC).date()).normalize()
    rows = []
    for event in events:
        # Parse date and filter by window
        date_str = event.get("dateEvent")
        if not date_str:
            continue
        match_date = pd.to_datetime(date_str, utc=True, errors="coerce")
        if pd.isna(match_date):
            continue
        match_date = match_date.tz_localize(None)
        if match_date < today:
            continue
        home_team = event.get("strHomeTeam", "").strip()
        away_team = event.get("strAwayTeam", "").strip()
        if not home_team or not away_team:
            continue
        match_time = event.get("strTime") or ""
        rows.append({
            "match_date": match_date,
            "match_datetime_et": match_time,
            "competition": competition_name,
            "home_team": home_team,
            "away_team": away_team,
        })
    fixtures = pd.DataFrame(rows)
    if fixtures.empty:
        print(f"TheSportsDB: No valid fixtures for {competition_name}")
        return fixtures
    fixtures = fixtures.sort_values(["match_date", "home_team", "away_team"]).reset_index(drop=True)
    fixtures = filter_to_next_fixture_window(fixtures, window_days, f"TheSportsDB {competition_name}")
    if fixtures.empty:
        print(f"TheSportsDB: No fixtures within anchored window for {competition_name}")
        return fixtures
    print(f"TheSportsDB: Loaded {len(fixtures)} fixtures for {competition_name}")
    return fixtures

# Define all target cups and their identifiers/names
CUP_COMPETITIONS = {
    "FA Cup": {
        "name": "England/FA Cup",
        "espn_id": "eng.fa",  # ESPN FA Cup
        "priority": 1,
        "api_source": "espn",
        "fixture_window_days": 180,
    },
    "Carabao Cup": {
        "name": "England/League Cup",
        "espn_id": "eng.league_cup",  # ESPN Carabao Cup (EFL Cup)
        "priority": 2,
        "api_source": "espn",
        "fixture_window_days": 180,
    },
    "UCL": {
        "name": "Europe/Champions League",
        "espn_id": "uefa.champions",  # ESPN UCL
        "priority": 3,
        "api_source": "espn",
        "fixture_window_days": 180,
    },
    "UEL": {
        "name": "Europe/Europa League",
        "espn_id": "uefa.europa",  # ESPN UEL
        "priority": 4,
        "api_source": "espn",
        "fixture_window_days": 180,
    },
    "UECL": {
        "name": "Europe/Conference League",
        "espn_id": "uefa.europa.conf",  # ESPN UECL
        "priority": 5,
        "api_source": "espn",
        "fixture_window_days": 180,
    },
    "Coppa Italia": {
        "name": "Italy/Coppa Italia",
        "espn_id": "ita.coppa_italia",
        "priority": 6,
        "api_source": "espn",
        "fixture_window_days": 180,
    },
    "Copa del Rey": {
        "name": "Spain/Copa del Rey",
        "espn_id": "esp.copa_del_rey",
        "priority": 7,
        "api_source": "espn",
        "fixture_window_days": 180,
    },
    "DFB-Pokal": {
        "name": "Germany/DFB-Pokal",
        "espn_id": "ger.dfb_pokal",
        "priority": 8,
        "api_source": "espn",
        "fixture_window_days": 180,
    },
    "Coupe de France": {
        "name": "France/Coupe de France",
        "espn_id": "fra.coupe_de_france",
        "priority": 9,
        "api_source": "espn",
        "fixture_window_days": 180,
    },
    "Leagues Cup": {
        "name": LEAGUES_CUP_COMPETITION,
        "espn_id": "concacaf.leagues.cup",
        "priority": 10,
        "api_source": "espn",
        "fixture_window_days": 180,
    },
    "US Open Cup": {
        "name": "United States/US Open Cup",
        "espn_id": "usa.open",
        "priority": 11,
        "api_source": "espn",
        "fixture_window_days": 180,
    },
}

AUTO_RESOLVE_CUP_COMPETITIONS = {
    "Italy/Coppa Italia",
    "Spain/Copa del Rey",
    "Germany/DFB-Pokal",
    "France/Coupe de France",
    "United States/US Open Cup",
    LEAGUES_CUP_COMPETITION,
}

UEFA_CUP_COMPETITIONS = {
    "Europe/Champions League",
    "Europe/Europa League",
    "Europe/Conference League",
}

CROSS_LEAGUE_CUP_COMPETITIONS = {
    LEAGUES_CUP_COMPETITION,
}

LEAGUES_CUP_SOURCE_COMPETITIONS = (
    "United States/MLS",
    "Mexico/Liga MX",
)

# Directory holding the real per-team MLS / Liga MX statistics used to give
# Leagues Cup clubs distinct (non-fallback) predictions.  The main
# Data/Team_Data only tracks European leagues, so without this merge every
# MLS/Liga MX side collapsed to an identical generic fallback row (→ identical
# 2% / 75% / 23%-style outputs for all Leagues Cup fixtures).
MLS_TEAM_DATA_DIR = os.path.join(str(_bts_paths.MLS_DATA_DIR), "Team_Data")

# League-strength defaults for the Leagues Cup source leagues.  MLS is loaded
    # from pipelines/mls/Data/Team_Data/league_strength.json; Liga MX has no tracked value
# anywhere, so it is seeded here (relative to the tracked European strengths).
# MLS is deliberately rated above Liga MX.
CROSS_LEAGUE_LEAGUE_STRENGTHS = {
    "United States/MLS": 0.85,
    "Mexico/Liga MX": 0.80,
}

# --- CORE CLASSES AND UTILITIES (Copied from original script) ---

class AveragedProbaClassifier:
    # Compatibility shim so old model_cache.pkl entries serialized from __main__
    # can be loaded when this script is the entrypoint.
    def __init__(self, models):
        self.models = models
        self.classes_ = models[0].classes_

    def predict_proba(self, X):
        matrices = [model.predict_proba(X) for model in self.models]
        return sum(matrices) / len(matrices)

    def predict(self, X):
        avg = self.predict_proba(X)
        idx = avg.argmax(axis=1)
        return self.classes_[idx]

MLS_COMPETITION_CODE = "MLS"
MLS_COMPETITION_NAME = "United States/MLS"
TEAM_KEY_ALIASES = {
    "caosasuna": "osasuna",
    "uslecce": "lecce",
    "borussiadortmund": "dortmund",
}

RESULT_COLUMNS = [
    "prediction_key",
    "created_at_utc",
    "match_date",
    "match_datetime_utc",
    "match_datetime_et",
    "competition",
    "home_team",
    "away_team",
    "display_home_team",
    "display_away_team",
    "schedule_only",
    "prediction_quality",
    "predicted_result",
    "probability_reasoning",
    "prob_home",
    "prob_draw",
    "prob_away",
    "pred_home_goals",
    "pred_away_goals",
    "pred_home_shots",
    "pred_away_shots",
    "pred_home_sot",
    "pred_away_sot",
    "actual_home_goals",
    "actual_away_goals",
    "actual_result",
    "is_correct",
    "settled_at_utc",
]


#additional functiosn

def load_prediction_store(path):
    if not os.path.exists(path):
        return pd.DataFrame(columns=RESULT_COLUMNS)
    frame = pd.read_csv(path)
    for col in RESULT_COLUMNS:
        if col not in frame.columns:
            frame[col] = ""
    frame = frame[RESULT_COLUMNS].copy()
    return frame.astype("object")


def load_results_index(raw_dir, api_token=None):
    """Load finished results for settling cup predictions.

    UEFA CL/EL/ECL finished matches are fetched from football-data.org here
    (cups-last, after league tables) rather than during global upcoming, so
    the early pipeline does not hit the API rate limit before tables finish.
    """
    results = {}

    if api_token:
        try:
            # Same package directory as this file — already on sys.path via bootstrap.
            import Predict_Upcoming_Matchweek as upcoming_mw

            uefa_results = upcoming_mw.load_uefa_cup_finished_matches_from_api(api_token)
            if uefa_results:
                results.update(uefa_results)
                print(f"  Loaded {len(uefa_results)} UEFA cup finished matches from API")
        except Exception as exc:
            print(f"Warning: UEFA cup finished API fetch skipped: {exc}")

    for root, _, files in os.walk(raw_dir):
        for name in files:
            if not name.endswith(".csv"):
                continue
            start_year = pm.parse_season_start_year(name)
            if start_year is None:
                continue

            full_path = os.path.join(root, name)
            rel_path = os.path.relpath(full_path, raw_dir)
            competition = competition_from_rel_path(rel_path)

            try:
                frame = pd.read_csv(full_path)
            except Exception:
                frame = pd.read_csv(full_path, encoding="latin-1", engine="python", on_bad_lines="skip")

            needed = {"Date", "HomeTeam", "AwayTeam", "FTHG", "FTAG", "FTR"}
            if not needed.issubset(frame.columns):
                continue

            frame = frame[frame["FTR"].astype(str).str.strip().isin({"H", "D", "A"})]
            frame = frame[frame["HomeTeam"].notna() & frame["AwayTeam"].notna()]
            if frame.empty:
                continue

            date_parsed = pd.to_datetime(frame["Date"], dayfirst=True, format="mixed", errors="coerce").dt.normalize()
            frame = frame[date_parsed.notna()]
            date_parsed = date_parsed.loc[frame.index]

            for idx, row in frame.iterrows():
                match_date = date_parsed.loc[idx]
                key = make_prediction_key(match_date, competition, row["HomeTeam"], row["AwayTeam"])
                if key not in results:
                    results[key] = {
                        "actual_home_goals": int(row["FTHG"]),
                        "actual_away_goals": int(row["FTAG"]),
                        "actual_result": str(row["FTR"]).strip(),
                    }
    return results


def merge_mls_team_data(context):
    """Merge real MLS / Liga MX per-team stats into the cup prediction context.

    The main ``Data/Team_Data`` pipeline only ingests European leagues, so the
    Leagues Cup teams would otherwise be unknown and would fall back to a
    generic identical row (giving identical odds for every Leagues Cup match).
    Here we overlay the real stats from ``pipelines/mls/Data/Team_Data`` (overall/season
    totals, head-to-head, current form, league strength) so each club keeps its
    own attacking/defensive profile.
    """
    overall = pm.load_json_if_exists(os.path.join(MLS_TEAM_DATA_DIR, "overall_teams.json"))
    season = pm.load_json_if_exists(os.path.join(MLS_TEAM_DATA_DIR, "season_teams.json"))
    h2h = pm.load_json_if_exists(os.path.join(MLS_TEAM_DATA_DIR, "head_to_head.json"))
    form = pm.load_json_if_exists(os.path.join(MLS_TEAM_DATA_DIR, "current_form.json"))
    ls = pm.load_json_if_exists(os.path.join(MLS_TEAM_DATA_DIR, "league_strength.json"))
    squad = pm.load_json_if_exists(os.path.join(MLS_TEAM_DATA_DIR, "mls_squad_values.json"))

    if not isinstance(overall, dict) or not isinstance(season, dict):
        return 0

    overall = pm.replace_nan_with_sentinel(overall)
    season = pm.replace_nan_with_sentinel(season)
    h2h = pm.replace_nan_with_sentinel(h2h) if isinstance(h2h, dict) else {}
    form = pm.replace_nan_with_sentinel(form) if isinstance(form, dict) else {"teams": {}}
    ls = pm.replace_nan_with_sentinel(ls) if isinstance(ls, dict) else {}
    squad = squad if isinstance(squad, dict) else {}

    ctx_overall = context.setdefault("overall_teams", {})
    ctx_season = context.setdefault("season_teams", {})
    ctx_h2h = context.setdefault("head_to_head", {})
    ctx_form = context.setdefault("current_form", {})
    if not isinstance(ctx_form, dict) or "teams" not in ctx_form or not isinstance(ctx_form["teams"], dict):
        ctx_form["teams"] = {}
    ctx_ls = context.setdefault("league_strength", {})
    ctx_squad = context.setdefault("_mls_squad_values", {})

    ctx_overall.update(overall)
    for season_key, teams in season.items():
        bucket = ctx_season.setdefault(season_key, {})
        bucket.update(teams)
    for team_a, opponents in h2h.items():
        if not isinstance(opponents, dict):
            continue
        ctx_h2h.setdefault(team_a, {}).update(opponents)
    for team_name, stats in (form.get("teams", {}) or {}).items():
        ctx_form["teams"].setdefault(team_name, stats)
    for comp, strength in ls.items():
        ctx_ls.setdefault(comp, strength)
    for comp, strength in CROSS_LEAGUE_LEAGUE_STRENGTHS.items():
        ctx_ls.setdefault(comp, strength)
    for team_name, info in (squad.get("teams", {}) or {}).items():
        if isinstance(info, dict) and isinstance(info.get("squad_value_eur_m"), (int, float)):
            ctx_squad.setdefault(team_name, float(info["squad_value_eur_m"]))

    # Map each merged team to its source league so league-strength lookups in
    # predict_fixture / build_features use MLS or Liga MX rather than the cup.
    team_comp_map = context.setdefault("team_competition_map", {})
    available = context.setdefault("available_teams", [])
    available_set = set(available)
    for season_key, teams in season.items():
        source = os.path.dirname(str(season_key)).replace("\\", "/") or ""
        if source in LEAGUES_CUP_SOURCE_COMPETITIONS:
            for team_name in teams:
                team_comp_map.setdefault(team_name, source)
                if team_name not in available_set:
                    available_set.add(team_name)
                    available.append(team_name)
    return len(overall)


def build_prediction_context():
    # This function loads the ML model and all necessary historical stats.
    # It assumes pm.load_training_matches and pm.MODEL_CACHE exist and are accessible.
    print("Building prediction context: Loading ML models and historical stats...")
    matches, season_files = pm.load_training_matches(pm.PROCESSED_DIR)

    if not os.path.exists(pm.MODEL_CACHE):
        print("[model-cache] cache missing; rebuilding model cache...")
        rebuild_model_cache_once()

    try:
        bundle = joblib.load(pm.MODEL_CACHE)
    except Exception as exc:
        print(f"[model-cache] failed to load cache ({exc.__class__.__name__}); rebuilding...")
        rebuild_model_cache_once()
        bundle = joblib.load(pm.MODEL_CACHE)

    fingerprint = pm.data_fingerprint(season_files)
    if bundle.get("fingerprint") != fingerprint:
        print("[model-cache] using cached models (data newer than cache; full retrain runs Tue/Fri)")

    required_keys = {
        "clf",
        "result_label_encoder",
        "home_goal_reg",
        "away_goal_reg",
        "home_shot_reg",
        "away_shot_reg",
        "home_sot_reg",
        "away_sot_reg",
        "train_columns",
    }
    missing = sorted(k for k in required_keys if k not in bundle)
    if missing:
        raise RuntimeError(
            "Model cache is missing required fields: " + ", ".join(missing) + ". Re-run Predict_Match.py."
        )

    overall_teams = pm.load_json_if_exists(os.path.join(pm.TEAM_DATA_DIR, "overall_teams.json"))
    season_teams = pm.load_json_if_exists(os.path.join(pm.TEAM_DATA_DIR, "season_teams.json"))
    head_to_head = pm.load_json_if_exists(os.path.join(pm.TEAM_DATA_DIR, "head_to_head.json"))
    current_form = pm.load_json_if_exists(os.path.join(pm.TEAM_DATA_DIR, "current_form.json"))
    league_strength = pm.load_json_if_exists(os.path.join(pm.TEAM_DATA_DIR, "league_strength.json")) or {}
    market_value_data = pm.load_json_if_exists(os.path.join(pm.TEAM_DATA_DIR, "team_top_market_value_players.json")) or {}
    dynamic_form = pm.build_dynamic_form_from_matches(matches)

    if (
        overall_teams is None
        or season_teams is None
        or head_to_head is None
        or current_form is None
        or not isinstance(overall_teams, dict)
        or len(overall_teams) == 0
    ):
        overall_teams, season_teams, head_to_head, current_form = pm.build_fallback_data(matches, season_files)

    overall_teams = pm.replace_nan_with_sentinel(overall_teams)
    season_teams = pm.replace_nan_with_sentinel(season_teams)
    head_to_head = pm.replace_nan_with_sentinel(head_to_head)
    current_form = pm.replace_nan_with_sentinel(current_form)
    league_strength = pm.replace_nan_with_sentinel(league_strength)
    market_value_data = pm.replace_nan_with_sentinel(market_value_data)

    if not isinstance(current_form, dict):
        current_form = {"teams": {}}
    if "teams" not in current_form or not isinstance(current_form["teams"], dict):
        current_form["teams"] = {}
    current_form["teams"].update(dynamic_form)
    clf = bundle["clf"]
    result_label_encoder = bundle["result_label_encoder"]
    home_goal_reg = bundle["home_goal_reg"]
    away_goal_reg = bundle["away_goal_reg"]
    home_shot_reg = bundle["home_shot_reg"]
    away_shot_reg = bundle["away_shot_reg"]
    home_sot_reg = bundle["home_sot_reg"]
    away_sot_reg = bundle["away_sot_reg"]
    train_columns = bundle["train_columns"]

    team_competition_map = {}
    for _, row in matches.iterrows():
        team_competition_map[row["HomeTeam"]] = row["competition"]
        team_competition_map[row["AwayTeam"]] = row["competition"]

    available_teams = sorted(set(matches["HomeTeam"].dropna()) | set(matches["AwayTeam"].dropna()))
    latest_season = season_files[-1].replace(".csv", "")
    latest_start_year = max(pm.parse_start_year_from_key(key) for key in season_teams.keys())

    ctx = {
        "clf": clf,
        "result_label_encoder": result_label_encoder,
        "home_goal_reg": home_goal_reg,
        "away_goal_reg": away_goal_reg,
        "home_shot_reg": home_shot_reg,
        "away_shot_reg": away_shot_reg,
        "home_sot_reg": home_sot_reg,
        "away_sot_reg": away_sot_reg,
        "overall_teams": overall_teams,
        "season_teams": season_teams,
        "head_to_head": head_to_head,
        "current_form": current_form,
        "league_strength": league_strength,
        "market_value_data": market_value_data,
        "train_columns": train_columns,
        "team_competition_map": team_competition_map,
        "available_teams": available_teams,
        "latest_season": latest_season,
        "latest_start_year": latest_start_year,
    }

    uefa.build_uefa_context(ctx)
    apply_preseason_league_fallback_to_context(ctx)
    merged_mls = merge_mls_team_data(ctx)
    if merged_mls:
        print(f"[mls-merge] Loaded real per-team stats for {merged_mls} MLS/Liga MX teams")
    return ctx


def predict_fixture(row, context):
    raw_home = row["home_team"]
    raw_away = row["away_team"]
    competition = row["competition"]
    match_date = row["match_date"]
    match_datetime_utc = str(row.get("match_datetime_utc", "")).strip()
    match_datetime_et = str(row.get("match_datetime_et", "")).strip()

    if pm.is_placeholder_team(raw_home) or pm.is_placeholder_team(raw_away):
        return None

    home_team = str(row.get("mapped_home_team", "")).strip()
    away_team = str(row.get("mapped_away_team", "")).strip()
    if not home_team or not away_team or home_team == away_team:
        return None

    season_teams = context["season_teams"]
    competition_season = latest_season_for_competition(season_teams, competition, context["latest_season"])
    prediction_season = pm.choose_season_for_teams(home_team, away_team, season_teams, competition_season)
    inject_fallback_team(home_team, competition, prediction_season, context)
    inject_fallback_team(away_team, competition, prediction_season, context)
    _uefa_leagues = context.get("_uefa_team_league", {})
    prediction_start_year = pm.parse_start_year_from_key(prediction_season)
    season_coeff = pm.season_recency_coefficient(context["latest_start_year"], prediction_start_year)

    home_comp = context["team_competition_map"].get(home_team, competition)
    away_comp = context["team_competition_map"].get(away_team, competition)
    # Override with real league when UEFA data is available
    real_home = _uefa_leagues.get(home_team)
    real_away = _uefa_leagues.get(away_team)
    if real_home:
        home_comp = real_home
    if real_away:
        away_comp = real_away

    match_input = pm.build_match_input(home_team, away_team)
    X_match = pm.build_features(
        match_input,
        prediction_season,
        competition,
        season_coeff,
        context["overall_teams"],
        context["season_teams"],
        context["head_to_head"],
        context["current_form"],
        context["league_strength"],
        home_competition_override=home_comp,
        away_competition_override=away_comp,
    )
    X_match = pd.get_dummies(X_match, columns=["competition"], dtype=float)
    X_match = X_match.reindex(columns=context["train_columns"], fill_value=0.0)

    probabilities = {"H": 0.0, "D": 0.0, "A": 0.0}
    proba_values = context["clf"].predict_proba(X_match)[0]
    for idx, encoded_label in enumerate(context["clf"].classes_):
        label = context["result_label_encoder"].inverse_transform([encoded_label])[0]
        probabilities[label] = float(proba_values[idx])

    # --- Inline probability adjustment logic from Predict_Match.py ---
    home_league_strength = float(context.get("league_strength", {}).get(home_comp, 0.85))
    away_league_strength = float(context.get("league_strength", {}).get(away_comp, 0.85))
    strength_delta = home_league_strength - away_league_strength
    strength_gap = abs(strength_delta)
    draw_scale = 1.0
    if strength_gap >= 0.08:
        draw_scale = max(0.65, 1.0 - strength_gap)
        old_draw = probabilities.get("D", 0.0)
        probabilities["D"] = old_draw * draw_scale
        carry = old_draw - probabilities["D"]
        if carry > 0:
            non_draw_total = probabilities.get("H", 0.0) + probabilities.get("A", 0.0)
            if non_draw_total > 0:
                probabilities["H"] += carry * (probabilities.get("H", 0.0) / non_draw_total)
                probabilities["A"] += carry * (probabilities.get("A", 0.0) / non_draw_total)
        total_prob = probabilities.get("H", 0.0) + probabilities.get("D", 0.0) + probabilities.get("A", 0.0)
        if total_prob > 0:
            probabilities["H"] /= total_prob
            probabilities["D"] /= total_prob
            probabilities["A"] /= total_prob

    # Directional league-strength correction
    league_direction_shift = max(-0.14, min(0.14, 0.30 * strength_delta))
    if league_direction_shift != 0.0:
        if league_direction_shift > 0:
            transfer = min(league_direction_shift, probabilities.get("A", 0.0))
            probabilities["H"] += transfer
            probabilities["A"] -= transfer
        else:
            transfer = min(abs(league_direction_shift), probabilities.get("H", 0.0))
            probabilities["A"] += transfer
            probabilities["H"] -= transfer
        total_prob = probabilities.get("H", 0.0) + probabilities.get("D", 0.0) + probabilities.get("A", 0.0)
        if total_prob > 0:
            probabilities["H"] /= total_prob
            probabilities["D"] /= total_prob
            probabilities["A"] /= total_prob

    # No home_advantage or market_value shift for cups (skip those steps)

    # Reduce draw probability

    probabilities = pm.reduce_draw_probability(probabilities)
    probabilities = pm.blend_historical_prior(
        probabilities,
        home_team,
        away_team,
        context["season_teams"].get(prediction_season, {}),
        competition=competition,
        is_neutral=bool(row.get("is_neutral_site", False)),
        league_strength=context.get("league_strength", {}),
    )

    # Cross-league / sparse-H2H cups: blend domestic position × UEFA country
    # coefficient so odds do not collapse toward equal thirds.
    try:
        cup_prior = uefa.cup_matchup_prior(
            home_team,
            away_team,
            is_neutral=bool(row.get("is_neutral_site", False)),
            uefa_coefficients=context.get("uefa_coefficients"),
            uefa_team_registry=context.get("uefa_team_registry"),
            uefa_squad_values=context.get("uefa_squad_values"),
            uefa_domestic_tables=context.get("uefa_domestic_tables"),
        )
        if cup_prior:
            cross_league = bool(home_comp and away_comp and home_comp != away_comp)
            prior_w = 0.45 if cross_league else 0.25
            probabilities = uefa.blend_probs_with_cup_prior(
                probabilities, cup_prior, prior_weight=prior_w
            )
    except Exception:
        pass

    seed = pm.prediction_randomizer_seed(home_team, away_team, competition, prediction_season)

    # --- Randomizer delta logic by cup type ---
    # European cups use EU_RANDOMIZER_MAX_DELTA, domestic cups use a lower value, unknowns use a fallback
    CUP_RANDOMIZER_DELTAS = {
        "Europe/Champions League": pm.EU_RANDOMIZER_MAX_DELTA,
        "Europe/Europa League": pm.EU_RANDOMIZER_MAX_DELTA,
        "Europe/Conference League": pm.EU_RANDOMIZER_MAX_DELTA,
        "England/FA Cup": 0.045,  # Domestic cup, lower randomness
        "England/League Cup": 0.045,
        "Italy/Coppa Italia": 0.045,
        "Spain/Copa del Rey": 0.045,
        "Germany/DFB-Pokal": 0.045,
        "France/Coupe de France": 0.045,
        "North America/Leagues Cup": 0.045,
    }
    # If not mapped, use 0.035 for unknown cup competitions
    randomizer_delta = CUP_RANDOMIZER_DELTAS.get(competition, 0.035)
    probabilities = pm.apply_probability_randomizer(
        probabilities,
        randomizer_delta,
        seed=seed,
    )

    prediction = max(probabilities, key=probabilities.get)
    pred_home_goals = max(0.0, float(context["home_goal_reg"].predict(X_match)[0]))
    pred_away_goals = max(0.0, float(context["away_goal_reg"].predict(X_match)[0]))
    pred_home_shots = max(0.0, float(context["home_shot_reg"].predict(X_match)[0]))
    pred_away_shots = max(0.0, float(context["away_shot_reg"].predict(X_match)[0]))
    pred_home_sot = max(0.0, float(context["home_sot_reg"].predict(X_match)[0]))
    pred_away_sot = max(0.0, float(context["away_sot_reg"].predict(X_match)[0]))

    key = make_prediction_key(match_date, competition, home_team, away_team)
    return {
        "prediction_key": key,
        "created_at_utc": datetime.now(UTC).replace(microsecond=0).isoformat(),
        "match_date": match_date.strftime("%Y-%m-%d"),
        "match_datetime_utc": match_datetime_utc,
        "match_datetime_et": match_datetime_et,
        "competition": competition,
        "home_team": home_team,
        "away_team": away_team,
        "display_home_team": str(row.get("home_team", "")).strip(),
        "display_away_team": str(row.get("away_team", "")).strip(),
        "schedule_only": "0",
        "prediction_quality": "prediction",
        "predicted_result": prediction,
        "probability_reasoning": pm.build_reasoning_string(
            home_team, away_team, competition, probabilities,
            float(pred_home_goals), float(pred_away_goals),
            season_coeff=season_coeff,
            randomizer_delta=randomizer_delta,
            is_cup=True,
        ),
        "prob_home": round(probabilities["H"], 6),
        "prob_draw": round(probabilities["D"], 6),
        "prob_away": round(probabilities["A"], 6),
        "pred_home_goals": round(pred_home_goals, 3),
        "pred_away_goals": round(pred_away_goals, 3),
        "pred_home_shots": round(pred_home_shots, 3),
        "pred_away_shots": round(pred_away_shots, 3),
        "pred_home_sot": round(pred_home_sot, 3),
        "pred_away_sot": round(pred_away_sot, 3),
        "actual_home_goals": None,
        "actual_away_goals": None,
        "actual_result": None,
        "is_correct": None,
        "settled_at_utc": None,
        "display_home_team": str(row.get("home_team", "")).strip(),
        "display_away_team": str(row.get("away_team", "")).strip(),
        "schedule_only": "0",
        "prediction_quality": "prediction",
    }


def build_schedule_only_row(row, context=None):
    raw_home = str(row.get("home_team", "")).strip()
    raw_away = str(row.get("away_team", "")).strip()
    competition = str(row.get("competition", "")).strip()
    match_date = row.get("match_date")
    if match_date is None or pd.isna(match_date):
        return None
    match_date = pd.Timestamp(match_date).normalize()
    home_team = str(row.get("mapped_home_team", "")).strip() or raw_home
    away_team = str(row.get("mapped_away_team", "")).strip() or raw_away
    if not home_team or not away_team or home_team == away_team:
        home_team = raw_home
        away_team = raw_away
    if not home_team or not away_team:
        return None
    key = make_prediction_key(match_date, competition, home_team, away_team)

    # Prefer domestic×coefficient strength prior over blank 0/0/0 odds so
    # Track / Project_UEFA Monte Carlo still has differentiated matchups.
    ph = pd_ = pa = 0.0
    hg = ag = None
    predicted = ""
    reasoning = (
        "Prediction unavailable — fixture listed without odds "
        "(model failure, missing data, or placeholder team)."
    )
    quality = "no_prediction"
    schedule_only = "1"
    if context is not None:
        try:
            prior = uefa.cup_matchup_prior(
                home_team,
                away_team,
                is_neutral=bool(row.get("is_neutral_site", False)),
                uefa_coefficients=context.get("uefa_coefficients"),
                uefa_team_registry=context.get("uefa_team_registry"),
                uefa_squad_values=context.get("uefa_squad_values"),
                uefa_domestic_tables=context.get("uefa_domestic_tables"),
            )
            if prior:
                ph, pd_, pa = float(prior["H"]), float(prior["D"]), float(prior["A"])
                hg = prior.get("pred_home_goals")
                ag = prior.get("pred_away_goals")
                predicted = max({"H": ph, "D": pd_, "A": pa}, key=lambda k: {"H": ph, "D": pd_, "A": pa}[k])
                reasoning = (
                    f"Cup strength prior (domestic×coeff) "
                    f"H={ph:.3f} D={pd_:.3f} A={pa:.3f}"
                )
                quality = "strength_prior"
                schedule_only = "0"
        except Exception:
            pass

    return {
        "prediction_key": key,
        "created_at_utc": datetime.now(UTC).replace(microsecond=0).isoformat(),
        "match_date": match_date.strftime("%Y-%m-%d"),
        "match_datetime_utc": str(row.get("match_datetime_utc", "")).strip(),
        "match_datetime_et": str(row.get("match_datetime_et", "")).strip(),
        "competition": competition,
        "home_team": home_team,
        "away_team": away_team,
        "display_home_team": raw_home,
        "display_away_team": raw_away,
        "schedule_only": schedule_only,
        "prediction_quality": quality,
        "predicted_result": predicted,
        "probability_reasoning": reasoning,
        "prob_home": round(ph, 6) if ph else 0.0,
        "prob_draw": round(pd_, 6) if pd_ else 0.0,
        "prob_away": round(pa, 6) if pa else 0.0,
        "pred_home_goals": hg,
        "pred_away_goals": ag,
        "pred_home_shots": None,
        "pred_away_shots": None,
        "pred_home_sot": None,
        "pred_away_sot": None,
        "actual_home_goals": None,
        "actual_away_goals": None,
        "actual_result": None,
        "is_correct": None,
        "settled_at_utc": None,
    }


def settle_predictions(predictions_df, results_index):
    if predictions_df.empty:
        return predictions_df, 0

    settled_count = 0
    now_utc = datetime.now(UTC).replace(microsecond=0).isoformat()

    for idx, row in predictions_df.iterrows():
        key = row["prediction_key"]
        if not isinstance(key, str) or key not in results_index:
            continue
        if str(row.get("actual_result", "")).strip() in {"H", "D", "A"}:
            continue

        result = results_index[key]
        predictions_df.at[idx, "actual_home_goals"] = result["actual_home_goals"]
        predictions_df.at[idx, "actual_away_goals"] = result["actual_away_goals"]
        predictions_df.at[idx, "actual_result"] = result["actual_result"]
        predictions_df.at[idx, "is_correct"] = (
            "1" if str(row.get("predicted_result", "")).strip() == result["actual_result"] else "0"
        )
        predictions_df.at[idx, "settled_at_utc"] = now_utc
        settled_count += 1

    return predictions_df, settled_count


def drop_completed_predictions(predictions_df, results_index):
    if predictions_df.empty:
        return predictions_df, 0
    if not isinstance(results_index, dict) or not results_index:
        return predictions_df, 0
    frame = predictions_df.copy()
    keep_mask = ~frame["prediction_key"].astype(str).isin(set(results_index.keys()))
    dropped = int((~keep_mask).sum())
    frame = frame[keep_mask].copy()
    return frame, dropped


def dedupe_predictions(predictions_df):
    if predictions_df.empty:
        return predictions_df

    frame = predictions_df.copy()
    def canonical_fixture_key(row):
        parsed_date = parse_match_date(row.get("match_date"))
        if parsed_date is None:
            return str(row.get("prediction_key", ""))
        home_key = normalize_team_key(row.get("home_team", ""))
        away_key = normalize_team_key(row.get("away_team", ""))
        team_pair = sorted([home_key, away_key])
        return f"{parsed_date.strftime('%Y-%m-%d')}|{row.get('competition', '')}|{team_pair[0]}|{team_pair[1]}"

    frame["canonical_prediction_key"] = frame.apply(canonical_fixture_key, axis=1)
    frame = frame.sort_values(["created_at_utc", "prediction_key"], na_position="last")
    frame = frame.drop_duplicates(subset=["canonical_prediction_key"], keep="last")
    frame["prediction_key"] = frame["canonical_prediction_key"]
    frame = frame.drop(columns=["canonical_prediction_key"])
    return frame


def keep_only_current_fixtures(predictions_df, fixtures_df):
    if predictions_df.empty or fixtures_df.empty:
        return predictions_df.iloc[0:0].copy()

    fixture_keys = set()
    for _, row in fixtures_df.iterrows():
        match_date = parse_match_date(row.get("match_date"))
        competition = str(row.get("competition", "")).strip()
        home_team = str(row.get("mapped_home_team", "") or row.get("home_team", "")).strip()
        away_team = str(row.get("mapped_away_team", "") or row.get("away_team", "")).strip()
        if match_date is None or not competition or not home_team or not away_team:
            continue
        fixture_keys.add(make_prediction_key(match_date, competition, home_team, away_team))

    if not fixture_keys:
        return predictions_df.iloc[0:0].copy()

    # Keep only fixtures that still belong to the latest cup slate.
    frame = predictions_df.copy()
    keep_mask = frame["prediction_key"].astype(str).isin(fixture_keys)
    return frame[keep_mask].copy()


def parse_cli_args():
    parser = argparse.ArgumentParser(
        description="Predict next cup fixtures and track outcomes for later comparison."
    )
    parser.add_argument(
        "--refresh-download",
        action="store_true",
        help="Download the latest raw CSV files first using Download_Latest_Data.py.",
    )
    parser.add_argument(
        "--window-days",
        type=int,
        default=DEFAULT_CUP_FIXTURE_WINDOW_DAYS,
        help="Fallback days after a cup's first upcoming fixture for cups without a configured fixture window.",
    )
    parser.add_argument(
        "--api-token",
        type=str,
        default=os.getenv("FOOTBALL_DATA_API_TOKEN", "").strip(),
        help="football-data.org API token. Defaults to FOOTBALL_DATA_API_TOKEN env var.",
    )
    return parser.parse_args()


def competition_from_rel_path(rel_path):
    return os.path.dirname(rel_path).replace("\\", "/") or "Unknown"


def parse_match_date(value):
    date_value = pd.to_datetime(value, dayfirst=True, format="mixed", errors="coerce")
    if pd.isna(date_value):
        return None
    return date_value.normalize()


def calculate_fixture_window_end(window_days, start_date=None):
    # Anchor to the supplied start date, usually the cup's first upcoming fixture date.
    today = pd.Timestamp(start_date or datetime.now(UTC).date())
    today = today.normalize()
    window_days = max(0, int(window_days))

    # Full-season windows include every remaining scheduled fixture.
    if window_days >= 90:
        return today + pd.Timedelta(days=window_days)

    min_window_end = today + pd.Timedelta(days=window_days)
    # Short windows extend through the next Tuesday to keep Friday-to-Tuesday blocks together.
    days_to_tuesday = (1 - today.weekday()) % 7
    if days_to_tuesday == 0:
        days_to_tuesday = 7
    next_tuesday = today + pd.Timedelta(days=days_to_tuesday)
    return max(min_window_end, next_tuesday)


def cup_fixture_window_days(cup_data, fallback_window_days):
    try:
        return int(cup_data.get("fixture_window_days", fallback_window_days))
    except (TypeError, ValueError):
        return int(fallback_window_days)


def filter_to_next_fixture_window(fixtures, window_days, label):
    if fixtures.empty:
        return fixtures

    frame = fixtures.copy()
    frame["match_date"] = pd.to_datetime(frame["match_date"], errors="coerce").dt.normalize()
    frame = frame[frame["match_date"].notna()].copy()
    if frame.empty:
        return frame

    today = pd.Timestamp(datetime.now(UTC).date()).normalize()
    _, cutoff_date = season_calendar.cup_lookahead_bounds(
        today,
        lookahead_days=window_days,
    )
    filtered = frame[
        (frame["match_date"] >= today) & (frame["match_date"] <= cutoff_date)
    ].reset_index(drop=True)
    print(
        f"{label}: Cup rolling window {today.date()} through {cutoff_date.date()} "
        f"({window_days} days, {len(filtered)} fixtures)."
    )
    return filtered


def make_prediction_key(match_date, competition, home_team, away_team):
    home_key = normalize_team_key(home_team) or str(home_team).strip().lower()
    away_key = normalize_team_key(away_team) or str(away_team).strip().lower()
    team_pair = sorted([home_key, away_key])
    return (
        f"{match_date.strftime('%Y-%m-%d')}|{competition}|"
        f"{team_pair[0]}|{team_pair[1]}"
    )


def normalize_team_key(name):
    if not name:
        return ""
    text = unicodedata.normalize("NFKD", str(name))
    text = text.encode("ascii", "ignore").decode("ascii")
    text = text.lower().strip().replace("&", " and ")
    text = text.replace("'", "").replace(".", " ")
    text = text.replace("-", " ")
    parts = [p for p in text.split() if p]
    stop_words = {
        "fc", "cf", "ac", "ca", "afc", "us", "sc", "sv", "fk", "the", "club", "de", "calcio", "team", "football", "sociedad", "city", "united", "town", "athletic", "county", "albion", "wanderers", "hotspur",
    }
    parts = [p for p in parts if p not in stop_words]
    key = "".join(parts)
    return TEAM_KEY_ALIASES.get(key, key)


def load_team_mapping(path):
    """Load a mapping master plus any *_new.json overlays (master wins)."""
    return tmg.load_team_mapping(path)


def save_team_mapping(path, mapping):
    """Persist only NEW mapping entries to ``team_name_mapping_master_new.json``.

    The git-main master file (``team_name_mapping_master.json``) is never modified
    by the pipeline; auto-learned entries are appended to the ``*_new.json`` log so
    they can be reviewed and merged manually.  Returns the number of entries added.
    """
    added = tmg.save_team_mapping(path, mapping)
    if added:
        log_path = os.path.join(os.path.dirname(path), tmg.NEW_MAPPING_FILENAME)
        print(f"  Mapping: {added} new entries logged to {log_path}")
    return added


def load_shared_mapping():
    return load_team_mapping(TEAM_MAPPING_FILE)


def resolve_leagues_cup_team(raw_name, mapping, context):
    """Resolve a Leagues Cup team via MLS or Liga MX mappings."""
    api_name = str(raw_name).strip()
    if not api_name:
        return None
    known_teams = set(context.get("available_teams", []))
    team_competition_map = context.get("team_competition_map", {})
    for source_comp in LEAGUES_CUP_SOURCE_COMPETITIONS:
        mapped = str(mapping.get(source_comp, {}).get(api_name, "")).strip()
        if mapped:
            team_competition_map[mapped] = source_comp
            return mapped
        resolved = resolve_live_team_name(api_name, source_comp, context)
        if resolved:
            team_competition_map[resolved] = source_comp
            return resolved
    return None


_name_mapping_flat = None


def _load_name_mapping_flat():
    global _name_mapping_flat
    if _name_mapping_flat is not None:
        return _name_mapping_flat
    try:
        data = tmg.load_team_mapping(TEAM_MAPPING_FILE)
        flat = {}
        # Prefer longer / more specific canons when the same raw key appears
        # in multiple competitions (e.g. "Inter" Serie A vs Leagues Cup).
        # Men's competitions only (women's sides share bare club names).
        for comp, entries in tmg.mapping_for_side(data, womens=False).items():
            for k, v in entries.items():
                key = k.strip().lower()
                if not key:
                    continue
                # Leagues Cup / MLS Inter Miami aliases win over Serie A Inter.
                if key in {"inter", "miami", "inter miami", "inter miami cf"} and str(comp).startswith(
                    ("North America/", "United States/")
                ):
                    flat[key] = v
                    continue
                if key not in flat:
                    flat[key] = v
                    continue
                # Keep the longer canonical when colliding.
                if len(str(v)) > len(str(flat[key])):
                    flat[key] = v
        _name_mapping_flat = flat
    except Exception:
        _name_mapping_flat = {}
    return _name_mapping_flat


def resolve_live_team_name(raw_name, competition, context, mapping=None):
    valid_names = tmg.candidate_teams_for_competition(competition, context)

    raw = str(raw_name).strip()
    flat_map = _load_name_mapping_flat()
    mapped = flat_map.get(raw.lower())
    if mapped:
        if mapped in valid_names:
            return mapped
        if mapped in context["available_teams"]:
            return mapped

    if mapping is not None:
        canonical, _source = tmg.lookup_mapped_name(raw_name, competition, mapping)
        if canonical and canonical in context["available_teams"]:
            return canonical

    direct = pm.resolve_team_name(raw_name, valid_names)
    if direct:
        return direct

    return tmg.fuzzy_resolve_team_name(raw_name, valid_names)


def canonical_names_by_competition(context):
    team_competition_map = context.get("team_competition_map", {})
    available_teams = context.get("available_teams", [])
    by_comp = {}
    for team in available_teams:
        team_name = str(team).strip()
        competition = str(team_competition_map.get(team_name, "")).strip()
        if not team_name or not competition:
            continue
        by_comp.setdefault(competition, set()).add(team_name)
    return by_comp


def ensure_canonical_self_mappings(mapping, context):
    updated = dict(mapping) if isinstance(mapping, dict) else {}
    added = 0
    by_comp = canonical_names_by_competition(context)
    for competition, names in by_comp.items():
        updated.setdefault(competition, {})
        for team_name in names:
            if team_name not in updated[competition]:
                updated[competition][team_name] = team_name
                added += 1
    return updated, added


def update_team_mapping_from_fixtures(fixtures, context, mapping):
    updated = dict(mapping)
    new_entries = 0
    changed_entries = 0
    blanks_added = 0
    by_comp = canonical_names_by_competition(context)

    for _, row in fixtures.iterrows():
        competition = str(row.get("competition", "")).strip()
        if not competition:
            continue
        updated.setdefault(competition, {})
        canonical_names = by_comp.get(competition, set())

        for side_col in ["home_team", "away_team"]:
            api_name = str(row.get(side_col, "")).strip()
            if not api_name:
                continue
            existing = str(updated[competition].get(api_name, "")).strip()
            if not existing:
                resolved = resolve_live_team_name(api_name, competition, context, mapping=updated)
                target = resolved if resolved else (api_name if api_name in canonical_names else "")
                tmg.store_team_mapping(
                    updated,
                    competition,
                    api_name,
                    target,
                    propagate_country=True,
                    propagate_international=tmg.is_international_competition(competition),
                )
                new_entries += 1
                if not target:
                    blanks_added += 1
            elif existing:
                continue

    return updated, new_entries, changed_entries, blanks_added


def apply_team_mapping_to_fixtures(fixtures, mapping, context):
    mapped = fixtures.copy()
    known_teams = set(context.get("available_teams", []))

    def mapped_name(competition, api_name):
        competition = str(competition).strip()
        api_name = str(api_name).strip()
        canonical, _source = tmg.lookup_mapped_name(api_name, competition, mapping)
        if canonical and canonical in known_teams:
            return canonical
        if api_name in known_teams:
            return api_name
        if api_name in context.get("preseason_known_teams", set()):
            return api_name
        if competition in UEFA_CUP_COMPETITIONS:
            resolved = resolve_live_team_name(api_name, competition, context, mapping=mapping)
            if resolved:
                return resolved
            return api_name
        if competition in CROSS_LEAGUE_CUP_COMPETITIONS:
            resolved = resolve_leagues_cup_team(api_name, mapping, context)
            if resolved:
                return resolved
            return api_name
        if competition in AUTO_RESOLVE_CUP_COMPETITIONS:
            resolved = resolve_live_team_name(api_name, competition, context, mapping=mapping)
            if resolved:
                return resolved
        resolved = resolve_live_team_name(api_name, competition, context, mapping=mapping)
        if resolved:
            return resolved
        return ""

    mapped["mapped_home_team"] = mapped.apply(
        lambda row: mapped_name(row.get("competition", ""), row.get("home_team", "")),
        axis=1,
    )
    mapped["mapped_away_team"] = mapped.apply(
        lambda row: mapped_name(row.get("competition", ""), row.get("away_team", "")),
        axis=1,
    )
    return mapped


def latest_season_for_competition(season_teams, competition, fallback):
    best_key = None
    best_year = -1
    for season_key in season_teams.keys():
        if not str(season_key).startswith(f"{competition}/"):
            continue
        year = pm.parse_start_year_from_key(season_key)
        if year > best_year:
            best_year = year
            best_key = season_key
    return best_key or fallback


def mean_from_dicts(rows, key, default=0.0):
    if not rows:
        return float(default)
    values = []
    for row in rows:
        value = row.get(key, default)
        if pm.is_invalid_stat_value(value):
            continue
        values.append(float(value))
    if not values:
        return float(default)
    return float(sum(values) / len(values))


def _enrich_uefa_context_for_known_team(team_name, competition, season_key, context):
    """Attach UEFA domestic league + coefficient data for teams already in the DB.

    Cup predictions for known teams still use their trained overall/season/form
    rows, but should also use country/league coefficients and (when available)
    domestic table position — the same signals used for missing-team fallbacks.
    """
    if not str(competition or "").startswith("Europe/"):
        return
    if "uefa_coefficients" not in context:
        return
    uefa_data = uefa.lookup_team_data_for_fallback(
        team_name,
        context.get("uefa_coefficients"),
        context.get("uefa_team_registry"),
        context.get("uefa_squad_values"),
        context.get("uefa_domestic_tables"),
    )
    if not uefa_data or not uefa_data.get("league"):
        return
    real_league = uefa_data["league"]
    context.setdefault("league_strength", {})[real_league] = uefa_data["league_strength"]
    context.setdefault("_uefa_team_league", {})[team_name] = real_league
    context.setdefault("team_competition_map", {})[team_name] = real_league
    if uefa_data.get("squad_value_eur_m") is not None:
        context.setdefault("uefa_squad_values", {})[team_name] = uefa_data["squad_value_eur_m"]
    domestic = uefa_data.get("domestic") or {}
    if not domestic:
        return
    season_teams = context.setdefault("season_teams", {})
    season_bucket = season_teams.setdefault(season_key, {})
    existing = season_bucket.get(team_name) or {}
    played = max(1, int(domestic.get("played", existing.get("games", 1) or 1)))
    points = float(domestic.get("points", existing.get("points", 0) or 0))
    # Prefer live domestic table numbers when the local season row is empty/thin.
    if int(existing.get("games", 0) or 0) < 3:
        season_bucket[team_name] = {
            **existing,
            "games": played,
            "points": points,
            "avg_goals_scored": float(existing.get("avg_goals_scored", domestic.get("goals_for", 0) / played)),
            "avg_goals_conceded": float(existing.get("avg_goals_conceded", domestic.get("goals_against", 0) / played)),
        }


def inject_fallback_team(team_name, competition, season_key, context):
    overall_teams = context["overall_teams"]
    season_teams = context["season_teams"]
    current_form = context["current_form"]
    team_competition_map = context["team_competition_map"]
    available_teams = context["available_teams"]

    if team_name in overall_teams:
        team_competition_map.setdefault(team_name, competition)
        if team_name not in available_teams:
            available_teams.append(team_name)
        if team_name not in season_teams.get(season_key, {}):
            season_teams.setdefault(season_key, {})[team_name] = {"games": 0, "points": 0}
        # Known teams still get UEFA domestic-league mapping + coefficient /
        # table-position enrichment for Champions/Europa/Conference fixtures.
        _enrich_uefa_context_for_known_team(team_name, competition, season_key, context)
        return

    if competition in CROSS_LEAGUE_CUP_COMPETITIONS:
        comp_teams = [
            (t, c)
            for t, c in team_competition_map.items()
            if c in LEAGUES_CUP_SOURCE_COMPETITIONS
        ]
        if not comp_teams:
            for src in LEAGUES_CUP_SOURCE_COMPETITIONS:
                src_teams = [
                    t for t, c in team_competition_map.items()
                    if c == src or c == competition
                ]
                if src_teams:
                    comp_teams = [(t, src) for t in src_teams]
        league_strength = context.setdefault("league_strength", {})
        for src_comp, src_val in CROSS_LEAGUE_LEAGUE_STRENGTHS.items():
            league_strength.setdefault(src_comp, src_val)
        # Determine which source league this team belongs to
        team_src = team_competition_map.get(team_name)
        if team_src not in LEAGUES_CUP_SOURCE_COMPETITIONS:
            team_src = None
            for src in LEAGUES_CUP_SOURCE_COMPETITIONS:
                src_teams = [t for t, _ in comp_teams if _ == src]
                if team_name in src_teams:
                    team_src = src
                    break
        # Collect rows for the team's own league (preferred) or both leagues combined
        own_rows = [overall_teams[t] for t, _ in comp_teams if _ == team_src and t in overall_teams] if team_src else []
        fallback_rows = [overall_teams[t] for t, _ in comp_teams if t in overall_teams]
        rows = own_rows if own_rows else fallback_rows
        if rows:
            # Cross-league weighting: a club from a stronger league (MLS vs
            # Liga MX) or with a richer squad should not be forced onto an
            # identical league-average row.  Scale by (league_strength / 0.85)
            # and the squad-value factor, then let the per-match randomizer
            # add an uncertainty band in predict_fixture.
            src_strength = float(league_strength.get(team_src, 0.75)) if team_src else 0.75
            squad_val = context.get("_mls_squad_values", {}).get(team_name)
            value_scale = uefa.squad_value_scale_factor(squad_val)
            scale = max(0.6, min(1.2, src_strength / 0.85)) * value_scale
            overall_teams[team_name] = {
                "games": max(1, int(round(mean_from_dicts(rows, "games", 30)))),
                "goals_scored": mean_from_dicts(rows, "goals_scored", 40.0) * scale,
                "goals_conceded": mean_from_dicts(rows, "goals_conceded", 40.0) * (2.0 - scale),
                "home_games": max(1, int(round(mean_from_dicts(rows, "home_games", 15)))),
                "away_games": max(1, int(round(mean_from_dicts(rows, "away_games", 15)))),
                "home_goals_scored": mean_from_dicts(rows, "home_goals_scored", 20.0) * scale,
                "away_goals_scored": mean_from_dicts(rows, "away_goals_scored", 20.0) * scale,
                "avg_goals_scored": mean_from_dicts(rows, "avg_goals_scored", 1.35) * scale,
                "avg_goals_conceded": mean_from_dicts(rows, "avg_goals_conceded", 1.35) * (2.0 - scale),
                "avg_home_goals_scored": mean_from_dicts(rows, "avg_home_goals_scored", 1.45) * scale,
                "avg_home_goals_conceded": mean_from_dicts(rows, "avg_home_goals_conceded", 1.20) * (2.0 - scale),
                "avg_away_goals_scored": mean_from_dicts(rows, "avg_away_goals_scored", 1.20) * scale,
                "avg_away_goals_conceded": mean_from_dicts(rows, "avg_away_goals_conceded", 1.45) * (2.0 - scale),
                "avg_home_shots_for": mean_from_dicts(rows, "avg_home_shots_for", 12.0) * scale,
                "avg_home_shots_against": mean_from_dicts(rows, "avg_home_shots_against", 12.0) * (2.0 - scale),
                "avg_away_shots_for": mean_from_dicts(rows, "avg_away_shots_for", 10.5) * scale,
                "avg_away_shots_against": mean_from_dicts(rows, "avg_away_shots_against", 12.5) * (2.0 - scale),
                "weighted_avg_goals_scored": mean_from_dicts(rows, "weighted_avg_goals_scored", 1.35) * scale,
            }
            own_season = [s for src in ([team_src] if team_src else []) for s in list(season_teams.get(season_key, {}).values())]
            fallback_season = [s for src in LEAGUES_CUP_SOURCE_COMPETITIONS for s in list(season_teams.get(season_key, {}).values())]
            season_rows_list = own_season if own_season else fallback_season
            season_teams.setdefault(season_key, {})
            season_teams[season_key][team_name] = {
                "games": max(1, int(round(mean_from_dicts(season_rows_list, "games", 20)))),
                "points": mean_from_dicts(season_rows_list, "points", 28.0) * scale,
                "avg_goals_scored": mean_from_dicts(rows, "avg_goals_scored", 1.35) * scale,
                "avg_goals_conceded": mean_from_dicts(rows, "avg_goals_conceded", 1.35) * (2.0 - scale),
                "avg_home_goals_scored": mean_from_dicts(rows, "avg_home_goals_scored", 1.45) * scale,
                "avg_home_goals_conceded": mean_from_dicts(rows, "avg_home_goals_conceded", 1.20) * (2.0 - scale),
                "avg_away_goals_scored": mean_from_dicts(rows, "avg_away_goals_scored", 1.20) * scale,
                "avg_away_goals_conceded": mean_from_dicts(rows, "avg_away_goals_conceded", 1.45) * (2.0 - scale),
                "avg_home_shots_for": mean_from_dicts(rows, "avg_home_shots_for", 12.0) * scale,
                "avg_home_shots_against": mean_from_dicts(rows, "avg_home_shots_against", 12.0) * (2.0 - scale),
                "avg_away_shots_for": mean_from_dicts(rows, "avg_away_shots_for", 10.5) * scale,
                "avg_away_shots_against": mean_from_dicts(rows, "avg_away_shots_against", 12.5) * (2.0 - scale),
            }
            current_form.setdefault("teams", {})
            current_form["teams"].setdefault(
                team_name,
                {
                    "points_last_10": (12.0 if team_src != "Mexico/Liga MX" else 11.0) * scale,
                    "wins_last_10": int(round((4 if team_src != "Mexico/Liga MX" else 3) * scale)),
                    "losses_last_10": int(round((3 if team_src != "Mexico/Liga MX" else 4) * (2.0 - scale))),
                    "avg_goals_for_last_10": (1.3 if team_src != "Mexico/Liga MX" else 1.2) * scale,
                    "avg_goals_against_last_10": (1.3 if team_src != "Mexico/Liga MX" else 1.4) * (2.0 - scale),
                    "previous_match_win_odds": 2.8 if team_src != "Mexico/Liga MX" else 3.1,
                    "previous_match_draw_odds": 3.3,
                    "previous_match_lose_odds": 2.8 if team_src != "Mexico/Liga MX" else 2.5,
                },
            )
            team_competition_map[team_name] = team_src if team_src in LEAGUES_CUP_SOURCE_COMPETITIONS else competition
            if team_name not in available_teams:
                available_teams.append(team_name)
            return

    uefa_data = None
    if "uefa_coefficients" in context:
        uefa_data = uefa.lookup_team_data_for_fallback(
            team_name,
            context.get("uefa_coefficients"),
            context.get("uefa_team_registry"),
            context.get("uefa_squad_values"),
            context.get("uefa_domestic_tables"),
        )
    has_uefa = uefa_data and uefa_data["league"] is not None

    if has_uefa:
        real_league = uefa_data["league"]
        context.setdefault("league_strength", {})[real_league] = uefa_data["league_strength"]
        context.setdefault("_uefa_team_league", {})[team_name] = real_league
        if uefa_data["squad_value_eur_m"] is not None:
            context.setdefault("uefa_squad_values", {})[team_name] = uefa_data["squad_value_eur_m"]
        domestic = uefa_data.get("domestic")
        dom_ppg = uefa_data["domestic_ppg"]
        ls = uefa_data["league_strength"]
        # Combine the league coefficient with the team's own squad market
        # value: a side worth noticeably more/less than a typical squad in
        # a league of this strength nudges the synthetic attack/defense
        # estimate accordingly (used only for teams missing from the
        # training database — see the `if team_name in overall_teams` guard
        # above).
        value_scale = uefa.squad_value_scale_factor(uefa_data.get("squad_value_eur_m"))
        scale = max(0.6, min(1.2, ls / 0.85)) * value_scale
        base_gf = 1.35 * scale
        base_ga = 1.35 * scale
        home_gf = 1.45 * scale
        home_ga = 1.20 * scale
        away_gf = 1.20 * scale
        away_ga = 1.45 * scale
        base_shots = 11.0 * scale
        pts_last_10 = 12.0 * scale
        wins_last_10 = max(1, min(10, int(round(3.0 * scale))))
        form_gf = 1.2 * scale
        form_ga = 1.2 * scale
        if domestic:
            played = max(1, domestic.get("played", 20))
            pts = domestic.get("points", 28.0)
            gf = domestic.get("goals_for", 27)
            ga = domestic.get("goals_against", 27)
            domestic_gf_pg = gf / played
            domestic_ga_pg = ga / played
            avg_gf = 0.7 * domestic_gf_pg + 0.3 * base_gf
            avg_ga = 0.7 * domestic_ga_pg + 0.3 * base_ga
            ppg = pts / played
            pts_last_10 = min(30, ppg * 10)
            wins_last_10 = max(1, min(10, int(round((domestic.get("wins", 10) / played) * 10))))
            base_gf = avg_gf
            base_ga = avg_ga
            home_gf = avg_gf * 1.1
            home_ga = avg_ga * 0.9
            away_gf = avg_gf * 0.9
            away_ga = avg_ga * 1.1
            form_gf = avg_gf
            form_ga = avg_ga

        overall_teams[team_name] = {
            "games": max(1, int(round(played if domestic else 30))),
            "goals_scored": base_gf * 30,
            "goals_conceded": base_ga * 30,
            "home_games": max(1, int(round((played if domestic else 30) / 2))),
            "away_games": max(1, int(round((played if domestic else 30) / 2))),
            "home_goals_scored": home_gf * 15,
            "away_goals_scored": away_gf * 15,
            "avg_goals_scored": base_gf,
            "avg_goals_conceded": base_ga,
            "avg_home_goals_scored": home_gf,
            "avg_home_goals_conceded": home_ga,
            "avg_away_goals_scored": away_gf,
            "avg_away_goals_conceded": away_ga,
            "avg_home_shots_for": base_shots,
            "avg_home_shots_against": base_shots * 0.95,
            "avg_away_shots_for": base_shots * 0.85,
            "avg_away_shots_against": base_shots * 1.05,
            "weighted_avg_goals_scored": base_gf,
        }
        season_teams.setdefault(season_key, {})
        season_teams[season_key][team_name] = {
            "games": max(1, int(round(played if domestic else 20))),
            "points": (pts if domestic else 28.0),
            "avg_goals_scored": base_gf,
            "avg_goals_conceded": base_ga,
            "avg_home_goals_scored": home_gf,
            "avg_home_goals_conceded": home_ga,
            "avg_away_goals_scored": away_gf,
            "avg_away_goals_conceded": away_ga,
            "avg_home_shots_for": base_shots,
            "avg_home_shots_against": base_shots * 0.95,
            "avg_away_shots_for": base_shots * 0.85,
            "avg_away_shots_against": base_shots * 1.05,
        }
        current_form.setdefault("teams", {})
        current_form["teams"].setdefault(
            team_name,
            {
                "points_last_10": pts_last_10,
                "wins_last_10": wins_last_10,
                "losses_last_10": max(1, min(10, 10 - wins_last_10 - 3)),
                "avg_goals_for_last_10": form_gf,
                "avg_goals_against_last_10": form_ga,
                "previous_match_win_odds": 2.8 / scale,
                "previous_match_draw_odds": 3.3,
                "previous_match_lose_odds": 2.8 / scale,
            },
        )
    else:
        preseason_known = context.get("preseason_known_teams", set())
        is_preseason_only = team_name in preseason_known
        # Newly promoted / relegation-battling teams get a weakness factor:
        # fewer goals scored, more conceded, fewer points.
        prom = 0.85 if is_preseason_only else 1.0

        comp_teams = [t for t, comp in team_competition_map.items() if comp == competition]
        comp_overall_rows = [overall_teams[t] for t in comp_teams if t in overall_teams]
        season_rows = list(season_teams.get(season_key, {}).values()) if season_key in season_teams else []

        overall_teams[team_name] = {
            "games": max(1, int(round(mean_from_dicts(comp_overall_rows, "games", 30)))),
            "goals_scored": mean_from_dicts(comp_overall_rows, "goals_scored", 40.0) * prom,
            "goals_conceded": mean_from_dicts(comp_overall_rows, "goals_conceded", 40.0) / prom,
            "home_games": max(1, int(round(mean_from_dicts(comp_overall_rows, "home_games", 15)))),
            "away_games": max(1, int(round(mean_from_dicts(comp_overall_rows, "away_games", 15)))),
            "home_goals_scored": mean_from_dicts(comp_overall_rows, "home_goals_scored", 20.0) * prom,
            "away_goals_scored": mean_from_dicts(comp_overall_rows, "away_goals_scored", 20.0) * prom,
            "avg_goals_scored": mean_from_dicts(comp_overall_rows, "avg_goals_scored", 1.35) * prom,
            "avg_goals_conceded": mean_from_dicts(comp_overall_rows, "avg_goals_conceded", 1.35) / prom,
            "avg_home_goals_scored": mean_from_dicts(comp_overall_rows, "avg_home_goals_scored", 1.45) * prom,
            "avg_home_goals_conceded": mean_from_dicts(comp_overall_rows, "avg_home_goals_conceded", 1.20) / prom,
            "avg_away_goals_scored": mean_from_dicts(comp_overall_rows, "avg_away_goals_scored", 1.20) * prom,
            "avg_away_goals_conceded": mean_from_dicts(comp_overall_rows, "avg_away_goals_conceded", 1.45) / prom,
            "avg_home_shots_for": mean_from_dicts(comp_overall_rows, "avg_home_shots_for", 12.0) * prom,
            "avg_home_shots_against": mean_from_dicts(comp_overall_rows, "avg_home_shots_against", 12.0) / prom,
            "avg_away_shots_for": mean_from_dicts(comp_overall_rows, "avg_away_shots_for", 10.5) * prom,
            "avg_away_shots_against": mean_from_dicts(comp_overall_rows, "avg_away_shots_against", 12.5) / prom,
            "weighted_avg_goals_scored": mean_from_dicts(comp_overall_rows, "weighted_avg_goals_scored", 1.35) * prom,
        }
        prom_season = (0.75 if is_preseason_only else 1.0)
        season_teams.setdefault(season_key, {})
        season_teams[season_key][team_name] = {
            "games": max(1, int(round(mean_from_dicts(season_rows, "games", 20)))),
            "points": mean_from_dicts(season_rows, "points", 28.0) * prom_season,
            "avg_goals_scored": mean_from_dicts(season_rows, "avg_goals_scored", 1.30) * prom,
            "avg_goals_conceded": mean_from_dicts(season_rows, "avg_goals_conceded", 1.30) / prom,
            "avg_home_goals_scored": mean_from_dicts(season_rows, "avg_home_goals_scored", 1.45) * prom,
            "avg_home_goals_conceded": mean_from_dicts(season_rows, "avg_home_goals_conceded", 1.20) / prom,
            "avg_away_goals_scored": mean_from_dicts(season_rows, "avg_away_goals_scored", 1.15) * prom,
            "avg_away_goals_conceded": mean_from_dicts(season_rows, "avg_away_goals_conceded", 1.50) / prom,
            "avg_home_shots_for": mean_from_dicts(season_rows, "avg_home_shots_for", 12.0) * prom,
            "avg_home_shots_against": mean_from_dicts(season_rows, "avg_home_shots_against", 12.0) / prom,
            "avg_away_shots_for": mean_from_dicts(season_rows, "avg_away_shots_for", 10.5) * prom,
            "avg_away_shots_against": mean_from_dicts(season_rows, "avg_away_shots_against", 12.5) / prom,
        }
        current_form.setdefault("teams", {})
        form_prom = 0.80 if is_preseason_only else 1.0
        current_form["teams"].setdefault(
            team_name,
            {
                "points_last_10": 12.0 * form_prom,
                "wins_last_10": 3.0 * form_prom,
                "losses_last_10": max(1, 10 - int(round(3.0 * form_prom)) - 3),
                "avg_goals_for_last_10": 1.2 * prom,
                "avg_goals_against_last_10": 1.2 / prom,
                "previous_match_win_odds": 2.8 / form_prom,
                "previous_match_draw_odds": 3.3,
                "previous_match_lose_odds": 2.8 / form_prom,
            },
        )

    fallback_league = (
        context.get("_uefa_team_league", {}).get(team_name)
        or context.get("_preseason_team_league", {}).get(team_name)
    )
    team_competition_map[team_name] = fallback_league or competition
    if team_name not in available_teams:
        available_teams.append(team_name)


def find_latest_season_file_per_competition(raw_dir):
    latest = {}
    for root, _, files in os.walk(raw_dir):
        for name in files:
            if not name.endswith(".csv"):
                continue
            start_year = pm.parse_season_start_year(name)
            if start_year is None:
                continue
            full_path = os.path.join(root, name)
            rel_path = os.path.relpath(full_path, raw_dir)
            competition = competition_from_rel_path(rel_path)
            current = latest.get(competition)
            if current is None or start_year > current[0]:
                latest[competition] = (start_year, rel_path)
    return {competition: rel_path for competition, (_, rel_path) in latest.items()}


def fetch_json(url, headers=None, timeout=30):
    request = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = response.read().decode("utf-8")
    return json.loads(payload)


def load_preseason_json(path):
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as file:
            payload = json.load(file)
    except Exception as exc:
        print(f"Preseason fallback: could not read {path}: {exc}")
        return {}
    return payload if isinstance(payload, dict) else {}


TOP_FALLBACK_LEAGUES = frozenset({
    "England/Premier League",
    "Spain/La Liga",
    "Italy/Serie A",
    "Germany/Bundesliga",
    "France/Ligue 1",
})


def apply_preseason_league_fallback_to_context(context):
    """Inject provisional 2026-27 league context for top-5 domestic leagues.

    Only the big-5 European leagues (Premier League, La Liga, Serie A,
    Bundesliga, Ligue 1) use the preseason fallback.  Other leagues wait
    until their regular-season CSV appears and passes the month/team-count
    gates in ``_prefer_csv_path_a``.
    """
    payload = load_preseason_json(PRESEASON_LEAGUE_FALLBACK_FILE)
    leagues = payload.get("leagues", {}) if isinstance(payload, dict) else {}
    if not isinstance(leagues, dict):
        return context

    league_strength = context.setdefault("league_strength", {})
    team_competition_map = context.setdefault("team_competition_map", {})
    preseason_known = set(context.get("preseason_known_teams", set()))
    preseason_team_league = context.setdefault("_preseason_team_league", {})

    for league, info in leagues.items():
        if not isinstance(info, dict):
            continue
        league = str(league).strip()
        if not league:
            continue
        if league not in TOP_FALLBACK_LEAGUES:
            continue
        try:
            strength = float(info.get("league_strength"))
        except (TypeError, ValueError):
            country = str(info.get("country", "")).strip()
            strength = uefa.get_country_strength(country) if country else None
        if strength is not None:
            league_strength.setdefault(league, strength)

        for team_name in info.get("teams", []) or []:
            team_name = str(team_name).strip()
            if not team_name:
                continue
            team_competition_map.setdefault(team_name, league)
            preseason_team_league[team_name] = league
            preseason_known.add(team_name)

    context["preseason_known_teams"] = preseason_known
    return context


def load_preseason_cup_fixtures(window_days, competition_name):
    """Return provisional preseason fixtures for API smoke tests/offseason gaps."""
    payload = load_preseason_json(PRESEASON_CUP_FIXTURES_FILE)
    fixtures = payload.get("fixtures", []) if isinstance(payload, dict) else []
    if not isinstance(fixtures, list):
        return pd.DataFrame()

    today = pd.Timestamp(datetime.now(UTC).date()).normalize()
    rows = []
    for fixture in fixtures:
        if not isinstance(fixture, dict):
            continue
        if str(fixture.get("competition", "")).strip() != competition_name:
            continue
        home_team = str(fixture.get("home_team", "")).strip()
        away_team = str(fixture.get("away_team", "")).strip()
        if not home_team or not away_team:
            continue

        days_from_today = fixture.get("days_from_today")
        if days_from_today is not None:
            try:
                match_date = today + pd.Timedelta(days=int(days_from_today))
            except (TypeError, ValueError):
                continue
        else:
            match_date = pd.to_datetime(fixture.get("match_date"), errors="coerce")
            if pd.isna(match_date):
                continue
            match_date = match_date.normalize()
            if match_date < today:
                continue

        rows.append(
            {
                "match_date": match_date,
                "match_datetime_utc": str(fixture.get("match_datetime_utc", "")).strip(),
                "match_datetime_et": str(fixture.get("match_datetime_et", "")).strip(),
                "competition": competition_name,
                "home_team": home_team,
                "away_team": away_team,
                "fixture_source": "preseason_fallback",
            }
        )

    frame = pd.DataFrame(rows)
    if frame.empty:
        return frame
    frame = frame.sort_values(["match_date", "home_team", "away_team"]).reset_index(drop=True)
    frame = filter_to_next_fixture_window(frame, window_days, f"Preseason fallback {competition_name}")
    print(f"Preseason fallback: Loaded {len(frame)} provisional fixtures for {competition_name}.")
    return frame


def validate_cup_api_endpoints(timeout=15):
    """Probe ESPN cup scoreboard endpoints and report whether each returns data.

    The upcoming-cups loader handles empty event lists gracefully, but a 400/404
    here means the espn_id itself is wrong and should be fixed. This helper is
    intentionally side-effect-free so it can be used by smoke tests.
    """
    statuses = []
    for cup_name, cup_data in sorted(CUP_COMPETITIONS.items(), key=lambda item: item[1]["priority"]):
        espn_id = cup_data.get("espn_id")
        url = ESPN_SCOREBOARD_API.format(espn_id=espn_id)
        status = {
            "cup": cup_name,
            "competition": cup_data.get("name", ""),
            "espn_id": espn_id,
            "ok": False,
            "http_status": None,
            "events": 0,
            "error": "",
        }
        try:
            data = fetch_json(url, timeout=timeout)
            status["http_status"] = 200
            status["events"] = len(data.get("events") or [])
            status["ok"] = True
        except urllib.error.HTTPError as exc:
            status["http_status"] = exc.code
            status["error"] = f"HTTP {exc.code}"
        except Exception as exc:
            status["error"] = str(exc)
        statuses.append(status)
    return statuses


def load_upcoming_matchweek_fixtures_from_csv_fallback(window_days, competition_name):
    today = pd.Timestamp(datetime.now(UTC).date())
    source = download_latest.fetch_source_dataframe()
    needed = {"Date", "Home", "Away", "HG", "AG"}
    if not needed.issubset(source.columns):
        print(f"CSV Fallback: Missing required columns {needed}. Skipping.")
        return pd.DataFrame()

    frame = source.copy()
    frame["match_date"] = pd.to_datetime(frame["Date"], dayfirst=False, format="mixed", errors="coerce").dt.normalize()
    frame = frame[frame["match_date"].notna()]
    frame = frame[frame["Home"].notna() & frame["Away"].notna()]

    # Upcoming fixtures are usually rows without final goals yet.
    frame = frame[frame["HG"].isna() & frame["AG"].isna()]
    frame = frame[frame["match_date"] >= today]
    if frame.empty:
        print("CSV Fallback: No upcoming fixtures found.")
        return pd.DataFrame()

    frame = frame.rename(columns={"Home": "home_team", "Away": "away_team"})
    frame["competition"] = competition_name # Set the correct competition name
    fixtures = frame[["match_date", "competition", "home_team", "away_team"]].copy()
    fixtures["match_datetime_et"] = None
    fixtures = fixtures.sort_values(["match_date", "home_team", "away_team"]).reset_index(drop=True)
    fixtures = filter_to_next_fixture_window(fixtures, window_days, f"CSV Fallback {competition_name}")
    print(f"CSV Fallback: Successfully filtered down to {len(fixtures)} fixtures.")
    return fixtures


def load_upcoming_matchweek_fixtures_from_espn(window_days, competition_name, espn_id, lookahead_days=365):
    today = pd.Timestamp(datetime.now(UTC).date())
    rows = []
    seen = set()

    print(
        f"Attempting to load fixtures for competition: {competition_name} "
        f"(espn_id: {espn_id}) from ESPN...",
        flush=True,
    )

    # Smart crawl: UEFA rejects multi-day dates= ranges (HTTP 400). Walking every
    # calendar day for 180+ days × many cups previously hung the pipeline for an
    # hour before any cup Monte Carlo could start. Use Tue/Wed-only for UEFA and
    # merge the default scoreboard slate.
    end = today + pd.Timedelta(days=max(1, int(lookahead_days)))
    try:
        events = espn_api_cache.fetch_scoreboard_range(
            espn_id,
            today.date(),
            end.date(),
            include_default=True,
            progress_label=competition_name,
        )
    except Exception as e:
        print(f"ESPN API Error for {competition_name}: {e}", flush=True)
        events = []

    for event in events:
        if not isinstance(event, dict):
            continue
        event_date = pd.to_datetime(event.get("date"), utc=True, errors="coerce")
        if pd.isna(event_date):
            continue
        event_dt_et = event_date.tz_convert(EASTERN_TZ)
        match_date = event_dt_et.tz_localize(None).normalize()
        if match_date < today:
            continue

        competitions = event.get("competitions", [])
        if not competitions:
            continue

        comp0 = competitions[0] or {}

        status_state = (
            ((comp0.get("status") or {}).get("type") or {}).get("state", "")
        ).strip().lower()
        # Keep only not-started/scheduled matches.
        if status_state and status_state not in {"pre"}:
            continue

        competitors = comp0.get("competitors", [])
        home_team = ""
        away_team = ""
        for c in competitors:
            team_name = ((c.get("team") or {}).get("displayName") or "").strip()
            side = str(c.get("homeAway", "")).strip().lower()
            if side == "home":
                home_team = team_name
            elif side == "away":
                away_team = team_name
        if not home_team or not away_team:
            continue

        key = (match_date.strftime("%Y-%m-%d"), home_team, away_team)
        if key in seen:
            continue
        seen.add(key)
        rows.append(
            {
                "match_date": match_date,
                "match_datetime_et": event_dt_et.isoformat(),
                "competition": competition_name, # Use the requested competition name
                "home_team": home_team,
                "away_team": away_team,
            }
        )

    fixtures = pd.DataFrame(rows)
    if fixtures.empty:
        print(f"ESPN Loader: no upcoming fixtures for {competition_name}.", flush=True)
        return fixtures

    fixtures = fixtures.sort_values(["match_date", "home_team", "away_team"]).reset_index(drop=True)
    fixtures = filter_to_next_fixture_window(fixtures, window_days, f"ESPN {competition_name}")
    print(f"ESPN Loader: Successfully filtered down to {len(fixtures)} fixtures.", flush=True)
    return fixtures


"""def load_upcoming_matchweek_fixtures(api_token, window_days):
    all_fixtures = []
    
    # 1. Prioritize Cups by defined order (FA Cup first)
    sorted_cups = sorted(CUP_COMPETITIONS.items(), key=lambda item: item[1]['priority'])
    
    for cup_name, cup_data in sorted_cups:
        print(f"\n==================================================================")
        print(f"--- Checking Source for: {cup_name} ---")
        
        # A. Try ESPN (Highest Priority)
        fixtures = load_upcoming_matchweek_fixtures_from_espn(window_days, cup_data['name'])
        if not fixtures.empty:
            all_fixtures.append(fixtures)
            print(f"SUCCESS: Loaded {len(fixtures)} fixtures for {cup_name} from ESPN.")
            continue # Stop if successful, as ESPN is the best source
        
        # B. Try Paid API (Fallback for MLS/General Leagues)
        if cup_data['api_source'] == 'mls' and api_token:
            fixtures = load_upcoming_matchweek_fixtures_from_api(api_token, window_days)
            if not fixtures.empty:
                all_fixtures.append(fixtures)
                print(f"SUCCESS: Loaded {len(fixtures)} fixtures for {cup_name} from football-data.org API.")
                continue
        
        # C. Try CSV Fallback
        fixtures = load_upcoming_matchweek_fixtures_from_csv_fallback(window_days, cup_data['name'])
        if not fixtures.empty:
            all_fixtures.append(fixtures)
            print(f"SUCCESS: Loaded {len(fixtures)} fixtures for {cup_name} from CSV fallback.")
            continue 

    # Aggregate all fixtures into one DataFrame
    if not all_fixtures:
        print("FAILURE: Could not load any fixtures from any source for any cup.")
        return pd.DataFrame()
    
    final_fixtures = pd.concat(all_fixtures, ignore_index=True)
    print(f"\n==================================================================")
    print(f"AGGREGATION COMPLETE: Total unique fixtures loaded: {len(final_fixtures)}")
    print(f"==================================================================")
    return final_fixtures """

def _fixture_dedupe_key(row):
    """Canonical key for merging cup fixtures across ESPN / TheSportsDB / fallbacks."""
    parsed_date = parse_match_date(row.get("match_date"))
    date_part = parsed_date.strftime("%Y-%m-%d") if parsed_date is not None else str(row.get("match_date", ""))
    home_key = normalize_team_key(row.get("home_team", ""))
    away_key = normalize_team_key(row.get("away_team", ""))
    team_pair = sorted([home_key, away_key])
    competition = str(row.get("competition", "")).strip()
    return f"{date_part}|{competition}|{team_pair[0]}|{team_pair[1]}"


def merge_cup_fixture_frames(frames, label=""):
    """Union fixture frames and drop duplicates (prefer earlier frames = ESPN first)."""
    nonempty = [f for f in frames if isinstance(f, pd.DataFrame) and not f.empty]
    if not nonempty:
        return pd.DataFrame()
    combined = pd.concat(nonempty, ignore_index=True)
    before = len(combined)
    combined = combined.copy()
    combined["_dedupe_key"] = combined.apply(_fixture_dedupe_key, axis=1)
    # keep="first" prefers ESPN when callers pass ESPN before other sources.
    combined = combined.drop_duplicates(subset=["_dedupe_key"], keep="first")
    combined = combined.drop(columns=["_dedupe_key"])
    combined = combined.sort_values(["match_date", "home_team", "away_team"]).reset_index(drop=True)
    dropped = before - len(combined)
    if label:
        print(
            f"{label}: merged {before} rows from {len(nonempty)} source(s) "
            f"-> {len(combined)} unique fixtures ({dropped} duplicates removed)."
        )
    return combined


def load_upcoming_matchweek_fixtures(api_token, window_days):
    """Load cup fixtures, always merging ESPN with other datasets when available.

    Previously the loader stopped at the first non-empty source. Cups that used
    TheSportsDB (or another dataset) often missed games ESPN already had. Now
    every cup always pulls ESPN and also pulls TheSportsDB / fallbacks when
    configured, then dedupes by date + competition + team pair.
    """
    all_fixtures = []
    sorted_cups = sorted(CUP_COMPETITIONS.items(), key=lambda item: item[1]["priority"])

    skip_synthetic = {
        "Spain/Copa del Rey",
        "France/Coupe de France",
        "Italy/Coppa Italia",
        "Germany/DFB-Pokal",
        "Europe/Champions League",
        "Europe/Europa League",
        "Europe/Conference League",
    }

    for cup_name, cup_data in sorted_cups:
        cup_window_days = cup_fixture_window_days(cup_data, window_days)
        comp_name = cup_data["name"]
        espn_id = cup_data.get("espn_id")
        lookahead = max(cup_window_days, season_calendar.DEFAULT_CUP_LOOKAHEAD_DAYS)
        print(
            f"\n[cups] START load fixtures {cup_name} ({cup_window_days}-day window)",
            flush=True,
        )

        source_frames = []

        # Always pull ESPN for every configured cup (dedupe later).
        if espn_id:
            espn_fixtures = load_upcoming_matchweek_fixtures_from_espn(
                cup_window_days,
                comp_name,
                espn_id,
                lookahead_days=lookahead,
            )
            if not espn_fixtures.empty:
                source_frames.append(espn_fixtures)
                print(f"  ESPN: {len(espn_fixtures)} fixtures for {cup_name}.", flush=True)
            else:
                print(f"  ESPN: no fixtures for {cup_name}.", flush=True)
        else:
            print(f"  ESPN: skipped (no espn_id) for {cup_name}.", flush=True)

        # Also pull TheSportsDB when a league id is configured — even if ESPN
        # already returned games — so incomplete ESPN calendars get filled in.
        if comp_name in THESPORTSDB_LEAGUE_IDS:
            tsdb_fixtures = load_upcoming_matchweek_fixtures_from_thesportsdb(
                cup_window_days, comp_name
            )
            if not tsdb_fixtures.empty:
                source_frames.append(tsdb_fixtures)
                print(f"  TheSportsDB: {len(tsdb_fixtures)} fixtures for {cup_name}.", flush=True)
            else:
                print(f"  TheSportsDB: no fixtures for {cup_name}.", flush=True)

        fixtures = merge_cup_fixture_frames(source_frames, label=cup_name)

        if fixtures.empty and comp_name not in skip_synthetic:
            fallback = load_preseason_cup_fixtures(cup_window_days, comp_name)
            if not fallback.empty:
                fixtures = fallback
                print(f"  Preseason fallback: {len(fixtures)} fixtures for {cup_name}.", flush=True)

        if fixtures.empty:
            # Fallback to persistent SQLite upcoming fixtures if ESPN returns 0 during off-weeks
            try:
                from shared import sqlite_store
                sqlite_fixtures = sqlite_store.load_upcoming_fixtures_dataframe(
                    competitions=[comp_name],
                    reference_date=pd.Timestamp(datetime.now(UTC).date()),
                    window_days=cup_window_days,
                )
                if sqlite_fixtures is not None and not sqlite_fixtures.empty:
                    fixtures = sqlite_fixtures
                    print(f"  SQLite fallback: {len(fixtures)} fixtures for {cup_name}.", flush=True)
            except Exception:
                pass

        if fixtures.empty:
            if comp_name in skip_synthetic:
                print(f"[cups] DONE  load fixtures {cup_name} — no real fixtures", flush=True)
            else:
                print(f"[cups] DONE  load fixtures {cup_name} — no fixtures from any source", flush=True)
            continue

        all_fixtures.append(fixtures)
        print(
            f"[cups] DONE  load fixtures {cup_name} — {len(fixtures)} unique after merge/dedupe",
            flush=True,
        )

    if not all_fixtures:
        print("[cups] DONE with processing 0 cup fixture loads", flush=True)
        try:
            import sqlite_store

            cup_comps = [cup_data["name"] for cup_data in CUP_COMPETITIONS.values()]
            sqlite_fixtures = sqlite_store.load_upcoming_fixtures_dataframe(
                competitions=cup_comps,
                reference_date=pd.Timestamp(datetime.now(UTC).date()),
                window_days=window_days,
            )
            if sqlite_fixtures is not None and not sqlite_fixtures.empty:
                print(
                    f"[cups] Loaded {len(sqlite_fixtures)} fixtures from SQLite backup.",
                    flush=True,
                )
                return merge_cup_fixture_frames(
                    [sqlite_fixtures], label="SQLITE_BACKUP"
                )
        except Exception as exc:
            print(f"[cups] SQLite backup load failed: {exc}", flush=True)
        return pd.DataFrame()

    print(f"[cups] DONE with processing {len(all_fixtures)} cup fixture loads", flush=True)
    final_fixtures = merge_cup_fixture_frames(all_fixtures, label="ALL CUPS")
    return final_fixtures

def main():
    _t0 = time.monotonic()
    args = parse_cli_args()
    print("=====================================================================", flush=True)
    print("[cups] START — Predict_Upcoming_Cups", flush=True)
    print("=====================================================================", flush=True)

    if args.refresh_download:
        print("\n[STEP 1/5] Refreshing raw data sources...", flush=True)
        download_latest.main()
    else:
        print("\n[STEP 1/5] Skipping data refresh (using existing raw data).", flush=True)

    # 1. Load Fixtures (This now handles all cups)
    print("\n[STEP 2/5] Loading upcoming fixtures from all sources...", flush=True)
    fixtures = load_upcoming_matchweek_fixtures(args.api_token, args.window_days)
    if fixtures.empty:
        print("FATAL: No upcoming matchweek fixtures found for any cup. Exiting.", flush=True)
        return

    # 2. Build Context (Requires historical data)
    print("\n[STEP 3/5] Building prediction context (Loading models and stats)...", flush=True)
    context = build_prediction_context()
    
    # 3. Map Teams
    print("\n[STEP 4/5] Updating team mappings...", flush=True)
    team_mapping = load_shared_mapping()
    team_mapping, canonical_added = ensure_canonical_self_mappings(team_mapping, context)
    team_mapping, new_map_entries, mapping_drift, blanks_added = update_team_mapping_from_fixtures(fixtures, context, team_mapping)
    save_team_mapping(TEAM_MAPPING_FILE, team_mapping)
    fixtures = apply_team_mapping_to_fixtures(fixtures, team_mapping, context)
    
    # 4. Prediction & Saving
    print("\n[STEP 5/5] Running predictions and saving results...", flush=True)
    existing = load_prediction_store(PREDICTIONS_FILE)
    existing = existing.set_index("prediction_key", drop=False) if not existing.empty else existing

    cup_names = sorted(
        {str(c).strip() for c in fixtures.get("competition", []).tolist() if str(c).strip()}
    )
    total_cups = len(cup_names)
    print(f"[cups] START — predicting {total_cups} cups ({len(fixtures)} fixtures)", flush=True)

    new_records = []
    skipped = 0
    schedule_only_count = 0
    finished_cups = 0
    for cup_name in cup_names:
        finished_cups += 1
        cup_fixtures = fixtures[fixtures["competition"].astype(str).str.strip() == cup_name]
        print(
            f"[cups] START predict {cup_name} "
            f"({finished_cups}/{total_cups}) — {len(cup_fixtures)} fixtures",
            flush=True,
        )
        cup_ok = 0
        for _, fixture in cup_fixtures.iterrows():
            pred = None
            try:
                pred = predict_fixture(fixture, context)
            except Exception as exc:
                home = str(fixture.get("home_team", "")).strip()
                away = str(fixture.get("away_team", "")).strip()
                comp = str(fixture.get("competition", "")).strip()
                print(f"  Prediction failed ({comp}: {home} vs {away}): {exc}", flush=True)
                pred = None
            if pred is None:
                pred = build_schedule_only_row(fixture, context)
                if pred is not None:
                    schedule_only_count += 1
            if pred is None:
                skipped += 1
                continue
            new_records.append(pred)
            cup_ok += 1
        print(
            f"[cups] DONE  predict {cup_name} "
            f"({finished_cups}/{total_cups}) — {cup_ok} predictions",
            flush=True,
        )
    print(f"[cups] DONE with processing {finished_cups}/{total_cups} cups", flush=True)

    new_df = pd.DataFrame(new_records, columns=RESULT_COLUMNS).astype("object")
    if new_df.empty and existing.empty:
        print("No match predictions were generated.", flush=True)
        return

    if existing.empty:
        combined = new_df.copy()
    else:
        combined = existing.copy().astype("object")
        for _, row in new_df.iterrows():
            combined.loc[row["prediction_key"]] = row
        combined = combined.reset_index(drop=True)

    # Settle from raw results first so recently-completed games get archived
    # before they are pruned from the upcoming file.
    results_index = load_results_index(RAW_DATA_DIR, api_token=args.api_token)
    combined, settled_count = settle_predictions(combined, results_index)
    try:
        from Update_Live_Prediction_Results import save_completed_rows_to_past_games
        saved = save_completed_rows_to_past_games(combined)
        print(f"Archived {saved} completed cup games to past_games.json", flush=True)
    except Exception as exc:
        print(f"[past-games] Archive skipped: {exc}", flush=True)

    # Remove stale rows so the website only receives fixtures from the active cup pull.
    combined = keep_only_current_fixtures(combined, fixtures)
    combined, removed_completed = drop_completed_predictions(combined, results_index)
    combined = dedupe_predictions(combined)
    combined = combined[RESULT_COLUMNS].sort_values(["match_date", "competition", "home_team", "away_team"])
    combined = _prob_calibration.calibrate_prediction_frame(combined)

    os.makedirs(PREDICTIONS_DIR, exist_ok=True)
    combined.to_csv(PREDICTIONS_FILE, index=False)

    _elapsed = time.monotonic() - _t0
    print("\n=====================================================================", flush=True)
    print("[cups] DONE — Predict_Upcoming_Cups finished successfully", flush=True)
    print(f"Total unique fixtures processed: {len(fixtures)}", flush=True)
    print(f"Team mappings file updated: {TEAM_MAPPING_FILE}", flush=True)
    print(f"Predictions saved to: {PREDICTIONS_FILE}", flush=True)
    print(f"New predictions written: {len(new_df)}", flush=True)
    print(f"Schedule-only (no odds, still listed): {schedule_only_count}", flush=True)
    print(f"Skipped (unmatched team names): {skipped}", flush=True)
    print(f"Removed completed fixtures from upcoming list: {removed_completed}", flush=True)
    print(f"Newly settled with real results: {settled_count}", flush=True)
    print(f"Elapsed: {_elapsed:.1f}s", flush=True)
    print("=====================================================================", flush=True)


if __name__ == "__main__":
    main()
