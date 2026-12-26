
import os as _os_paths_setup
import sys as _sys_paths_setup
_os_paths_setup.environ.setdefault("OBJC_DISABLE_INITIALIZE_FORK_SAFETY", "YES")
_FILES_DIR = _os_paths_setup.path.dirname(_os_paths_setup.path.abspath(__file__))
_REGION_DIR = _os_paths_setup.path.dirname(_FILES_DIR)  # pipelines/mls
_SP_DIR = _os_paths_setup.path.dirname(_os_paths_setup.path.dirname(_REGION_DIR))
if _SP_DIR not in _sys_paths_setup.path:
    _sys_paths_setup.path.insert(0, _SP_DIR)
from shared import paths as _bts_paths
if str(_bts_paths.SHARED_DIR) not in _sys_paths_setup.path:
    _sys_paths_setup.path.insert(0, str(_bts_paths.SHARED_DIR))
BASE_DIR = str(_bts_paths.MLS_DIR)
PREDICTIONS_DIR = str(_bts_paths.OUTPUT_PRED_MLS)
PROJECT_DIR = str(_bts_paths.SP_DIR)
import os
import json
import re
import random
import urllib.request
from collections import defaultdict
from datetime import datetime
import subprocess
import sys
import time

import joblib
import pandas as pd

import Download_Latest_Data as download_latest
import Predict_Match as pm
from shared import pit_model as _pit_model  # noqa: E402

import team_mapping_groups as tmg  # noqa: E402
import projection_schedule as proj_sched  # noqa: E402
import monte_carlo  # noqa: E402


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


# BASE_DIR set by shared.paths bootstrap above
MLS_FILES_DIR = os.path.dirname(os.path.abspath(__file__))
RAW_DIR = os.path.join(BASE_DIR, "Data", "Raw_Data")
OUT_DIR = PREDICTIONS_DIR
OUT_TABLE = os.path.join(OUT_DIR, "projected_league_tables.csv")
OUT_MATCHES = os.path.join(OUT_DIR, "projected_future_matches.csv")
OUT_BRACKET = os.path.join(OUT_DIR, "projected_mls_playoff_bracket.json")
ESPN_SCOREBOARD_API = "https://site.api.espn.com/apis/site/v2/sports/soccer/{espn_id}/scoreboard"
LIGA_MX_COMPETITION = "Mexico/Liga MX"
MLS_COMPETITION = "United States/MLS"
LIGA_MX_ESPN_ID = "mex.1"
RNG = random.Random()


def _fixture_result_draw(home, away, labels, weights):
    """Representative result for one fixture's scoreline (goal difference).

    Seeded by the fixture and the day: the projection is reproducible and does
    not depend on process / iteration order (the unseeded ``RNG.choices`` moved
    title odds by up to 5 points between identical runs through tiebreaks).
    """
    rng = random.Random(monte_carlo.stable_seed(home, away, datetime.now().date().isoformat()))
    return rng.choices(labels, weights=weights, k=1)[0]
# Regular-season Monte Carlo iterations. Cup win % uses the same run count but
# samples from a precomputed matchup-prob cache (not a fresh model call per
# playoff game), so raising this no longer multiplies sklearn cost by ~30x.
SIMULATION_RUNS = 500  # MLS: regular season + per-run Python playoff bracket
# Single-table leagues (Liga MX) use the vectorized engine.
STANDARD_SIMULATION_RUNS = 20000
MAPPING_FILE = str(_bts_paths.TEAM_NAME_MAPPING_MASTER)


def _sibling_competitions(competition, mapping):
    country = competition.split("/")[0] if "/" in competition else competition
    if country.upper().startswith("UEFA"):
        return [k for k in mapping if isinstance(mapping.get(k), dict)]
    if competition == "North America/Leagues Cup":
        return [k for k in mapping if k in ("United States/MLS", "Mexico/Liga MX") and isinstance(mapping.get(k), dict)]
    return [k for k in mapping if k != competition and isinstance(mapping.get(k), dict) and k.split("/")[0] == country]


def _append_mapping_if_missing(competition, unresolved_names, valid_names, roster_teams=None):
    if not unresolved_names or not os.path.exists(MAPPING_FILE):
        return
    mapping = tmg.load_team_mapping(MAPPING_FILE)
    if not isinstance(mapping, dict):
        return
    comp_section = mapping.setdefault(competition, {})
    siblings = _sibling_competitions(competition, mapping)
    added = 0
    for raw_name in sorted(set(unresolved_names)):
        existing = comp_section.get(raw_name)
        # Blank stubs used to permanently block retries — overwrite them.
        if isinstance(existing, str) and existing.strip():
            continue
        candidate = None
        for sibling_comp in siblings:
            sibling_section = mapping.get(sibling_comp, {})
            if isinstance(sibling_section, dict) and raw_name in sibling_section:
                mapped = sibling_section[raw_name]
                if mapped:
                    candidate = mapped
                    break
        if not candidate:
            stripped = re.sub(
                r"\s+(FC|AFC|United|City|CF|IF|SC|AG|AS|OFK|FK|NK|HNK|UD|CD|RC|CR|Club|Atl[eé]tico)\s*$",
                "", raw_name, flags=re.IGNORECASE
            ).strip()
            candidate = pm.resolve_team_name(stripped, valid_names) or pm.resolve_team_name(raw_name, valid_names)
        target_comp = competition
        if candidate and candidate in valid_names:
            if roster_teams is not None and candidate not in roster_teams:
                # Team is valid but not in current competition roster — add to sibling section instead
                added_to_sibling = False
                for sibling_comp in siblings:
                    sibling_section = mapping.setdefault(sibling_comp, {})
                    if raw_name not in sibling_section or not str(sibling_section.get(raw_name) or "").strip():
                        sibling_section[raw_name] = candidate
                        added_to_sibling = True
                        target_comp = sibling_comp
                        break
                if not added_to_sibling:
                    comp_section[raw_name] = candidate
            else:
                comp_section[raw_name] = candidate
        else:
            # Do not write blank stubs — they block future auto-mapping.
            continue
        added += 1
    if added:
        if hasattr(pm, "clear_name_mapping_cache"):
            pm.clear_name_mapping_cache()
        written = tmg.save_team_mapping(MAPPING_FILE, mapping)
        print(f"  Mapping: {written} new entry/ies logged to {tmg.NEW_MAPPING_FILENAME}")


EASTERN_CONFERENCE_TEAMS = {
    "Atlanta Utd",
    "CF Montreal",
    "Charlotte",
    "Chicago Fire",
    "Columbus Crew",
    "DC United",
    "FC Cincinnati",
    "Inter Miami",
    "Nashville SC",
    "New England Revolution",
    "New York City",
    "New York Red Bulls",
    "Orlando City",
    "Philadelphia Union",
    "Toronto FC",
}

WESTERN_CONFERENCE_TEAMS = {
    "Austin FC",
    "Colorado Rapids",
    "FC Dallas",
    "Houston Dynamo",
    "Los Angeles Galaxy",
    "Los Angeles FC",
    "Minnesota United",
    "Portland Timbers",
    "Real Salt Lake",
    "San Diego FC",
    "San Jose Earthquakes",
    "Seattle Sounders",
    "Sporting Kansas City",
    "St. Louis City",
    "Vancouver Whitecaps",
}
_name_mapping_flat = None


def _load_name_mapping_flat():
    global _name_mapping_flat
    if _name_mapping_flat is not None:
        return _name_mapping_flat
    try:
        data = tmg.load_team_mapping(MAPPING_FILE)
        # Men's competitions only: the WSL table ("Arsenal" -> "Arsenal Women")
        # must never rename men's clubs.
        flat = {}
        for comp, entries in tmg.mapping_for_side(data, womens=False).items():
            for k, v in entries.items():
                flat[k.strip().lower()] = v
        _name_mapping_flat = flat
    except Exception:
        _name_mapping_flat = {}
    return _name_mapping_flat


def normalize_team_key(name):
    text = str(name or "").strip().lower()
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return "".join(text.split())


def rebuild_model_cache_once():
    """Rebuild the MLS model cache in non-interactive mode for dtype/pickle compatibility."""
    predict_script = os.path.join(MLS_FILES_DIR, "Predict_Match.py")
    if not os.path.exists(predict_script):
        raise FileNotFoundError(f"Missing predictor script: {predict_script}")
    proc = subprocess.run(
        [sys.executable, predict_script],
        cwd=BASE_DIR,
        text=True,
        input="n\nq\n",
        capture_output=True,
        check=False,
        timeout=3600,
    )
    if proc.returncode != 0:
        stderr = (proc.stderr or "").strip()
        stdout = (proc.stdout or "").strip()
        message = stderr or stdout or f"exit code {proc.returncode}"
        raise RuntimeError(f"Auto-rebuild of MLS model cache failed: {message}")


def build_conference_lookup():
    lookup = {}
    for team in EASTERN_CONFERENCE_TEAMS:
        lookup[normalize_team_key(team)] = "east"
    for team in WESTERN_CONFERENCE_TEAMS:
        lookup[normalize_team_key(team)] = "west"
    return lookup


def resolve_conference_teams(ctx):
    east = []
    west = []
    for team in sorted(EASTERN_CONFERENCE_TEAMS):
        resolved = pm.resolve_team_name(team, ctx["available_teams"]) or team
        east.append(resolved)
    for team in sorted(WESTERN_CONFERENCE_TEAMS):
        resolved = pm.resolve_team_name(team, ctx["available_teams"]) or team
        west.append(resolved)
    return east, west


def resolve_fixture_team(raw_name, ctx, by_key):
    raw = str(raw_name or "").strip()
    if not raw:
        return ""

    direct = pm.resolve_team_name(raw, ctx["available_teams"])
    if direct:
        return direct

    key = normalize_team_key(raw)
    alias_target = _load_name_mapping_flat().get(key)
    if alias_target:
        mapped = pm.resolve_team_name(alias_target, ctx["available_teams"])
        if mapped:
            return mapped
        return alias_target

    mapped = by_key.get(key)
    if mapped:
        return mapped

    return raw


def build_synthetic_mls_schedule(ctx, target_year):
    east, west = resolve_conference_teams(ctx)
    rows = []

    # In-conference: home and away versus every other team in conference.
    for conference in (east, west):
        for i, home in enumerate(conference):
            for j, away in enumerate(conference):
                if i == j:
                    continue
                rows.append(
                    {
                        "Season": target_year,
                        "Date": "",
                        "Home": home,
                        "Away": away,
                        "HG": None,
                        "AG": None,
                        "Res": "",
                    }
                )

    # Inter-conference: 6 opponents per team (90 total fixtures across 30 teams).
    # Circular block mapping gives each team exactly 6 inter-conference matches.
    n = min(len(east), len(west))
    for i in range(n):
        for offset in range(6):
            j = (i + offset) % n
            e_team = east[i]
            w_team = west[j]
            # Deterministic home assignment for reproducible projections.
            if ((i + offset + target_year) % 2) == 0:
                home, away = e_team, w_team
            else:
                home, away = w_team, e_team
            rows.append(
                {
                    "Season": target_year,
                    "Date": "",
                    "Home": home,
                    "Away": away,
                    "HG": None,
                    "AG": None,
                    "Res": "",
                }
            )

    return pd.DataFrame(rows, columns=["Season", "Date", "Home", "Away", "HG", "AG", "Res"])


def fetch_json(url, timeout=30):
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = response.read().decode("utf-8")
    return json.loads(payload)


def load_full_schedule_from_espn_season(target_year):
    start = pd.Timestamp(f"{target_year}-01-01")
    end = pd.Timestamp(f"{target_year}-12-31")
    rows = []
    seen = set()
    empty_streak = 0

    day = start
    while day <= end:
        url = ESPN_SCOREBOARD_API.format(espn_id="usa.1") + f"?dates={day.strftime('%Y%m%d')}"
        try:
            data = fetch_json(url, timeout=20)
        except Exception:
            empty_streak += 1
            # MLS has long offseason gaps; skip ahead instead of waiting on
            # hundreds of empty daily scoreboard calls.
            day += pd.Timedelta(days=7 if empty_streak >= 5 else 1)
            continue

        events = data.get("events", [])
        if not isinstance(events, list) or not events:
            empty_streak += 1
            day += pd.Timedelta(days=7 if empty_streak >= 5 else 1)
            continue
        empty_streak = 0

        for event in events:
            dt = pd.to_datetime(event.get("date"), utc=True, errors="coerce")
            if pd.isna(dt):
                continue
            dt = dt.tz_convert("UTC").tz_localize(None)
            if dt.year != target_year:
                continue

            competitions = event.get("competitions", [])
            if not competitions:
                continue
            comp0 = competitions[0] or {}
            competitors = comp0.get("competitors", [])

            home_team = ""
            away_team = ""
            home_score = None
            away_score = None
            for competitor in competitors:
                side = str(competitor.get("homeAway", "")).strip().lower()
                team_name = ((competitor.get("team") or {}).get("displayName") or "").strip()
                score_val = pd.to_numeric(competitor.get("score"), errors="coerce")
                if side == "home":
                    home_team = team_name
                    home_score = int(score_val) if pd.notna(score_val) else None
                elif side == "away":
                    away_team = team_name
                    away_score = int(score_val) if pd.notna(score_val) else None

            if not home_team or not away_team:
                continue

            key = (dt.date().isoformat(), home_team, away_team)
            if key in seen:
                continue
            seen.add(key)

            status_type = ((comp0.get("status") or {}).get("type") or {})
            completed = bool(status_type.get("completed"))
            if completed and home_score is not None and away_score is not None:
                if home_score > away_score:
                    result = "H"
                elif away_score > home_score:
                    result = "A"
                else:
                    result = "D"
                hg = home_score
                ag = away_score
            else:
                result = ""
                hg = None
                ag = None

            rows.append(
                {
                    "Season": target_year,
                    "Date": dt.date().isoformat(),
                    "Home": home_team,
                    "Away": away_team,
                    "HG": hg,
                    "AG": ag,
                    "Res": result,
                }
            )

        day += pd.Timedelta(days=1)

    if not rows:
        return None
    return pd.DataFrame(rows, columns=["Season", "Date", "Home", "Away", "HG", "AG", "Res"])


def latest_raw_file_per_competition(raw_root):
    latest = {}
    for root, _, files in os.walk(raw_root):
        for name in files:
            if not name.endswith(".csv"):
                continue
            start_year = pm.parse_season_start_year(name)
            if start_year is None:
                continue
            full_path = os.path.join(root, name)
            rel_path = os.path.relpath(full_path, raw_root)
            competition = os.path.dirname(rel_path).replace("\\", "/") or "Unknown"
            current = latest.get(competition)
            if current is None or start_year > current[0]:
                latest[competition] = (start_year, full_path)
    return {comp: path for comp, (_, path) in latest.items()}


def load_context():
    matches, season_files = pm.load_training_matches(pm.PROCESSED_DIR)
    team_data_dir = pm.resolve_team_data_dir()
    model_cache_path = pm.resolve_model_cache_path()
    if not os.path.exists(model_cache_path):
        print("[model-cache] cache missing; rebuilding model cache...")
        rebuild_model_cache_once()
        model_cache_path = pm.resolve_model_cache_path()

    try:
        bundle = joblib.load(model_cache_path)
    except Exception as exc:
        print(f"[model-cache] failed to load MLS cache ({exc.__class__.__name__}); rebuilding...")
        rebuild_model_cache_once()
        model_cache_path = pm.resolve_model_cache_path()
        bundle = joblib.load(model_cache_path)
    if bundle.get("fingerprint") != pm.data_fingerprint(season_files):
        print("[model-cache] using cached models (data newer than cache; full retrain runs Tue/Fri)")

    overall_teams = pm.load_json_if_exists(os.path.join(team_data_dir, "overall_teams.json"))
    season_teams = pm.load_json_if_exists(os.path.join(team_data_dir, "season_teams.json"))
    head_to_head = pm.load_json_if_exists(os.path.join(team_data_dir, "head_to_head.json"))
    current_form = pm.load_json_if_exists(os.path.join(team_data_dir, "current_form.json"))
    league_strength = pm.load_json_if_exists(os.path.join(team_data_dir, "league_strength.json")) or {}
    market_value_data = pm.load_json_if_exists(os.path.join(team_data_dir, "mls_squad_values.json")) or {}
    if not market_value_data or not market_value_data.get("teams"):
        try:
            import sqlite_store
            db_squad = sqlite_store.load_squad_values(competition="United States/MLS")
            if db_squad and db_squad.get("teams"):
                market_value_data = db_squad
        except Exception:
            pass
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
    current_form.setdefault("teams", {})
    for team, stats in dynamic_form.items():
        if team not in current_form["teams"] or not isinstance(current_form["teams"].get(team), dict):
            current_form["teams"][team] = stats
            continue
        existing = current_form["teams"][team]
        for key, value in stats.items():
            if key not in existing or existing.get(key) in (None, "", 0, 0.0):
                existing[key] = value

    team_comp_map = {}
    for _, row in matches.iterrows():
        team_comp_map[row["HomeTeam"]] = row["competition"]
        team_comp_map[row["AwayTeam"]] = row["competition"]

    latest_start = max(pm.parse_start_year_from_key(k) for k in season_teams.keys())
    latest_season = season_files[-1].replace(".csv", "")
    available = sorted(set(matches["HomeTeam"].dropna()) | set(matches["AwayTeam"].dropna()))

    return {
        "clf": bundle["clf"],
        "result_le": bundle["result_label_encoder"],
        "home_goal_reg": bundle["home_goal_reg"],
        "away_goal_reg": bundle["away_goal_reg"],
        "train_columns": bundle["train_columns"],
        "overall_teams": overall_teams,
        "season_teams": season_teams,
        "head_to_head": head_to_head,
        "current_form": current_form,
        "league_strength": league_strength,
        "market_value_data": market_value_data,
        "team_comp_map": team_comp_map,
        "latest_start": latest_start,
        "latest_season": latest_season,
        "available_teams": available,
    }


def init_table(teams):
    table = {}
    for team in sorted(teams):
        table[team] = {
            "P": 0,
            "W": 0,
            "D": 0,
            "L": 0,
            "GF": 0,
            "GA": 0,
            "GD": 0,
            "Pts": 0,
            "PlayedReal": 0,
            "PlayedPred": 0,
        }
    return table


def apply_result(table, home, away, hg, ag, is_real):
    hs = table.setdefault(home, {"P": 0, "W": 0, "D": 0, "L": 0, "GF": 0, "GA": 0, "GD": 0, "Pts": 0, "PlayedReal": 0, "PlayedPred": 0})
    as_ = table.setdefault(away, {"P": 0, "W": 0, "D": 0, "L": 0, "GF": 0, "GA": 0, "GD": 0, "Pts": 0, "PlayedReal": 0, "PlayedPred": 0})

    hs["P"] += 1
    as_["P"] += 1
    hs["GF"] += int(hg)
    hs["GA"] += int(ag)
    as_["GF"] += int(ag)
    as_["GA"] += int(hg)
    hs["GD"] = hs["GF"] - hs["GA"]
    as_["GD"] = as_["GF"] - as_["GA"]
    if is_real:
        hs["PlayedReal"] += 1
        as_["PlayedReal"] += 1
    else:
        hs["PlayedPred"] += 1
        as_["PlayedPred"] += 1

    if hg > ag:
        hs["W"] += 1
        as_["L"] += 1
        hs["Pts"] += 3
    elif ag > hg:
        as_["W"] += 1
        hs["L"] += 1
        as_["Pts"] += 3
    else:
        hs["D"] += 1
        as_["D"] += 1
        hs["Pts"] += 1
        as_["Pts"] += 1


def clone_table(table):
    return {
        team: {
            "P": int(stats.get("P", 0)),
            "W": int(stats.get("W", 0)),
            "D": int(stats.get("D", 0)),
            "L": int(stats.get("L", 0)),
            "GF": int(stats.get("GF", 0)),
            "GA": int(stats.get("GA", 0)),
            "GD": int(stats.get("GD", 0)),
            "Pts": int(stats.get("Pts", 0)),
            "PlayedReal": int(stats.get("PlayedReal", 0)),
            "PlayedPred": int(stats.get("PlayedPred", 0)),
        }
        for team, stats in table.items()
    }


def rank_table(table):
    return sorted(table.items(), key=lambda kv: (-kv[1]["Pts"], -kv[1]["GD"], -kv[1]["GF"], kv[0]))


def sample_outcome(probs):
    labels = ["H", "D", "A"]
    weights = [max(0.0, float(probs.get(label, 0.0))) for label in labels]
    total = sum(weights)
    if total <= 0:
        return max(probs, key=probs.get)
    return RNG.choices(labels, weights=weights, k=1)[0]


def _jitter_probs(probs, scale):
    """Add a small random perturbation to outcome probabilities (kept normalized)."""
    h = max(0.01, float(probs.get("H", 0.0)) + RNG.uniform(-scale, scale))
    d = max(0.01, float(probs.get("D", 0.0)) + RNG.uniform(-scale * 0.6, scale * 0.6))
    a = max(0.01, float(probs.get("A", 0.0)) + RNG.uniform(-scale, scale))
    total = h + d + a
    return {"H": h / total, "D": d / total, "A": a / total}


def coerce_scoreline(pred_result, base_hg, base_ag):
    hg = int(round(float(base_hg)))
    ag = int(round(float(base_ag)))
    hg = max(0, hg)
    ag = max(0, ag)
    if pred_result == "H" and hg <= ag:
        hg = ag + 1
    elif pred_result == "A" and ag <= hg:
        ag = hg + 1
    elif pred_result == "D":
        ag = hg
    return hg, ag


def run_monte_carlo_mls(canonical_teams, base_table, future_predictions, conference_lookup, runs, ctx=None):
    stat_sums = defaultdict(lambda: defaultdict(float))
    league_pos_counts = defaultdict(lambda: defaultdict(int))
    east_pos_counts = defaultdict(lambda: defaultdict(int))
    west_pos_counts = defaultdict(lambda: defaultdict(int))
    cup_win_counts = defaultdict(int)
    make_playoffs_counts = defaultdict(int)
    round_reach_counts = defaultdict(lambda: defaultdict(int))
    elimination_counts = defaultdict(lambda: defaultdict(int))

    # Precompute home-win probs for every MLS matchup once. Without this cache,
    # each Monte Carlo season re-ran full sklearn predict_match calls for every
    # playoff game (~25-30 model calls × runs ≈ tens of thousands), which could
    # pin the MLS projection step for hours.
    matchup_cache = None
    if ctx is not None and canonical_teams:
        matchup_cache = precompute_mls_matchup_probs(ctx, canonical_teams, "United States/MLS")

    played_values = [float(base_table.get(team, {}).get("P", 0.0) or 0.0) for team in canonical_teams]
    least_played = min(played_values) if played_values else 0.0
    progress = min(1.0, least_played / float(pm.EARLY_SEASON_GAMES_THRESHOLD))
    jitter_scale = 0.05 * (1.0 - progress)

    for _ in range(max(1, int(runs))):
        sim_table = clone_table(base_table)
        for fixture in future_predictions:
            probs = fixture["probs"]
            if jitter_scale > 0.0:
                probs = _jitter_probs(probs, jitter_scale)
            result = sample_outcome(probs)
            hg, ag = coerce_scoreline(result, fixture["pred_home_goals"], fixture["pred_away_goals"])
            apply_result(sim_table, fixture["home_team"], fixture["away_team"], hg, ag, is_real=False)

        ranked = rank_table(sim_table)
        for pos, (team, stats) in enumerate(ranked, start=1):
            league_pos_counts[team][pos] += 1
            for key, value in stats.items():
                stat_sums[team][key] += float(value)

        east_ranked = [item for item in ranked if conference_lookup.get(normalize_team_key(item[0])) == "east"]
        west_ranked = [item for item in ranked if conference_lookup.get(normalize_team_key(item[0])) == "west"]
        for pos, (team, _) in enumerate(east_ranked, start=1):
            east_pos_counts[team][pos] += 1
        for pos, (team, _) in enumerate(west_ranked, start=1):
            west_pos_counts[team][pos] += 1

        if matchup_cache is not None and len(east_ranked) >= 9 and len(west_ranked) >= 9:
            bracket = simulate_mls_playoff_bracket(
                ctx, east_ranked, west_ranked, matchup_cache=matchup_cache
            )
            cup_winner = (bracket.get("mls_cup") or {}).get("winner")
            # defaultdict membership is always True for existing keys only after
            # insert; ``in`` on a missing key previously skipped every winner.
            if cup_winner and str(cup_winner).strip().upper() not in {"NONE", "TBD", "DRAW", "TIE"}:
                if not str(cup_winner).strip().lower().startswith("seed "):
                    cup_win_counts[cup_winner] += 1
            accumulate_mls_playoff_outcome_counts(
                bracket,
                make_playoffs_counts,
                round_reach_counts,
                elimination_counts,
                set(canonical_teams),
            )
        else:
            # No playoff simulation — still mark non-qualifiers when possible.
            for team in canonical_teams:
                elimination_counts[team]["missed_playoffs"] += 1

    return (
        stat_sums,
        league_pos_counts,
        east_pos_counts,
        west_pos_counts,
        cup_win_counts,
        make_playoffs_counts,
        round_reach_counts,
        elimination_counts,
    )


def _series_participants(series) -> tuple[str | None, str | None, str | None]:
    """Return (home/high, away/low, winner) for a single-match or Bo3 payload."""
    if not isinstance(series, dict):
        return None, None, None
    home = (
        series.get("home_team")
        or series.get("high_seed_team")
        or series.get("home")
    )
    away = (
        series.get("away_team")
        or series.get("low_seed_team")
        or series.get("away")
    )
    winner = series.get("winner")
    return (
        str(home).strip() if home else None,
        str(away).strip() if away else None,
        str(winner).strip() if winner else None,
    )


def accumulate_mls_playoff_outcome_counts(
    bracket,
    make_playoffs_counts,
    round_reach_counts,
    elimination_counts,
    canonical_teams,
):
    """Tally make-playoffs / round-reach / elimination outcomes for one sim."""
    playoff_teams = set()
    for conf_key in ("eastern_seeds", "western_seeds"):
        for entry in bracket.get(conf_key) or []:
            if not isinstance(entry, dict):
                continue
            team = str(entry.get("team") or "").strip()
            if not team or team.startswith("Seed"):
                continue
            playoff_teams.add(team)
            make_playoffs_counts[team] += 1
            round_reach_counts["made_playoffs"][team] += 1

    for team in canonical_teams:
        if team not in playoff_teams:
            elimination_counts[team]["missed_playoffs"] += 1

    def _apply_round(round_key, series_list):
        for series in series_list:
            home, away, winner = _series_participants(series)
            participants = []
            for team in (home, away):
                if team and not team.startswith("Seed"):
                    participants.append(team)
                    round_reach_counts[round_key][team] += 1
            if not participants:
                continue
            if winner and not winner.startswith("Seed"):
                for team in participants:
                    if team != winner:
                        elimination_counts[team][round_key] += 1
            else:
                # No resolved winner — do not invent elimination credits.
                pass

    wc = bracket.get("wildcard") or {}
    _apply_round("wildcard", [wc.get("east") or {}, wc.get("west") or {}])

    r1 = bracket.get("round_one") or {}
    r1_series = []
    for conf in ("east", "west"):
        conf_map = r1.get(conf) or {}
        if isinstance(conf_map, dict):
            r1_series.extend(conf_map.values())
    _apply_round("round_one", r1_series)

    sf = bracket.get("conference_semifinals") or {}
    sf_series = []
    for conf in ("east", "west"):
        conf_list = sf.get(conf) or []
        if isinstance(conf_list, list):
            sf_series.extend(conf_list)
    _apply_round("conference_semifinals", sf_series)

    cf = bracket.get("conference_finals") or {}
    _apply_round("conference_finals", [cf.get("east") or {}, cf.get("west") or {}])

    cup = bracket.get("mls_cup") or {}
    home, away, winner = _series_participants(cup)
    for team in (home, away):
        if team and not team.startswith("Seed"):
            round_reach_counts["mls_cup"][team] += 1
    if winner and not winner.startswith("Seed"):
        for team in (home, away):
            if team and team != winner and not team.startswith("Seed"):
                elimination_counts[team]["mls_cup"] += 1
        elimination_counts[winner]["champion"] += 1
    elif home and away:
        # Unresolved final — no champion credit.
        pass


def counts_to_probability_map(counts, total_runs):
    runs = max(1, int(total_runs))
    return {
        team: round((int(count) / runs) * 100.0, 2)
        for team, count in counts.items()
        if int(count) > 0
    }


def nested_counts_to_probability_maps(nested_counts, total_runs):
    return {
        round_key: counts_to_probability_map(team_counts, total_runs)
        for round_key, team_counts in nested_counts.items()
        if team_counts
    }


def build_cup_probability_columns(cup_win_counts, team, total_runs):
    runs = max(1, int(total_runs))
    wins = int(cup_win_counts.get(team, 0))
    pct = round((wins / runs) * 100.0, 2)
    # A knockout cup has no league position, so only the projected champion
    # (the team that wins the cup most often) reports position 1. Previously
    # every team with a single simulated win was labelled position 1, which made
    # the positioning columns look broken.
    projected_champion = max(cup_win_counts.items(), key=lambda kv: kv[1], default=(None, 0))[0]
    is_champion = team == projected_champion and wins > 0
    return {
        "win_league_pct": pct,
        "top4_pct": 0.0,
        "bottom3_pct": 0.0,
        "most_likely_position": 1 if is_champion else 0,
        "most_likely_position_pct": pct if is_champion else 0.0,
        "position_odds_json": json.dumps({"1": pct}, separators=(",", ":"), sort_keys=True),
        "sim_runs": runs,
    }


def build_probability_columns(position_counts, team, total_teams, total_runs=None):
    counts = position_counts.get(team, {})
    runs = max(1, int(total_runs if total_runs is not None else SIMULATION_RUNS))
    most_likely_pos, most_likely_count = max(counts.items(), key=lambda kv: kv[1], default=(1, 0))
    top_n = min(4, total_teams)
    bottom_cutoff = max(1, total_teams - 2)
    position_odds = {
        str(rank): round((counts.get(rank, 0) / runs) * 100.0, 2)
        for rank in range(1, total_teams + 1)
    }
    return {
        "win_league_pct": round((counts.get(1, 0) / runs) * 100.0, 2),
        "top4_pct": round((sum(v for k, v in counts.items() if k <= top_n) / runs) * 100.0, 2),
        "bottom3_pct": round((sum(v for k, v in counts.items() if k >= bottom_cutoff) / runs) * 100.0, 2),
        "most_likely_position": int(most_likely_pos),
        "most_likely_position_pct": round((most_likely_count / runs) * 100.0, 2),
        "position_odds_json": json.dumps(position_odds, separators=(",", ":"), sort_keys=True),
        "sim_runs": int(runs),
    }


def predict_match(ctx, home_team, away_team, competition_hint):
    prediction_season = pm.choose_season_for_teams(home_team, away_team, ctx["season_teams"], ctx["latest_season"])
    competition_key = os.path.dirname(prediction_season).replace("\\", "/") or competition_hint
    start_year = pm.parse_start_year_from_key(prediction_season)
    season_coeff = pm.season_recency_coefficient(ctx["latest_start"], start_year)
    home_comp = ctx["team_comp_map"].get(home_team, competition_key)
    away_comp = ctx["team_comp_map"].get(away_team, competition_key)

    X = pm.build_features(
        pm.build_match_input(home_team, away_team),
        prediction_season,
        competition_key,
        season_coeff,
        ctx["overall_teams"],
        ctx["season_teams"],
        ctx["head_to_head"],
        ctx["current_form"],
        ctx["league_strength"],
        home_competition_override=home_comp,
        away_competition_override=away_comp,
    )
    X = pd.get_dummies(X, columns=["competition"], dtype=float)
    X = X.reindex(columns=ctx["train_columns"], fill_value=0.0)

    probs = {"H": 0.0, "D": 0.0, "A": 0.0}
    pvals = ctx["clf"].predict_proba(X)[0]
    for idx, enc in enumerate(ctx["clf"].classes_):
        lbl = ctx["result_le"].inverse_transform([enc])[0]
        probs[lbl] = float(pvals[idx])

    market_shift, _, _ = pm.market_value_probability_shift(home_team, away_team, ctx["market_value_data"])
    if market_shift != 0.0:
        if market_shift > 0:
            transfer = min(market_shift, probs.get("A", 0.0))
            probs["H"] += transfer
            probs["A"] -= transfer
        else:
            transfer = min(abs(market_shift), probs.get("H", 0.0))
            probs["A"] += transfer
            probs["H"] -= transfer
        total = probs["H"] + probs["D"] + probs["A"]
        if total > 0:
            probs["H"] /= total
            probs["D"] /= total
            probs["A"] /= total

    home_adv_shift = pm.mls_home_advantage_shift(home_team, prediction_season, ctx["season_teams"])
    transfer = min(home_adv_shift, probs.get("A", 0.0))
    probs["H"] = max(0.0, probs.get("H", 0.0) + transfer)
    probs["A"] = max(0.0, probs.get("A", 0.0) - transfer)
    probs = pm.apply_home_advantage_boost(probs)
    probs = pm.reduce_draw_probability(probs)
    probs = pm.blend_historical_prior(
        probs,
        home_team,
        away_team,
        ctx["season_teams"].get(prediction_season, {}),
        competition=competition_key,
        league_strength=ctx.get("league_strength", {}),
    )
    # Point-in-time 1X2 model (shared/pit_model.py) for league fixtures.
    _pit_probs = _pit_model.pair_probs('mls', pm.PROCESSED_DIR, home_team, away_team, competition_hint)
    if _pit_probs:
        probs = _pit_probs

    labels = ["H", "D", "A"]
    weights = [max(0.0, float(probs.get(label, 0.0))) for label in labels]
    total = sum(weights)
    if total <= 0:
        pred_res = max(probs, key=probs.get)
    else:
        pred_res = _fixture_result_draw(home_team, away_team, labels, weights)
    phg = max(0.0, float(ctx["home_goal_reg"].predict(X)[0]))
    pag = max(0.0, float(ctx["away_goal_reg"].predict(X)[0]))
    hg = int(round(phg))
    ag = int(round(pag))

    if pred_res == "H" and hg <= ag:
        hg = ag + 1
    elif pred_res == "A" and ag <= hg:
        ag = hg + 1
    elif pred_res == "D":
        ag = hg

    return pred_res, hg, ag, probs


def predict_single_winner_no_draw(ctx, home_team, away_team, competition_hint, fallback_winner, matchup_cache=None):
    """Resolve a no-draw knockout winner from odds.

    Returns ``NONE`` when either side is a placeholder / seed TBD and no real
    clubs are available to simulate.
    """
    home = str(home_team or "").strip()
    away = str(away_team or "").strip()
    def _placeholder(name: str) -> bool:
        lower = name.lower()
        return (not name) or lower.startswith("seed ") or lower in {"tbd", "none", "draw", "tie"}

    if _placeholder(home) or _placeholder(away):
        return "NONE"
    if matchup_cache is not None:
        p_home = matchup_home_win_prob(ctx, home, away, competition_hint, matchup_cache)
        if p_home is None:
            fb = str(fallback_winner or "").strip()
            return fb if fb and not _placeholder(fb) else "NONE"
        return home if RNG.random() < p_home else away
    _, _, _, probs = predict_match(ctx, home, away, competition_hint)
    p_home = max(0.0, float(probs.get("H", 0.0)))
    p_away = max(0.0, float(probs.get("A", 0.0)))
    total = p_home + p_away
    if total <= 0:
        fb = str(fallback_winner or "").strip()
        return fb if fb and not _placeholder(fb) else "NONE"
    return home if RNG.random() < (p_home / total) else away


def matchup_home_win_prob(ctx, home_team, away_team, competition_hint, matchup_cache):
    """Return P(home beats away | no draw), using ``matchup_cache`` when provided."""
    key = (home_team, away_team)
    if key in matchup_cache:
        return matchup_cache[key]
    _, _, _, probs = predict_match(ctx, home_team, away_team, competition_hint)
    p_home = max(0.0, float(probs.get("H", 0.0)))
    p_away = max(0.0, float(probs.get("A", 0.0)))
    total = p_home + p_away
    value = (p_home / total) if total > 0 else None
    matchup_cache[key] = value
    return value


def precompute_mls_matchup_probs(ctx, teams, competition_hint):
    """Build a cache of no-draw home-win probs for every ordered pair of teams."""
    cache = {}
    unique = sorted({t for t in teams if t})
    print(f"  Precomputing MLS playoff matchup probs ({len(unique)} teams)...")
    started = time.monotonic()
    for home in unique:
        for away in unique:
            if home == away:
                continue
            matchup_home_win_prob(ctx, home, away, competition_hint, cache)
    print(f"  Matchup cache ready: {len(cache)} pairs in {time.monotonic() - started:.1f}s")
    return cache


def predict_best_of_three(ctx, high_seed_team, low_seed_team, competition_hint, matchup_cache=None):
    high_wins = 0
    low_wins = 0
    games = []

    winner = predict_single_winner_no_draw(
        ctx, high_seed_team, low_seed_team, competition_hint, high_seed_team, matchup_cache=matchup_cache
    )
    games.append({"home": high_seed_team, "away": low_seed_team, "winner": winner})
    if winner == high_seed_team:
        high_wins += 1
    else:
        low_wins += 1

    if high_wins < 2 and low_wins < 2:
        winner = predict_single_winner_no_draw(
            ctx, low_seed_team, high_seed_team, competition_hint, high_seed_team, matchup_cache=matchup_cache
        )
        games.append({"home": low_seed_team, "away": high_seed_team, "winner": winner})
        if winner == high_seed_team:
            high_wins += 1
        else:
            low_wins += 1

    if high_wins < 2 and low_wins < 2:
        winner = predict_single_winner_no_draw(
            ctx, high_seed_team, low_seed_team, competition_hint, high_seed_team, matchup_cache=matchup_cache
        )
        games.append({"home": high_seed_team, "away": low_seed_team, "winner": winner})
        if winner == high_seed_team:
            high_wins += 1
        else:
            low_wins += 1

    return {
        "high_seed_team": high_seed_team,
        "low_seed_team": low_seed_team,
        "winner": high_seed_team if high_wins >= low_wins else low_seed_team,
        "games": games,
    }


def build_mls_playoff_bracket_prediction(ctx, east_ranked, west_ranked):
    bracket = simulate_mls_playoff_bracket(ctx, east_ranked, west_ranked)
    bracket["generated_at_utc"] = datetime.utcnow().isoformat() + "Z"
    return bracket


def simulate_mls_playoff_bracket(ctx, east_ranked, west_ranked, matchup_cache=None):
    def seed_at(items, seed_num):
        for pos, (team, _) in enumerate(items, start=1):
            if pos == seed_num:
                return team
        return f"Seed {seed_num}"

    e1, e2, e3, e4, e5, e6, e7, e8, e9 = [seed_at(east_ranked, s) for s in range(1, 10)]
    w1, w2, w3, w4, w5, w6, w7, w8, w9 = [seed_at(west_ranked, s) for s in range(1, 10)]

    e_wc_winner = predict_single_winner_no_draw(ctx, e8, e9, "United States/MLS", e8, matchup_cache=matchup_cache)
    w_wc_winner = predict_single_winner_no_draw(ctx, w8, w9, "United States/MLS", w8, matchup_cache=matchup_cache)

    e_r1a = predict_best_of_three(ctx, e1, e_wc_winner, "United States/MLS", matchup_cache=matchup_cache)
    e_r1b = predict_best_of_three(ctx, e2, e7, "United States/MLS", matchup_cache=matchup_cache)
    e_r1c = predict_best_of_three(ctx, e3, e6, "United States/MLS", matchup_cache=matchup_cache)
    e_r1d = predict_best_of_three(ctx, e4, e5, "United States/MLS", matchup_cache=matchup_cache)

    w_r1a = predict_best_of_three(ctx, w1, w_wc_winner, "United States/MLS", matchup_cache=matchup_cache)
    w_r1b = predict_best_of_three(ctx, w2, w7, "United States/MLS", matchup_cache=matchup_cache)
    w_r1c = predict_best_of_three(ctx, w3, w6, "United States/MLS", matchup_cache=matchup_cache)
    w_r1d = predict_best_of_three(ctx, w4, w5, "United States/MLS", matchup_cache=matchup_cache)

    e_sf1_home = e_r1a["winner"]
    e_sf1_away = e_r1d["winner"]
    e_sf1_winner = predict_single_winner_no_draw(ctx, e_sf1_home, e_sf1_away, "United States/MLS", e_sf1_home, matchup_cache=matchup_cache)
    e_sf2_home = e_r1b["winner"]
    e_sf2_away = e_r1c["winner"]
    e_sf2_winner = predict_single_winner_no_draw(ctx, e_sf2_home, e_sf2_away, "United States/MLS", e_sf2_home, matchup_cache=matchup_cache)
    e_cf_home = e_sf1_winner
    e_cf_away = e_sf2_winner
    e_champ = predict_single_winner_no_draw(ctx, e_cf_home, e_cf_away, "United States/MLS", e_cf_home, matchup_cache=matchup_cache)

    w_sf1_home = w_r1a["winner"]
    w_sf1_away = w_r1d["winner"]
    w_sf1_winner = predict_single_winner_no_draw(ctx, w_sf1_home, w_sf1_away, "United States/MLS", w_sf1_home, matchup_cache=matchup_cache)
    w_sf2_home = w_r1b["winner"]
    w_sf2_away = w_r1c["winner"]
    w_sf2_winner = predict_single_winner_no_draw(ctx, w_sf2_home, w_sf2_away, "United States/MLS", w_sf2_home, matchup_cache=matchup_cache)
    w_cf_home = w_sf1_winner
    w_cf_away = w_sf2_winner
    w_champ = predict_single_winner_no_draw(ctx, w_cf_home, w_cf_away, "United States/MLS", w_cf_home, matchup_cache=matchup_cache)

    cup_home = e_champ
    cup_away = w_champ
    cup_winner = predict_single_winner_no_draw(ctx, cup_home, cup_away, "United States/MLS", cup_home, matchup_cache=matchup_cache)

    return {
        "eastern_seeds": [{"seed": i + 1, "team": team} for i, team in enumerate([e1, e2, e3, e4, e5, e6, e7, e8, e9])],
        "western_seeds": [{"seed": i + 1, "team": team} for i, team in enumerate([w1, w2, w3, w4, w5, w6, w7, w8, w9])],
        "wildcard": {
            "east": {"home_team": e8, "away_team": e9, "winner": e_wc_winner},
            "west": {"home_team": w8, "away_team": w9, "winner": w_wc_winner},
        },
        "round_one": {
            "east": {"A": e_r1a, "B": e_r1b, "C": e_r1c, "D": e_r1d},
            "west": {"A": w_r1a, "B": w_r1b, "C": w_r1c, "D": w_r1d},
        },
        "conference_semifinals": {
            "east": [
                {"home_team": e_sf1_home, "away_team": e_sf1_away, "winner": e_sf1_winner},
                {"home_team": e_sf2_home, "away_team": e_sf2_away, "winner": e_sf2_winner},
            ],
            "west": [
                {"home_team": w_sf1_home, "away_team": w_sf1_away, "winner": w_sf1_winner},
                {"home_team": w_sf2_home, "away_team": w_sf2_away, "winner": w_sf2_winner},
            ],
        },
        "conference_finals": {
            "east": {"home_team": e_cf_home, "away_team": e_cf_away, "winner": e_champ},
            "west": {"home_team": w_cf_home, "away_team": w_cf_away, "winner": w_champ},
        },
        "mls_cup": {"home_team": cup_home, "away_team": cup_away, "winner": cup_winner},
    }


def normalize_raw_df(df):
    frame = df.copy()
    if {"HomeTeam", "AwayTeam", "FTHG", "FTAG", "FTR"}.issubset(frame.columns):
        return frame
    if {"Home", "Away", "HG", "AG", "Res"}.issubset(frame.columns):
        out = frame.copy()
        out["HomeTeam"] = out["Home"].astype(str).str.strip()
        out["AwayTeam"] = out["Away"].astype(str).str.strip()
        out["FTHG"] = pd.to_numeric(out["HG"], errors="coerce")
        out["FTAG"] = pd.to_numeric(out["AG"], errors="coerce")
        out["FTR"] = out["Res"].astype(str).str.strip().str.upper()
        if "Date" in out.columns:
            out["Date"] = out["Date"]
        return out
    return frame


def load_future_fixtures_from_espn(competition, espn_id=LIGA_MX_ESPN_ID, year=None):
    from datetime import UTC

    target_year = int(year or datetime.now().year)
    today = pd.Timestamp(datetime.now(UTC).date())
    start = today
    end = pd.Timestamp(f"{target_year}-12-31")
    rows = []
    seen = set()
    empty_streak = 0
    day = start
    while day <= end:
        url = ESPN_SCOREBOARD_API.format(espn_id=espn_id) + f"?dates={day.strftime('%Y%m%d')}"
        try:
            data = fetch_json(url, timeout=20)
        except Exception:
            empty_streak += 1
            day += pd.Timedelta(days=7 if empty_streak >= 5 else 1)
            continue

        events = data.get("events", []) or []
        if not events:
            empty_streak += 1
            day += pd.Timedelta(days=7 if empty_streak >= 5 else 1)
            continue
        empty_streak = 0

        for event in events:
            event_date = pd.to_datetime(event.get("date"), utc=True, errors="coerce")
            if pd.isna(event_date):
                continue
            match_date = event_date.tz_convert("UTC").tz_localize(None).normalize()
            if match_date.year != target_year or match_date < today:
                continue

            competitions = event.get("competitions", [])
            if not competitions:
                continue
            comp0 = competitions[0] or {}
            status_state = (
                ((comp0.get("status") or {}).get("type") or {}).get("state", "")
            ).strip().lower()
            if status_state and status_state not in {"pre"}:
                continue

            home_team = ""
            away_team = ""
            for competitor in comp0.get("competitors", []) or []:
                team_name = ((competitor.get("team") or {}).get("displayName") or "").strip()
                side = str(competitor.get("homeAway", "")).strip().lower()
                if side == "home":
                    home_team = team_name
                elif side == "away":
                    away_team = team_name
            if not home_team or not away_team:
                continue

            key = (match_date.date().isoformat(), home_team, away_team)
            if key in seen:
                continue
            seen.add(key)
            rows.append(
                {
                    "Date": match_date.date().isoformat(),
                    "HomeTeam": home_team,
                    "AwayTeam": away_team,
                    "FTHG": None,
                    "FTAG": None,
                    "FTR": "",
                }
            )
        day += pd.Timedelta(days=1)
    return pd.DataFrame(rows)


def run_monte_carlo_standard(teams, base_table, future_predictions, runs, competition="Mexico/Liga MX"):
    """Monte Carlo for single-table leagues (Liga MX), vectorized via ``shared.monte_carlo``."""
    played_values = [float((base_table.get(team) or {}).get("P", 0.0) or 0.0) for team in teams]
    least_played = min(played_values) if played_values else 0.0
    progress = min(1.0, least_played / float(pm.EARLY_SEASON_GAMES_THRESHOLD))
    jitter_scale = 0.05 * (1.0 - progress)
    return monte_carlo.simulate_season(
        teams, base_table, future_predictions, runs,
        jitter_scale=jitter_scale,
        seed=monte_carlo.stable_seed(competition, datetime.now().date().isoformat(), runs),
    )

def _fetch_liga_mx_teams():
    """Fetch current Liga MX team list from ESPN /teams endpoint."""
    url = f"https://site.api.espn.com/apis/site/v2/sports/soccer/{LIGA_MX_ESPN_ID}/teams"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode())
        teams_list = data.get("sports", [{}])[0].get("leagues", [{}])[0].get("teams", [])
        if not teams_list:
            return None
        teams = []
        for entry in teams_list:
            team = entry.get("team") or {}
            name = (team.get("displayName") or team.get("name") or "").strip()
            if name:
                teams.append(name)
        return sorted(set(teams))
    except Exception:
        return None


def _deduplicate_espn_fixtures(df, espn_future):
    """Return ESPN fixtures that aren't already played in *df*, or None."""
    espn_future = espn_future.copy()
    espn_future["DateParsed"] = pd.to_datetime(espn_future["Date"], errors="coerce")
    df["DateParsed"] = pd.to_datetime(df["Date"], dayfirst=True, format="mixed", errors="coerce")
    played_keys = set()
    for _, row in df.iterrows():
        home = str(row.get("HomeTeam", "")).strip()
        away = str(row.get("AwayTeam", "")).strip()
        ftr = str(row.get("FTR", "")).strip().upper()
        hg = pd.to_numeric(row.get("FTHG"), errors="coerce")
        ag = pd.to_numeric(row.get("FTAG"), errors="coerce")
        if home and away and ftr in {"H", "D", "A"} and pd.notna(hg) and pd.notna(ag):
            played_keys.add(tuple(sorted([home, away])))
    supplemental = []
    for _, row in espn_future.iterrows():
        home = str(row.get("HomeTeam", "")).strip()
        away = str(row.get("AwayTeam", "")).strip()
        if not home or not away:
            continue
        if tuple(sorted([home, away])) in played_keys:
            continue
        supplemental.append(row)
    if not supplemental:
        return None
    return pd.DataFrame(supplemental).dropna(axis=1, how="all")


def project_liga_mx_competition(ctx, competition, raw_file):
    """Project Liga MX for the active Jul–May (26-27 style) season.

    Liga MX plays Apertura (Aug–Dec) then Clausura (Jan–May). Across the full
    season each club typically faces every other club home and away (~34 games
    for an 18-team league). Treat season targeting like European leagues via
    ``season_calendar`` — not a Jan–Dec calendar year.
    """
    # Beyond-the-Stats root for shared season helpers
    _sp = os.path.dirname(os.path.dirname(BASE_DIR))
    if _sp not in sys.path:
        sys.path.insert(0, _sp)
    import season_calendar as sc

    csv_start_year = pm.parse_season_start_year(os.path.basename(raw_file))
    expected_year = sc.expected_season_start_year(competition)

    def _peek_counts():
        try:
            frame = normalize_raw_df(pd.read_csv(raw_file))
        except Exception:
            return 0, 0
        if "HomeTeam" not in frame.columns:
            return 0, 0
        teams = set(frame["HomeTeam"].dropna().astype(str).str.strip()) | set(
            frame["AwayTeam"].dropna().astype(str).str.strip()
        )
        teams.discard("")
        played = 0
        if "FTR" in frame.columns:
            played = int(frame["FTR"].astype(str).str.strip().isin(["H", "D", "A"]).sum())
        return len(teams), played

    n_teams, n_played = _peek_counts()
    now = datetime.now()
    is_current_season = proj_sched.prefer_current_season_csv(csv_start_year, expected_year)
    use_path_a = is_current_season

    if use_path_a:
        # ── PATH A: Current-season CSV exists ──────────────────────────
        df = normalize_raw_df(pd.read_csv(raw_file))
        required = {"Date", "HomeTeam", "AwayTeam", "FTHG", "FTAG", "FTR"}
        if not required.issubset(df.columns):
            return [], [], None

        espn_future = load_future_fixtures_from_espn(competition)
        if not espn_future.empty:
            supp = _deduplicate_espn_fixtures(df, espn_future)
            if supp is not None:
                df = pd.concat([df, supp], ignore_index=True, sort=False)

        df["DateParsed"] = pd.to_datetime(df["Date"], dayfirst=True, format="mixed", errors="coerce")
        df = df[df["HomeTeam"].notna() & df["AwayTeam"].notna()]
        # Keep only matches in the active Jul–May season window
        try:
            start, end = sc.european_season_bounds()
            df = df[
                df["DateParsed"].isna()
                | ((df["DateParsed"] >= start) & (df["DateParsed"] <= end))
            ]
        except Exception:
            pass
        df = df.sort_values(["DateParsed", "HomeTeam", "AwayTeam"], na_position="last").reset_index(drop=True)

        raw_teams = set(df["HomeTeam"].astype(str).str.strip()) | set(df["AwayTeam"].astype(str).str.strip())
        teams = sorted({r for t in raw_teams if (r := pm.resolve_team_name(t, ctx["available_teams"]))})
        if not teams:
            espn_teams = _fetch_liga_mx_teams() or []
            teams = sorted({r for t in espn_teams if (r := pm.resolve_team_name(t, ctx["available_teams"]))})
    else:
        # ── PATH B: No current-season CSV — ESPN/roster, zero played ──
        espn_teams = _fetch_liga_mx_teams() or []
        resolved = []
        unresolved = []
        for t in espn_teams:
            r = pm.resolve_team_name(t, ctx["available_teams"])
            if r:
                resolved.append(r)
            else:
                unresolved.append(t)
        if unresolved:
            print(f"  Liga MX PATH B unresolved: {sorted(set(unresolved))}")
            _append_mapping_if_missing(competition, unresolved, ctx["available_teams"], None)
            for t in unresolved:
                r = pm.resolve_team_name(t, ctx["available_teams"])
                if r:
                    resolved.append(r)
        teams = sorted(set(resolved))
        if not teams:
            print(f"  No current-season CSV and no resolved ESPN/roster for {competition}")
            return [], [], None
        print(
            f"  No current-season CSV (26-27 preseason) — "
            f"Liga MX PATH B ({len(teams)} teams, "
            f"~{proj_sched.expected_games_per_team(competition, len(teams))} games/team active tournament)"
        )
        # Active short tournament = single round-robin (17 games for 18 clubs),
        # not ESPN upcoming + full-year double RR.
        rows = []
        seen_ordered = set()
        for home, away in proj_sched.build_fixtures_for_competition(competition, teams):
            if (home, away) in seen_ordered:
                continue
            seen_ordered.add((home, away))
            rows.append({
                "Date": "", "HomeTeam": home, "AwayTeam": away,
                "FTHG": None, "FTAG": None, "FTR": "",
            })
        df = pd.DataFrame(rows)
        df["DateParsed"] = pd.to_datetime(df["Date"], errors="coerce")

    if not teams:
        return [], [], None

    table = init_table(teams)
    future_rows = []
    future_predictions = []
    seen_ordered = set()
    unresolved = []

    for _, row in df.iterrows():
        raw_home = str(row.get("HomeTeam", "")).strip()
        raw_away = str(row.get("AwayTeam", "")).strip()
        if not raw_home or not raw_away:
            continue
        home = pm.resolve_team_name(raw_home, ctx["available_teams"])
        away = pm.resolve_team_name(raw_away, ctx["available_teams"])
        if not home or not away:
            if raw_home and raw_home not in teams:
                unresolved.append(raw_home)
            if raw_away and raw_away not in teams:
                unresolved.append(raw_away)
            continue
        if home not in table or away not in table:
            continue

        ftr = str(row.get("FTR", "")).strip().upper()
        hg = pd.to_numeric(row.get("FTHG"), errors="coerce")
        ag = pd.to_numeric(row.get("FTAG"), errors="coerce")
        match_date = row.get("DateParsed")
        match_date_str = match_date.strftime("%Y-%m-%d") if pd.notna(match_date) else ""

        # Ordered home/away — keep both legs across Apertura + Clausura.
        pair_key = (home, away)
        if pair_key in seen_ordered:
            continue
        seen_ordered.add(pair_key)

        # PATH B / preseason: never treat rows as already played without a
        # current-season CSV. Mark played legs so the fill step does not
        # re-project them.
        if is_current_season and ftr in {"H", "D", "A"} and pd.notna(hg) and pd.notna(ag):
            apply_result(table, home, away, int(hg), int(ag), is_real=True)
            continue

        pred_res, phg, pag, probs = predict_match(ctx, home, away, competition)
        future_predictions.append(
            {
                "home_team": home,
                "away_team": away,
                "pred_home_goals": phg,
                "pred_away_goals": pag,
                "probs": probs,
            }
        )
        future_rows.append(
            {
                "competition": competition,
                "match_date": match_date_str,
                "home_team": home,
                "away_team": away,
                "predicted_result": pred_res,
                "pred_home_goals": phg,
                "pred_away_goals": pag,
                "prob_home": round(probs["H"], 6),
                "prob_draw": round(probs["D"], 6),
                "prob_away": round(probs["A"], 6),
            }
        )

    # PATH A may still miss the return legs — fill home-and-away gaps.
    for home in teams:
        for away in teams:
            if home == away or (home, away) in seen_ordered:
                continue
            # Skip if this ordered leg was already played in PATH A table data
            # (seen via apply_result counts is harder; just add missing predictions).
            seen_ordered.add((home, away))
            pred_res, phg, pag, probs = predict_match(ctx, home, away, competition)
            future_predictions.append(
                {
                    "home_team": home,
                    "away_team": away,
                    "pred_home_goals": phg,
                    "pred_away_goals": pag,
                    "probs": probs,
                }
            )
            future_rows.append(
                {
                    "competition": competition,
                    "match_date": "",
                    "home_team": home,
                    "away_team": away,
                    "predicted_result": pred_res,
                    "pred_home_goals": phg,
                    "pred_away_goals": pag,
                    "prob_home": round(probs["H"], 6),
                    "prob_draw": round(probs["D"], 6),
                    "prob_away": round(probs["A"], 6),
                }
            )

    if unresolved:
        print(f"  Liga MX: {len(set(unresolved))} unresolved team name(s): {sorted(set(unresolved))}")
        _append_mapping_if_missing(competition, unresolved, ctx["available_teams"], None)

    if not future_predictions:
        print(f"  No fixtures to project for {competition}")
        return [], [], None

    stat_sums, position_counts = run_monte_carlo_standard(
        teams, table, future_predictions, STANDARD_SIMULATION_RUNS, competition=competition,
    )
    out_rows = []
    n_teams = len(teams)
    top_n = min(4, n_teams)
    bottom_cutoff = max(1, n_teams - 2)
    for pos, team in enumerate(
        sorted(teams, key=lambda t: (-stat_sums[t]["Pts"], -stat_sums[t]["GD"], -stat_sums[t]["GF"], t)),
        start=1,
    ):
        sums = stat_sums[team]
        team_positions = position_counts.get(team, {})
        most_likely_pos, most_likely_count = max(
            team_positions.items(), key=lambda kv: kv[1], default=(pos, 0)
        )
        win_league_pct = (team_positions.get(1, 0) / STANDARD_SIMULATION_RUNS) * 100.0
        top4_pct = (sum(v for k, v in team_positions.items() if k <= top_n) / STANDARD_SIMULATION_RUNS) * 100.0
        bottom3_pct = (
            sum(v for k, v in team_positions.items() if k >= bottom_cutoff) / STANDARD_SIMULATION_RUNS
        ) * 100.0
        position_odds = {
            str(rank): round((team_positions.get(rank, 0) / STANDARD_SIMULATION_RUNS) * 100.0, 2)
            for rank in range(1, n_teams + 1)
        }
        out_rows.append(
            {
                "competition": competition,
                "position": pos,
                "team": team,
                "P": int(round(sums.get("P", 0.0) / STANDARD_SIMULATION_RUNS)),
                "W": int(round(sums.get("W", 0.0) / STANDARD_SIMULATION_RUNS)),
                "D": int(round(sums.get("D", 0.0) / STANDARD_SIMULATION_RUNS)),
                "L": int(round(sums.get("L", 0.0) / STANDARD_SIMULATION_RUNS)),
                "GF": int(round(sums.get("GF", 0.0) / STANDARD_SIMULATION_RUNS)),
                "GA": int(round(sums.get("GA", 0.0) / STANDARD_SIMULATION_RUNS)),
                "GD": int(round(sums.get("GD", 0.0) / STANDARD_SIMULATION_RUNS)),
                "Pts": int(round(sums.get("Pts", 0.0) / STANDARD_SIMULATION_RUNS)),
                "PlayedReal": int(round(sums.get("PlayedReal", 0.0) / STANDARD_SIMULATION_RUNS)),
                "PlayedPred": int(round(sums.get("PlayedPred", 0.0) / STANDARD_SIMULATION_RUNS)),
                "win_league_pct": round(win_league_pct, 2),
                "top4_pct": round(top4_pct, 2),
                "bottom3_pct": round(bottom3_pct, 2),
                "most_likely_position": int(most_likely_pos),
                "most_likely_position_pct": round((most_likely_count / STANDARD_SIMULATION_RUNS) * 100.0, 2),
                "position_odds_json": json.dumps(position_odds, separators=(",", ":"), sort_keys=True),
                "sim_runs": int(STANDARD_SIMULATION_RUNS),
            }
        )
    return out_rows, future_rows, None


def project_competition(ctx, competition, raw_file):
    def load_full_schedule_for_season(year):
        try:
            source = download_latest.fetch_source_dataframe()
        except Exception:
            return None
        required = {"Season", "Date", "Home", "Away", "HG", "AG", "Res"}
        if not required.issubset(source.columns):
            return None

        source = source.copy()
        source["SeasonInt"] = pd.to_numeric(source["Season"], errors="coerce")
        source = source[source["SeasonInt"] == float(year)]
        if source.empty:
            return None
        return source

    current_year = datetime.now().year
    full_schedule = load_full_schedule_for_season(current_year)
    if full_schedule is None:
        full_schedule = load_full_schedule_from_espn_season(current_year)
    if full_schedule is not None:
        df = full_schedule.copy()
    else:
        # If upcoming-season schedule is unavailable from source, project the full
        # MLS calendar year using league format rules (34 matches per team).
        df = build_synthetic_mls_schedule(ctx, current_year)

    required = {"Date", "Home", "Away", "HG", "AG", "Res"}
    if not required.issubset(df.columns):
        return [], []

    df["DateParsed"] = pd.to_datetime(df["Date"], dayfirst=True, format="mixed", errors="coerce")
    df = df[df["Home"].notna() & df["Away"].notna()]
    df = df.sort_values(["DateParsed", "Home", "Away"], na_position="last").reset_index(drop=True)

    east_teams, west_teams = resolve_conference_teams(ctx)
    canonical_teams = sorted(set(east_teams + west_teams))
    canonical_team_set = set(canonical_teams)
    table = init_table(canonical_teams)
    future_rows = []
    future_predictions = []
    key_to_team = {normalize_team_key(team): team for team in ctx["available_teams"]}
    seen_fixtures = set()
    seen_pairs = set()
    synthetic_df = build_synthetic_mls_schedule(ctx, current_year)
    allowed_pairs = set()
    for _, synth_row in synthetic_df.iterrows():
        sh = resolve_fixture_team(synth_row.get("Home", ""), ctx, key_to_team)
        sa = resolve_fixture_team(synth_row.get("Away", ""), ctx, key_to_team)
        if sh and sa and sh != sa and sh in canonical_team_set and sa in canonical_team_set:
            allowed_pairs.add((sh, sa))

    def add_predicted_fixture(home, away, match_date):
        pred_res, phg, pag, probs = predict_match(ctx, home, away, competition)
        future_predictions.append(
            {
                "home_team": home,
                "away_team": away,
                "pred_home_goals": phg,
                "pred_away_goals": pag,
                "probs": probs,
            }
        )
        future_rows.append(
            {
                "competition": competition,
                "match_date": match_date,
                "home_team": home,
                "away_team": away,
                "predicted_result": pred_res,
                "pred_home_goals": phg,
                "pred_away_goals": pag,
                "prob_home": round(probs["H"], 6),
                "prob_draw": round(probs["D"], 6),
                "prob_away": round(probs["A"], 6),
            }
        )

    for _, row in df.iterrows():
        raw_home = str(row["Home"]).strip()
        raw_away = str(row["Away"]).strip()
        home = resolve_fixture_team(raw_home, ctx, key_to_team)
        away = resolve_fixture_team(raw_away, ctx, key_to_team)
        if not home or not away or home == away:
            continue
        if home not in canonical_team_set or away not in canonical_team_set:
            continue
        match_date = row["DateParsed"].date().isoformat() if pd.notna(row["DateParsed"]) else ""
        fixture_key = (match_date, home, away)
        if fixture_key in seen_fixtures:
            continue
        seen_fixtures.add(fixture_key)
        seen_pairs.add((home, away))
        if (home, away) not in allowed_pairs:
            continue
        ftr = str(row.get("Res", "")).strip()
        hg = pd.to_numeric(row.get("HG"), errors="coerce")
        ag = pd.to_numeric(row.get("AG"), errors="coerce")
        is_played = ftr in {"H", "D", "A"} and pd.notna(hg) and pd.notna(ag)

        if is_played:
            apply_result(table, home, away, int(hg), int(ag), is_real=True)
            continue

        add_predicted_fixture(home, away, match_date)

    # If online sources do not yet expose the complete regular season schedule,
    # fill missing MLS-format fixtures so every team reaches 34 games.
    expected_fixtures = (len(canonical_teams) * 34) // 2
    if len(seen_pairs) < expected_fixtures:
        for home, away in sorted(allowed_pairs):
            if (home, away) in seen_pairs:
                continue
            seen_pairs.add((home, away))
            add_predicted_fixture(home, away, "")

    conference_lookup = build_conference_lookup()
    (
        stat_sums,
        league_pos_counts,
        east_pos_counts,
        west_pos_counts,
        cup_win_counts,
        make_playoffs_counts,
        round_reach_counts,
        elimination_counts,
    ) = run_monte_carlo_mls(
        canonical_teams, table, future_predictions, conference_lookup, SIMULATION_RUNS, ctx=ctx
    )
    averaged = {}
    for team in canonical_teams:
        sums = stat_sums.get(team, {})
        averaged[team] = {
            "P": int(round(sums.get("P", 0.0) / SIMULATION_RUNS)),
            "W": int(round(sums.get("W", 0.0) / SIMULATION_RUNS)),
            "D": int(round(sums.get("D", 0.0) / SIMULATION_RUNS)),
            "L": int(round(sums.get("L", 0.0) / SIMULATION_RUNS)),
            "GF": int(round(sums.get("GF", 0.0) / SIMULATION_RUNS)),
            "GA": int(round(sums.get("GA", 0.0) / SIMULATION_RUNS)),
            "GD": int(round(sums.get("GD", 0.0) / SIMULATION_RUNS)),
            "Pts": int(round(sums.get("Pts", 0.0) / SIMULATION_RUNS)),
            "PlayedReal": int(round(sums.get("PlayedReal", 0.0) / SIMULATION_RUNS)),
            "PlayedPred": int(round(sums.get("PlayedPred", 0.0) / SIMULATION_RUNS)),
        }
    out_rows = []
    ranked = sorted(averaged.items(), key=lambda kv: (-kv[1]["Pts"], -kv[1]["GD"], -kv[1]["GF"], kv[0]))

    def emit_rows(target_name, items, pos_counts):
        rows = []
        total_teams = len(items)
        for pos, (team, stats) in enumerate(items, start=1):
            rows.append(
                {
                    "competition": target_name,
                    "position": pos,
                    "team": team,
                    **stats,
                    **build_probability_columns(pos_counts, team, total_teams, SIMULATION_RUNS),
                }
            )
        return rows

    east_ranked = [item for item in ranked if conference_lookup.get(normalize_team_key(item[0])) == "east"]
    west_ranked = [item for item in ranked if conference_lookup.get(normalize_team_key(item[0])) == "west"]

    out_rows.extend(emit_rows("United States/MLS - Supporters Shield Table", ranked, league_pos_counts))
    if east_ranked:
        out_rows.extend(emit_rows("United States/MLS - Eastern Conference", east_ranked, east_pos_counts))
    if west_ranked:
        out_rows.extend(emit_rows("United States/MLS - Western Conference", west_ranked, west_pos_counts))

    # MLS Cup is a knockout bracket, not a league table — it is emitted solely
    # through the playoff bracket payload below (with winner/round-reach odds
    # accumulated per regular-season simulation). No table rows are written.
    bracket_payload = None
    if len(east_ranked) >= 9 and len(west_ranked) >= 9:
        bracket_payload = build_mls_playoff_bracket_prediction(ctx, east_ranked, west_ranked)
        cup_probs = counts_to_probability_map(cup_win_counts, SIMULATION_RUNS)
        make_playoffs_probs = counts_to_probability_map(make_playoffs_counts, SIMULATION_RUNS)
        round_reach_probs = nested_counts_to_probability_maps(round_reach_counts, SIMULATION_RUNS)
        elimination_probs = {
            team: {
                round_key: round((int(count) / max(1, SIMULATION_RUNS)) * 100.0, 2)
                for round_key, count in rounds.items()
                if int(count) > 0
            }
            for team, rounds in elimination_counts.items()
            if rounds
        }
        bracket_payload["simulations_run"] = int(SIMULATION_RUNS)
        if cup_probs:
            bracket_payload["mls_cup_winner_probabilities"] = cup_probs
        if make_playoffs_probs:
            bracket_payload["make_playoffs_probabilities"] = make_playoffs_probs
        if round_reach_probs:
            bracket_payload["round_reach_probabilities"] = round_reach_probs
        if elimination_probs:
            bracket_payload["elimination_round_probabilities"] = elimination_probs

    return out_rows, future_rows, bracket_payload


def main():
    _t0 = time.monotonic()
    print("[league-tables] START — loading models / discovering MLS competitions", flush=True)
    ctx = load_context()
    latest = latest_raw_file_per_competition(RAW_DIR)
    if not latest:
        print("No raw season files found — using synthetic/ESPN-only schedule for MLS", flush=True)
        latest = {MLS_COMPETITION: None}
    elif MLS_COMPETITION not in latest:
        # MLS itself has no CSV but other competitions (e.g. Liga MX) do
        latest[MLS_COMPETITION] = None

    all_tables = []
    all_future = []
    playoff_bracket = None
    comps = sorted(latest.items())
    total = len(comps)
    print(f"[league-tables] START — projecting {total} MLS/Liga MX competitions", flush=True)
    for idx, (competition, path) in enumerate(comps, start=1):
        print(f"[league-tables] START {competition} ({idx}/{total})", flush=True)
        try:
            if competition == LIGA_MX_COMPETITION:
                table_rows, future_rows, bracket_payload = project_liga_mx_competition(ctx, competition, path)
            else:
                table_rows, future_rows, bracket_payload = project_competition(ctx, competition, path)
            all_tables.extend(table_rows)
            all_future.extend(future_rows)
            if bracket_payload:
                playoff_bracket = bracket_payload
            print(
                f"[league-tables] DONE  {competition} ({idx}/{total}) — {len(table_rows)} rows",
                flush=True,
            )
        except Exception as e:
            print(f"[league-tables] ERROR {competition} ({idx}/{total}): {e}", flush=True)
    print(f"[league-tables] DONE with processing {total} competitions", flush=True)

    os.makedirs(OUT_DIR, exist_ok=True)
    pd.DataFrame(all_tables).to_csv(OUT_TABLE, index=False)
    pd.DataFrame(all_future).to_csv(OUT_MATCHES, index=False)
    if playoff_bracket is not None:
        with open(OUT_BRACKET, "w", encoding="utf-8") as fh:
            json.dump(playoff_bracket, fh, indent=2)
    _elapsed = time.monotonic() - _t0
    print(f"[league-tables] Projected league tables saved: {OUT_TABLE}", flush=True)
    print(f"[league-tables] Predicted remaining matches saved: {OUT_MATCHES}", flush=True)
    if playoff_bracket is not None:
        print(f"[league-tables] Predicted MLS playoff bracket saved: {OUT_BRACKET}", flush=True)
    print(f"[league-tables] DONE — elapsed {_elapsed:.1f}s", flush=True)


if __name__ == "__main__":
    main()
