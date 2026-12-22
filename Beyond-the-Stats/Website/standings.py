"""League tables and standings computation from live scores."""
import json
import os
import re
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

try:
    import fcntl
except ImportError:
    fcntl = None

def _acquire_file_lock(lock_handle):
    if fcntl:
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)

def _release_file_lock(lock_handle):
    if fcntl:
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)

import pandas as pd

import config
from competition_rules import (
    MLS_EASTERN_CONFERENCE_TEAMS,
    MLS_WESTERN_CONFERENCE_TEAMS,
    active_liga_mx_tournament_label,
    build_structured_standings_groups,
    canonical_team_name,
    classify_match_stage,
    collect_competition_games,
    competition_format_spec,
    cup_format,
    current_competition_phase,
    extract_group_label,
    filter_games_for_standings_competition,
    filter_games_to_liga_mx_tournament,
    filter_games_to_active_season,
    filter_mls_regular_season_games,
    is_domestic_league_standings_comp,
    load_wc_team_groups,
    mls_conference,
    normalize_team_key,
    package_real_standings,
    resolve_competition_query,
    resolve_mls_team_name,
    uses_h2h_tiebreaker,
    warm_competition_games_cache,
)
from espn_api import _fetch_leaders, _fetch_standings, LIVE_SCORE_FETCH_TIMEOUT
from team_utils import _to_int, decorate_standings_entry, decorate_standings_table

_real_tables: dict[str, dict] = {}
_team_display_mapping: dict[str, dict[str, str]] | None = None
_team_display_mapping_lock = threading.Lock()

_points_adjustments_cache: dict[str, dict[str, dict]] | None = None
_points_adjustments_cache_lock = threading.Lock()


def clear_points_adjustments_cache() -> None:
    """Invalidate in-memory points adjustments cache."""
    global _points_adjustments_cache
    with _points_adjustments_cache_lock:
        _points_adjustments_cache = None


def _load_points_adjustments(force_reload: bool = False) -> dict[str, dict[str, dict]]:
    """Return in-memory map of competition -> {team_key: adjustment_dict}."""
    global _points_adjustments_cache
    if not force_reload and _points_adjustments_cache is not None:
        return _points_adjustments_cache
    with _points_adjustments_cache_lock:
        if not force_reload and _points_adjustments_cache is not None:
            return _points_adjustments_cache
        items = []
        try:
            from shared.sqlite_store import load_all_points_adjustments
            items = load_all_points_adjustments()
        except Exception:
            items = []
        if not items and hasattr(config, "POINTS_ADJUSTMENTS_FILE") and os.path.exists(config.POINTS_ADJUSTMENTS_FILE):
            try:
                with open(config.POINTS_ADJUSTMENTS_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, list):
                        items = [r for r in data if isinstance(r, dict)]
            except Exception:
                pass

        indexed: dict[str, dict[str, dict]] = {}
        for row in items:
            comp = str(row.get("competition") or "").strip()
            team = str(row.get("team") or "").strip()
            if not comp or not team:
                continue
            base_comp = comp
            try:
                base_comp, _view = resolve_competition_query(comp)
            except Exception:
                base_comp = comp
            for c in {comp, base_comp}:
                c_key = c.lower()
                c_map = indexed.setdefault(c_key, {})
                c_map[team.lower()] = row
                try:
                    canon = canonical_team_name(team, c)
                    if canon:
                        c_map[canon.lower()] = row
                except Exception:
                    pass
        _points_adjustments_cache = indexed
        return _points_adjustments_cache


def get_points_adjustment_for_team(competition: str, team: str) -> dict | None:
    """Retrieve points adjustment dict for a team in a competition if configured."""
    comp = str(competition or "").strip()
    tm = str(team or "").strip()
    if not comp or not tm:
        return None
    adjustments = _load_points_adjustments()
    base_comp = comp
    try:
        base_comp, _view = resolve_competition_query(comp)
    except Exception:
        base_comp = comp
    for c in (comp.lower(), base_comp.lower()):
        c_map = adjustments.get(c)
        if not c_map:
            continue
        if tm.lower() in c_map:
            return c_map[tm.lower()]
        try:
            canon = canonical_team_name(tm, comp)
            if canon and canon.lower() in c_map:
                return c_map[canon.lower()]
        except Exception:
            pass
    return None


def get_all_points_adjustments_for_competition(competition: str) -> dict[str, dict]:
    """Return all team adjustments keyed by canonical team name for a competition."""
    comp = str(competition or "").strip()
    if not comp:
        return {}
    adjustments = _load_points_adjustments()
    base_comp = comp
    try:
        base_comp, _view = resolve_competition_query(comp)
    except Exception:
        base_comp = comp
    result: dict[str, dict] = {}
    for c in (base_comp.lower(), comp.lower()):
        c_map = adjustments.get(c)
        if c_map:
            for tm_key, adj in c_map.items():
                team_name = adj.get("team", tm_key)
                result[team_name] = adj
    return result


def _apply_adjustment_to_entry(entry: dict, adj: dict) -> dict:
    """Apply point deductions, baselines, and overrides to a single team standings entry."""
    if not adj or entry.get("_adjustment_applied"):
        return entry
    deduction = int(adj.get("deduction_points") or 0)
    baseline_pts = int(adj.get("baseline_points") or 0)
    override_pts = adj.get("override_pts")
    bp = int(adj.get("baseline_p") or 0)
    bw = int(adj.get("baseline_w") or 0)
    bd = int(adj.get("baseline_d") or 0)
    bl = int(adj.get("baseline_l") or 0)
    bgf = int(adj.get("baseline_gf") or 0)
    bga = int(adj.get("baseline_ga") or 0)
    reason = str(adj.get("deduction_reason") or "").strip()
    notes = str(adj.get("notes") or "").strip()

    if bp or bw or bd or bl or bgf or bga:
        entry["P"] = int(entry.get("P") or 0) + bp
        entry["W"] = int(entry.get("W") or 0) + bw
        entry["D"] = int(entry.get("D") or 0) + bd
        entry["L"] = int(entry.get("L") or 0) + bl
        entry["GF"] = int(entry.get("GF") or 0) + bgf
        entry["GA"] = int(entry.get("GA") or 0) + bga
        entry["GD"] = entry["GF"] - entry["GA"]

    if override_pts is not None and str(override_pts).strip() != "":
        entry["override_pts"] = int(override_pts)
        entry["Pts"] = int(override_pts)
    else:
        raw_pts = int(entry.get("Pts") or 0)
        entry["Pts"] = max(0, raw_pts + baseline_pts - deduction)

    if deduction > 0:
        entry["deduction"] = deduction
        entry["deduction_points"] = deduction
        if reason:
            entry["deduction_reason"] = reason
    if baseline_pts != 0:
        entry["baseline_points"] = baseline_pts
    if notes:
        entry["adjustment_notes"] = notes
    entry["_adjustment_applied"] = True
    return entry


def _apply_adjustments_to_table(table: dict, comp_name: str) -> None:
    """Mutate intermediate computed standings table with adjustments before ranking."""
    comp_adjustments = get_all_points_adjustments_for_competition(comp_name)
    if not comp_adjustments:
        return
    for team, row in list(table.items()):
        adj = get_points_adjustment_for_team(comp_name, team)
        if adj:
            _apply_adjustment_to_entry(row, adj)
    for team, adj in comp_adjustments.items():
        canon = _normalize_team_name(team, comp_name)
        if canon not in table and team not in table:
            row = {"P": 0, "W": 0, "D": 0, "L": 0, "GF": 0, "GA": 0, "GD": 0, "Pts": 0}
            _apply_adjustment_to_entry(row, adj)
            table[canon] = row


def _load_team_display_mapping() -> dict[str, dict[str, str]]:
    global _team_display_mapping
    if _team_display_mapping is not None:
        return _team_display_mapping
    with _team_display_mapping_lock:
        if _team_display_mapping is not None:
            return _team_display_mapping
        path = config.TEAM_NAME_DISPLAY_MAPPING_FILE
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8-sig") as f:
                    _team_display_mapping = json.load(f)
            except Exception:
                _team_display_mapping = {}
        else:
            _team_display_mapping = {}
        return _team_display_mapping


def _normalize_team_name(name: str, competition: str) -> str:
    text = str(name or "").strip()
    if not text:
        return ""
    # Prefer shared canonical resolver (key-aware mapping aliases).
    try:
        mapped = canonical_team_name(text, competition)
        if mapped and mapped != text:
            return mapped
        if mapped:
            text = mapped
    except Exception:
        pass
    mapping = _load_team_display_mapping()
    lower = text.lower()
    base_comp = competition
    try:
        from competition_rules import resolve_competition_query
        base_comp, _view = resolve_competition_query(competition)
    except Exception:
        pass
    # Competition-scoped lookup first (and Leagues Cup sibling maps).
    maps_to_try = []
    for key in (competition, base_comp):
        comp_map = mapping.get(key) if key else None
        if isinstance(comp_map, dict) and comp_map not in maps_to_try:
            maps_to_try.append(comp_map)
    if base_comp == "North America/Leagues Cup":
        for sibling in ("United States/MLS", "Mexico/Liga MX"):
            sibling_map = mapping.get(sibling)
            if isinstance(sibling_map, dict) and sibling_map not in maps_to_try:
                maps_to_try.append(sibling_map)
    for comp_map in maps_to_try:
        for raw, canon in comp_map.items():
            if str(raw).lower().strip() == lower and str(canon).strip():
                return str(canon).strip()
    # Do NOT fall through to unrelated competitions for short / ambiguous
    # names like "Inter" (Serie A) vs "Inter Miami" (MLS / Leagues Cup).
    if lower in {"inter", "miami"} and base_comp in {
        "North America/Leagues Cup", "United States/MLS",
    }:
        return "Inter Miami"
    if len(lower) <= 5:
        return text
    for comp_key, comp_entries in mapping.items():
        if not isinstance(comp_entries, dict):
            continue
        if comp_key in {competition, base_comp}:
            continue
        # Skip cross-country collisions for CONCACAF/MLS contexts.
        if base_comp.startswith(("North America/", "United States/", "Mexico/")) and not str(comp_key).startswith(
            ("North America/", "United States/", "Mexico/")
        ):
            continue
        for raw, canon in comp_entries.items():
            if str(raw).lower().strip() == lower and str(canon).strip():
                return str(canon).strip()
    return text


def _filter_games_to_known_roster(games: list, competition: str) -> list:
    """Keep only matches where both sides resolve into the competition roster.

    Used for Denmark/Danish Superliga where historical football-data ``DK1``
    feeds sometimes mixed in German Bundesliga clubs.
    """
    if not games:
        return []
    roster_keys: set[str] = set()
    try:
        league_teams = _load_league_teams()
        for team in league_teams.get(competition) or []:
            k = normalize_team_key(_normalize_team_name(str(team), competition) or team)
            if k:
                roster_keys.add(k)
    except Exception:
        pass
    try:
        if os.path.exists(config.CURRENT_SEASON_TEAMS_FILE):
            with open(config.CURRENT_SEASON_TEAMS_FILE, "r", encoding="utf-8") as fh:
                current = json.load(fh)
            for team in (current.get(competition) or []):
                k = normalize_team_key(_normalize_team_name(str(team), competition) or team)
                if k:
                    roster_keys.add(k)
    except Exception:
        pass
    # Always include football-data short names from the mapping file.
    try:
        mapping = _load_team_display_mapping().get(competition) or {}
        for raw, canon in mapping.items():
            for candidate in (raw, canon):
                k = normalize_team_key(candidate)
                if k:
                    roster_keys.add(k)
    except Exception:
        pass
    if not roster_keys:
        return list(games)

    german_block = {
        "bayern", "dortmund", "leverkusen", "stuttgart", "frankfurt", "wolfsburg",
        "gladbach", "leipzig", "hoffenheim", "augsburg", "heidenheim", "bochum",
        "mainz", "unionberlin", "koln", "koeln", "werder", "freiburg", "stpauli",
        "hamburger", "schalke",
    }

    def _ok(team: str) -> bool:
        canon = _normalize_team_name(team, competition) or team
        key = normalize_team_key(canon)
        if not key:
            return False
        if any(g in key for g in german_block):
            return False
        if key in roster_keys:
            return True
        # Allow close roster containment for accent/spelling variants.
        return any(key in rk or rk in key for rk in roster_keys if len(rk) >= 4 and len(key) >= 4)

    out = []
    for game in games:
        ht = str(game.get("home_team", "")).strip()
        at = str(game.get("away_team", "")).strip()
        if ht and at and _ok(ht) and _ok(at):
            out.append(game)
    return out


def _merge_standings_rows(existing: dict, incoming: dict, canon: str) -> dict:
    """Merge two table rows for the same canonical club.

    Identical duplicate rows (mapping served the same stats twice) collapse to one.
    Complementary alias rows (``Man City`` / ``Manchester City``) sum P/W/D/L/GF/GA/Pts.
    """
    try:
        eP, iP = int(existing.get("P") or 0), int(incoming.get("P") or 0)
    except Exception:
        return {**incoming, "team": canon}
    if iP <= 0:
        return {**existing, "team": canon}
    if eP <= 0:
        return {**incoming, "team": canon}
    if (
        eP == iP
        and existing.get("W") == incoming.get("W")
        and existing.get("D") == incoming.get("D")
        and existing.get("L") == incoming.get("L")
        and existing.get("Pts") == incoming.get("Pts")
        and existing.get("GF") == incoming.get("GF")
        and existing.get("GA") == incoming.get("GA")
    ):
        return {**existing, "team": canon}
    out = {**existing, "team": canon}
    for stat in ("P", "W", "D", "L", "GF", "GA", "Pts"):
        out[stat] = int(existing.get(stat) or 0) + int(incoming.get(stat) or 0)
    out["GD"] = int(out.get("GF") or 0) - int(out.get("GA") or 0)
    return out


def _dedupe_standings_groups(standings: dict, comp_name: str) -> dict:
    """Collapse duplicate team rows that survived incomplete name mapping.

    Uses the same football-data canonicals as predicted tables so
    ``Manchester City`` / ``Man City`` (etc.) become one row.
    """
    if not standings or not isinstance(standings.get("groups"), list):
        return standings
    base_comp, _view = resolve_competition_query(comp_name)
    new_groups = []
    for group in standings["groups"]:
        entries = group.get("entries") or []
        by_key: dict[str, dict] = {}
        order: list[str] = []
        for entry in entries:
            team = str(entry.get("team", "")).strip()
            if not team:
                continue
            canon = _normalize_team_name(team, base_comp)
            key = canon.lower()
            if key not in by_key:
                cloned = dict(entry)
                cloned["team"] = canon
                by_key[key] = cloned
                order.append(key)
            else:
                by_key[key] = _merge_standings_rows(by_key[key], entry, canon)
        deduped = [by_key[k] for k in order]
        for idx, row in enumerate(deduped, start=1):
            row["rank"] = idx
            row["position"] = idx
            decorate_standings_entry(row, comp_name)
        new_groups.append({**group, "entries": deduped})
    out = dict(standings)
    out["groups"] = new_groups
    return out


def _slugify_competition_for_output(competition: str) -> str:
    """Match Daily_Pipeline slugify: England/Premier League → england_premier_league."""
    out = (competition or "").strip().lower()
    out = out.replace("/", "_").replace(" ", "_").replace("-", "_")
    out = out.replace(".", "").replace(",", "").replace("'", "")
    while "__" in out:
        out = out.replace("__", "_")
    return out.strip("_") or "unknown"


def _teams_from_predicted_table(comp_name: str) -> list[str]:
    """Team names exactly as shown on the predictions tab (source of truth)."""
    base_comp, _view = resolve_competition_query(comp_name)
    lookup_names = [comp_name, base_comp]
    # 1) Projected CSV rows used by /api/league-data predicted tables.
    try:
        from predictions import _load_projected_competition_table

        for name in lookup_names:
            if not name:
                continue
            rows = _load_projected_competition_table(name) or []
            teams = [str(r.get("team", "")).strip() for r in rows if str(r.get("team", "")).strip()]
            if teams:
                return teams
    except Exception:
        pass
    # 2) Published LeagueResult JSON (same teams the site ships after pipeline).
    slug_names = []
    for name in lookup_names:
        if name:
            slug_names.append(_slugify_competition_for_output(name))
    for region in ("Europe", "Other", "National"):
        for slug in slug_names:
            path = os.path.join(config.PROJECT_DIR, "Output", region, "LeagueResult", f"{slug}.json")
            if not os.path.exists(path):
                continue
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    payload = json.load(fh)
                teams_raw = payload.get("teams") if isinstance(payload, dict) else None
                if not isinstance(teams_raw, list):
                    continue
                teams = []
                for row in teams_raw:
                    if isinstance(row, dict):
                        t = str(row.get("team", "")).strip()
                    else:
                        t = str(row or "").strip()
                    if t:
                        teams.append(t)
                if teams:
                    return teams
            except Exception:
                continue
    return []


def _canonical_roster_teams(comp_name: str) -> list[str]:
    """Return the team set real tables must share with predicted tables.

    Order of preference:
      1. ``current_season_teams.json`` (authoritative for promotion/relegation)
      2. Predicted/projected table teams (only when they match the current roster)
      3. ``league_teams.json`` (historical; may still contain relegated clubs)

    Preferring current-season first prevents real tables from locking onto a
    stale LeagueResult / projected CSV that still lists last year's clubs
    (e.g. Burnley / West Ham / Wolves in PL after they were relegated).
    """
    base_comp, _view = resolve_competition_query(comp_name)
    lookup_names = {comp_name, base_comp}
    raw_teams: list[str] = []

    try:
        if os.path.exists(config.CURRENT_SEASON_TEAMS_FILE):
            with open(config.CURRENT_SEASON_TEAMS_FILE, "r", encoding="utf-8-sig") as fh:
                current = json.load(fh)
            if isinstance(current, dict):
                for name in lookup_names:
                    cached = current.get(name)
                    if isinstance(cached, list) and len(cached) >= 2:
                        raw_teams = list(cached)
                        break
    except Exception:
        raw_teams = []

    if not raw_teams and base_comp in _UEFA_COMPETITIONS:
        # league_teams.json still lists last season's UEFA clubs. An empty
        # roster makes alignment keep the teams that actually played.
        return []

    if not raw_teams:
        predicted = _teams_from_predicted_table(comp_name)
        # Reject predicted rosters that still contain prior-season clubs when
        # current_season_teams is unavailable but league_teams is newer — if
        # predicted is empty we fall through.
        if predicted:
            raw_teams = list(predicted)

    if not raw_teams:
        league_teams = _load_league_teams()
        for name in lookup_names:
            cached = league_teams.get(name)
            if cached:
                raw_teams = list(cached)
                break

    seen: set[str] = set()
    out: list[str] = []
    for team in raw_teams:
        canon = _normalize_team_name(str(team).strip(), base_comp)
        if not canon:
            continue
        key = canon.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(canon)
    return out


def _align_standings_to_canonical_roster(standings: dict, comp_name: str) -> dict:
    """Re-key real rows onto mapped canons; drop alias orphans when roster known.

    Runs for every standings layout (single table, Liga MX tournament, MLS
    conferences, etc.). Every team name is passed through the shared mapping
    so ESPN/football-data dual labels cannot inflate the table.
    """
    if not standings or not isinstance(standings.get("groups"), list):
        return standings
    roster = _canonical_roster_teams(comp_name)
    base_comp, _view = resolve_competition_query(comp_name)
    layout = str(standings.get("standings_layout") or "")

    def _merge_entry(existing: dict, incoming: dict, canon: str) -> dict:
        return _merge_standings_rows(existing, incoming, canon)

    def _roster_for_group(group_name: str) -> list[str]:
        if not roster:
            return []
        name = str(group_name or "")
        if layout == "leagues_cup_dual":
            try:
                from competition_rules import leagues_cup_table_side
                return [t for t in roster if leagues_cup_table_side(t) == name]
            except Exception:
                return list(roster)
        if layout == "mls_conferences":
            if name == "Eastern Conference":
                return [t for t in roster if mls_conference(t) == "east"]
            if name == "Western Conference":
                return [t for t in roster if mls_conference(t) == "west"]
            return list(roster)
        return list(roster)

    new_groups = []
    for group in standings["groups"]:
        entries = group.get("entries") or []
        group_name = str(group.get("name") or "")

        # Always collapse aliases inside the group first.
        by_key: dict[str, dict] = {}
        order: list[str] = []
        for entry in entries:
            raw = str(entry.get("team", "")).strip()
            if not raw:
                continue
            canon = _normalize_team_name(raw, base_comp)
            if not canon:
                continue
            key = canon.lower()
            if key not in by_key:
                cloned = dict(entry)
                cloned["team"] = canon
                by_key[key] = cloned
                order.append(key)
            else:
                by_key[key] = _merge_entry(by_key[key], entry, canon)

        group_roster = _roster_for_group(group_name)
        comp_adjs = get_all_points_adjustments_for_competition(comp_name)
        if group_roster:
            for adj_tm in comp_adjs:
                canon_adj = _normalize_team_name(adj_tm, base_comp)
                if canon_adj and canon_adj not in group_roster:
                    group_roster.append(canon_adj)
            roster_set = set(group_roster)
            by_team = {
                t: {
                    "team": t, "rank": 0, "position": 0,
                    "P": 0, "W": 0, "D": 0, "L": 0, "GF": 0, "GA": 0, "GD": 0, "Pts": 0,
                }
                for t in group_roster
            }
            for key in order:
                row = by_key[key]
                team = row["team"]
                if team not in roster_set:
                    continue
                by_team[team] = _merge_entry(by_team[team], row, team)
            ranked_rows = list(by_team.values())
        else:
            for adj_tm in comp_adjs:
                canon_adj = _normalize_team_name(adj_tm, base_comp)
                adj_key = canon_adj.lower()
                if adj_key not in by_key:
                    seeded = {
                        "team": canon_adj, "rank": 0, "position": 0,
                        "P": 0, "W": 0, "D": 0, "L": 0, "GF": 0, "GA": 0, "GD": 0, "Pts": 0,
                    }
                    by_key[adj_key] = seeded
                    order.append(adj_key)
            ranked_rows = [by_key[k] for k in order]

        for row in ranked_rows:
            team_name = row.get("team", "")
            adj = get_points_adjustment_for_team(comp_name, team_name)
            if adj:
                _apply_adjustment_to_entry(row, adj)

        ranked = sorted(
            ranked_rows,
            key=lambda r: (
                -int(r.get("Pts") or 0),
                -int(r.get("GD") or 0),
                -int(r.get("GF") or 0),
                # Keep the UEFA league-phase order computed from away goals,
                # wins, and opponent strength when the primary keys tie.
                int(r.get("rank") or r.get("position") or 999),
                str(r.get("team") or ""),
            ),
        )
        for idx, row in enumerate(ranked, start=1):
            row["rank"] = idx
            row["position"] = idx
            decorate_standings_entry(row, comp_name)
        new_groups.append({**group, "entries": ranked})
    out = dict(standings)
    out["groups"] = new_groups
    return out


def _sanitize_real_standings(standings: dict | None, comp_name: str) -> dict | None:
    """Dedupe + align so real tables always match the predicted team set.

    Safe to call on persisted cache rows that predate mapping fixes.
    """
    if not standings or not isinstance(standings, dict):
        return standings
    cleaned = _dedupe_standings_groups(standings, comp_name)
    cleaned = _align_standings_to_canonical_roster(cleaned, comp_name)
    return cleaned


_real_tables_lock = threading.Lock()

_real_leaders: dict[str, dict] = {}
_real_leaders_lock = threading.Lock()

LEADER_CATEGORY_LABELS = {
    "goals": "Goals",
    "assists": "Assists",
    "yellowCards": "Yellow Cards",
    "yellowCard": "Yellow Cards",
    "redCards": "Red Cards",
    "redCard": "Red Cards",
    "shotsOnGoal": "Shots on Goal",
    "shotsOnGoalPerGame": "Shots/Game",
    "passes": "Passes",
    "passAccuracy": "Pass Accuracy",
    "tackles": "Tackles",
    "interceptions": "Interceptions",
    "fouls": "Fouls",
    "offsides": "Offsides",
    "saves": "Saves",
    "cleanSheet": "Clean Sheets",
    "cleanSheets": "Clean Sheets",
    "minutesPlayed": "Minutes",
    "appearances": "Appearances",
    "gameStarted": "Starts",
    "gameWinningGoals": "GWG",
    "hatTricks": "Hat Tricks",
    "penaltyKickGoals": "PK Goals",
    "penaltyKickAttempts": "PK Att",
    "ownGoals": "Own Goals",
    "crosses": "Crosses",
    "corners": "Corners",
    "blocks": "Blocks",
    "clearances": "Clearances",
    "aerialsWon": "Aerials Won",
    "duelsWon": "Duels Won",
}

def _load_persisted_standings():
    """Load persisted standings from disk into ``_real_tables`` on startup."""
    if not os.path.exists(config.REAL_TABLES_PERSIST_FILE):
        return
    try:
        with open(config.REAL_TABLES_PERSIST_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            with _real_tables_lock:
                for comp_name, table in data.items():
                    if table is not None:
                        # Re-sanitize so older caches cannot serve ESPN/football-data
                        # duplicate rows or a roster that diverges from predictions.
                        cleaned = _sanitize_real_standings(table, comp_name)
                        _real_tables[comp_name] = cleaned if cleaned is not None else table
    except Exception:
        pass


def _persist_real_tables():
    """Write the entire ``_real_tables`` cache to disk so it survives restarts."""
    try:
        with _real_tables_lock:
            data = dict(_real_tables)
        os.makedirs(os.path.dirname(config.REAL_TABLES_PERSIST_FILE), exist_ok=True)
        with open(config.REAL_TABLES_PERSIST_FILE, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False)
    except Exception:
        pass


def _load_league_teams():
    """Load persisted league-team rosters from league_teams.json.

    Returns ``{competition_name: [team_name, ...]}`` or ``{}``.
    """
    if not os.path.exists(config.LEAGUE_TEAMS_FILE):
        return {}
    try:
        with open(config.LEAGUE_TEAMS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {}


# Warm after ``_load_league_teams`` exists — sanitize-on-load may need it.
_load_persisted_standings()


_espn_roster_cache: dict[str, list[str]] = {}


def _fetch_espn_roster_for_competition(comp_name: str) -> list[str]:
    """Best-effort roster fetch from ESPN when local league_teams.json is missing."""
    if comp_name in _espn_roster_cache:
        return _espn_roster_cache[comp_name]
    espn_id = config.LIVE_SCORE_COMPETITIONS.get(comp_name)
    if not espn_id:
        _espn_roster_cache[comp_name] = []
        return []
    try:
        import urllib.request
        ctx = None
        try:
            import certifi
            import ssl
            ctx = ssl.create_default_context(cafile=certifi.where())
        except Exception:
            ctx = None

        url = f"{config.LIVE_SCORE_ESPN_BASE}/{espn_id}/teams"
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with (urllib.request.urlopen(req, timeout=12, context=ctx) if ctx else urllib.request.urlopen(req, timeout=12)) as resp:
            payload = json.load(resp)
        teams: list[str] = []
        for league in (payload.get("sports") or [{}])[0].get("leagues") or []:
            for team_entry in league.get("teams") or []:
                entry = team_entry.get("team", team_entry)
                name = str(entry.get("displayName", "")).strip()
                if name:
                    teams.append(name)
        teams = sorted(set(teams))
        _espn_roster_cache[comp_name] = teams
        return teams
    except Exception:
        _espn_roster_cache[comp_name] = []
        return []


def _load_live_score_history(from_date: str | None = None):
    """Load completed live-score games (SQLite preferred, JSON fallback)."""
    try:
        from shared import sqlite_store as _sqlite_store

        rows = _sqlite_store.load_live_score_history(from_date=from_date)
        if rows:
            return rows
    except Exception:
        pass
    if not os.path.exists(config.LIVE_SCORE_HISTORY_FILE):
        return []
    try:
        with open(config.LIVE_SCORE_HISTORY_FILE, "r") as f:
            games = json.load(f)
    except Exception:
        return []
    if not isinstance(games, list):
        return []
    filtered = []
    for game in games:
        if not isinstance(game, dict):
            continue
        match_id = str(game.get("match_id", "")).strip().lower()
        if match_id.startswith("test-") or "test-past-games" in match_id:
            continue
        if from_date:
            kickoff = str(game.get("kickoff_utc", "") or game.get("match_date", ""))[:10]
            if kickoff and kickoff < from_date:
                continue
        filtered.append(game)
    return filtered


_live_history_write_lock = threading.Lock()


def _live_history_cutoff(as_of=None):
    """Retention cutoff for live-score history: 30 days ago, in Eastern time."""
    today = as_of or datetime.now(ZoneInfo("America/New_York")).date()
    return today - timedelta(days=30)


def _live_history_game_date(game):
    for field in (
        "kickoff_utc",
        "kickoff_et",
        "match_datetime_utc",
        "completed_at",
        "match_date_iso",
        "match_date",
        "scoreboard_date",
    ):
        raw = str(game.get(field, "") or "").strip()
        if not raw:
            continue
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
            try:
                return datetime.strptime(raw, "%Y-%m-%d").date()
            except ValueError:
                continue
        if re.fullmatch(r"\d{8}", raw):
            try:
                return datetime.strptime(raw, "%Y%m%d").date()
            except ValueError:
                continue
        try:
            text = raw.replace("Z", "+00:00")
            if len(text) >= 5 and text[-5] in "+-" and text[-3] != ":":
                text = text[:-2] + ":" + text[-2:]
            parsed = datetime.fromisoformat(text)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(ZoneInfo("America/New_York")).date()
        except (ValueError, TypeError):
            pass
        try:
            parsed = pd.to_datetime(raw, utc=True, errors="coerce")
            if pd.notna(parsed):
                return parsed.tz_convert("America/New_York").date()
        except Exception:
            continue
    return None


def _live_history_game_key(game):
    match_id = str(game.get("match_id", "") or "").strip()
    if match_id:
        return f"id:{match_id}"
    game_date = _live_history_game_date(game)
    competition = str(game.get("competition", "") or "").strip()
    home_raw = str(game.get("home_team", "") or "").strip()
    away_raw = str(game.get("away_team", "") or "").strip()
    try:
        home = (canonical_team_name(home_raw, competition) or home_raw).lower()
        away = (canonical_team_name(away_raw, competition) or away_raw).lower()
    except Exception:
        home = home_raw.lower()
        away = away_raw.lower()
    if game_date and home and away:
        return f"fixture:{game_date.isoformat()}|{competition.lower()}|{home}|{away}"
    return ""


def _read_live_history_strict():
    if not os.path.exists(config.LIVE_SCORE_HISTORY_FILE):
        return []
    with open(config.LIVE_SCORE_HISTORY_FILE, "r", encoding="utf-8") as handle:
        payload = json.load(handle)
    if not isinstance(payload, list):
        raise ValueError("live score history must be a JSON list")
    return [row for row in payload if isinstance(row, dict)]


def _atomic_write_live_history(games):
    directory = os.path.dirname(config.LIVE_SCORE_HISTORY_FILE)
    os.makedirs(directory, exist_ok=True)
    fd, temporary_path = tempfile.mkstemp(prefix=".live-score-history-", suffix=".json", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(games, handle, indent=2, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, config.LIVE_SCORE_HISTORY_FILE)
    finally:
        if os.path.exists(temporary_path):
            os.unlink(temporary_path)


def _upsert_live_score_history(games, as_of=None):
    """Append/update history without allowing an empty poll to erase the file.

    Writes are process- and cross-process locked, atomic, deduplicated, and
    retain 30 days of history. Rows with no parseable
    date are kept rather than silently discarded.
    """
    incoming = [dict(game) for game in (games or []) if isinstance(game, dict)]
    if not incoming:
        return {"inserted": 0, "updated": 0, "pruned": 0, "total": len(_load_live_score_history())}

    lock_path = f"{config.LIVE_SCORE_HISTORY_FILE}.lock"
    os.makedirs(os.path.dirname(lock_path), exist_ok=True)
    with _live_history_write_lock:
        with open(lock_path, "a+", encoding="utf-8") as lock_handle:
            _acquire_file_lock(lock_handle)
            try:
                existing = _read_live_history_strict()
                by_key = {}
                keyless = []
                for row in existing:
                    key = _live_history_game_key(row)
                    if key:
                        by_key[key] = row
                    else:
                        keyless.append(row)

                inserted = 0
                updated = 0
                for row in incoming:
                    # Always map team names through the master alias file so
                    # ESPN display names cannot create duplicate standings rows.
                    comp = str(row.get("competition", "")).strip()
                    if comp:
                        try:
                            ht = canonical_team_name(row.get("home_team"), comp)
                            at = canonical_team_name(row.get("away_team"), comp)
                            if ht:
                                row["home_team"] = ht
                            if at:
                                row["away_team"] = at
                            winner = str(row.get("winner") or "").strip()
                            if winner:
                                mapped_w = canonical_team_name(winner, comp)
                                if mapped_w:
                                    row["winner"] = mapped_w
                        except Exception:
                            pass
                    key = _live_history_game_key(row)
                    if not key:
                        keyless.append(row)
                        inserted += 1
                        continue
                    if key in by_key:
                        merged = dict(by_key[key])
                        merged.update({k: v for k, v in row.items() if v not in (None, "")})
                        by_key[key] = merged
                        updated += 1
                    else:
                        by_key[key] = row
                        inserted += 1

                cutoff = _live_history_cutoff(as_of)
                combined = list(by_key.values()) + keyless
                retained = [
                    row for row in combined
                    if _live_history_game_date(row) is None or _live_history_game_date(row) >= cutoff
                ]
                pruned = len(combined) - len(retained)
                retained.sort(
                    key=lambda row: str(
                        row.get("kickoff_utc")
                        or row.get("match_datetime_utc")
                        or row.get("completed_at")
                        or ""
                    ),
                    reverse=True,
                )
                _atomic_write_live_history(retained)
                try:
                    from shared import sqlite_store as _sqlite_store

                    # Append/upsert into SQLite without applying the JSON 30-day
                    # prune so APIs retain long-term history forever.
                    _sqlite_store.upsert_live_score_history(list(by_key.values()) + keyless)
                except Exception as exc:
                    print(f"[live-history] sqlite upsert skipped: {exc}")
                return {
                    "inserted": inserted,
                    "updated": updated,
                    "pruned": pruned,
                    "total": len(retained),
                }
            finally:
                _release_file_lock(lock_handle)


def _save_live_score_history(games):
    """Compatibility wrapper: merge supplied rows instead of replacing history."""
    return _upsert_live_score_history(games)


BELGIAN_REGULAR_LIMIT = 30  # 16 teams × 2 rounds

_UEFA_COMPETITIONS = {
    "Europe/Champions League", "Europe/Europa League", "Europe/Conference League",
    "Europe/Champions League", "Europe/Europa League", "Europe/Conference League",
}


def _competition_names_for_lookup(comp_name):
    """Return competition keys to scan when discovering teams for standings."""
    base_comp, _view = resolve_competition_query(comp_name)
    names = [comp_name]
    if base_comp and base_comp not in names:
        names.append(base_comp)
    return names


def _mls_conference(team_name):
    return mls_conference(team_name)


_MLS_LIVE_TABLE_VIEWS = (
    "United States/MLS - Eastern Conference",
    "United States/MLS - Western Conference",
    "United States/MLS - Supporters Shield Table",
)


def _live_standings_refresh_targets(comp_name: str) -> list[str]:
    """Competition keys whose real tables should refresh after a live final."""
    if config.is_one_off_competition(comp_name):
        return []  # friendlies have no table
    base, _view = resolve_competition_query(comp_name)
    live_keys = set(config.LIVE_SCORE_COMPETITIONS.keys())
    if base not in live_keys and comp_name not in _MLS_LIVE_TABLE_VIEWS:
        return []

    targets: list[str] = []
    seen: set[str] = set()

    def _add(name: str) -> None:
        if name and name not in seen:
            seen.add(name)
            targets.append(name)

    if base in live_keys:
        _add(base)
    if base == config.MLS_COMPETITION:
        for view in _MLS_LIVE_TABLE_VIEWS:
            _add(view)
    elif comp_name in _MLS_LIVE_TABLE_VIEWS:
        _add(comp_name)
    return targets


def table_age_seconds(updated) -> float | None:
    """Age of a cached table's ``updated_at`` (naive local or tz-aware ISO-8601).

    Returns None when it cannot be parsed. The old inline check subtracted an
    aware timestamp from naive ``datetime.now()``, raised, and treated the
    table as fresh forever (a one-game WSL/NWSL table was served for hours).
    """
    try:
        ts = datetime.fromisoformat(str(updated).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    now = datetime.now(timezone.utc) if ts.tzinfo is not None else datetime.now()
    return (now - ts).total_seconds()


def refresh_real_standings_after_live_final(comp_name: str) -> list[str]:
    """Recompute and persist real standings when a live match finishes.

    Forces a fresh games index (so the just-written history row is included),
    bypasses the in-memory standings TTL, writes ``standings_cache.json``, and
    patches only the real-table fields in any existing league-data cache.
    Predicted tables are not touched — those update only on pipeline refresh.
    """
    targets = _live_standings_refresh_targets(comp_name)
    if not targets:
        return []

    warm_competition_games_cache(force=True)

    updated: list[str] = []
    tables_by_name: dict[str, dict] = {}
    for name in targets:
        _clear_standings_cache(name)
        table = _compute_standings_from_history(name, force_recompute=True)
        if table and table.get("groups"):
            updated.append(name)
            tables_by_name[name] = table

    if updated:
        try:
            from league_data import patch_league_data_real_table

            for name, table in tables_by_name.items():
                patch_league_data_real_table(name, table)
        except Exception:
            pass
        try:
            from cup_data import patch_cup_data_real_table

            for name, table in tables_by_name.items():
                patch_cup_data_real_table(name, table)
        except Exception:
            pass
        print(f"[live-standings] Updated real table(s) after final whistle: {', '.join(updated)}")

    return updated


def _compute_standings_from_history(comp_name, force_recompute=False):
    """Compute league / group standings purely from completed live-score results.

    Handles:
      - single-table (standard league)
      - group-stage (World Cup, UCL groups)
      - MLS conferences (east / west split)
      - Belgian Pro League 2-phase detection (regular table until phase 2 starts)
      - Scottish Premiership split (top 6 / bottom 6 after 33 games)
      - UEFA league-phase format (single table, then knockout)
    Applies correct tiebreakers per league (GD-first vs H2H-first).
    Returns ``None`` if no completed games are available, and always for
    one-off competitions (friendlies: no league table).
    """
    if config.is_one_off_competition(comp_name):
        return None
    # Prefer a fresh in-memory / persisted table before re-scanning history files.
    if not force_recompute:
        with _real_tables_lock:
            cached = _real_tables.get(comp_name)
    else:
        cached = None
    if isinstance(cached, dict) and cached.get("groups"):
        updated = cached.get("updated_at", "")
        if not updated:
            return cached
        age = table_age_seconds(updated)
        if age is not None and age < float(getattr(config, "REAL_TABLES_CACHE_TTL", 300)):
            return cached

    base_comp, mls_view = resolve_competition_query(comp_name)
    # Only count games from the active season window (drops prior May finales
    # during Jul–Aug preseason when no new-season CSV exists yet).
    comp_games = filter_games_to_active_season(
        collect_competition_games(comp_name),
        base_comp,
    )
    comp_games = filter_games_for_standings_competition(comp_games, base_comp)
    # Domestic leagues: only fixtures between two clubs on the league roster
    # (excludes cup ties vs lower divisions and mis-bucketed continental games).
    if is_domestic_league_standings_comp(base_comp):
        comp_games = _filter_games_to_known_roster(comp_games, base_comp)
    if base_comp == config.LIGA_MX_COMPETITION or base_comp.startswith("Mexico/"):
        # Liga MX already has tournament filtering; re-apply after season filter.
        try:
            comp_games = filter_games_to_liga_mx_tournament(
                comp_games, active_liga_mx_tournament_label()
            ) or comp_games
        except Exception:
            pass
    if base_comp == "United States/MLS":
        # Never count Open Cup / Leagues Cup / friendlies / playoffs toward
        # Supporters Shield or conference tables.
        comp_games = filter_mls_regular_season_games(comp_games)
    if base_comp == "United States/NWSL":
        # NWSL Shield table = regular season only (ESPN season slug
        # "playoffs---..." -> stage "playoffs" on live and past rows).
        comp_games = [
            g for g in comp_games
            if "playoff" not in f"{g.get('stage', '')} {g.get('round', '')}".lower()
        ]
    if not comp_games:
        return None

    for g in comp_games:
        raw_ht = str(g.get("home_team", ""))
        raw_at = str(g.get("away_team", ""))
        g["home_team"] = _normalize_team_name(raw_ht, base_comp)
        g["away_team"] = _normalize_team_name(raw_at, base_comp)

    def _finalize(groups, source="computed", current_phase=None):
        if mls_view and groups:
            view_map = {
                "east": "Eastern Conference",
                "west": "Western Conference",
                "shield": "Supporters Shield",
            }
            target = view_map.get(mls_view)
            if target:
                filtered = [g for g in groups if g.get("name") == target]
                if filtered:
                    groups = filtered
        response = package_real_standings(
            comp_name,
            groups,
            source,
            current_phase=current_phase,
        )
        # Always collapse ESPN/football-data aliases and align to the same
        # canonical roster predicted tables use (Premier League etc.).
        response = _sanitize_real_standings(response, comp_name) or response
        with _real_tables_lock:
            _real_tables[comp_name] = response
        _persist_real_tables()
        return response

    fmt = cup_format(base_comp)
    team_to_group = load_wc_team_groups(comp_games) if base_comp == "International/World Cup" else {}
    group_stage_games = [
        g for g in comp_games
        if classify_match_stage(g, base_comp, team_to_group) == "group"
    ]
    league_games = [
        g for g in comp_games
        if classify_match_stage(g, base_comp, team_to_group) == "league"
    ]
    has_groups = bool(group_stage_games) or any(
        "group" in str(g.get("round", "")).lower() for g in comp_games
    )
    if fmt and fmt.get("format") in {
        "group_stage_then_knockout",
        "league_phase_then_knockout",
        "dual_league_phase_then_knockout",
    }:
        has_groups = bool(group_stage_games)

    def _extract_group(round_name):
        """Extract group label from ESPN round name e.g. 'Group Stage - Group A' → 'A'."""
        m = re.search(r'Group\s+([A-Z0-9]+)', round_name)
        if m:
            return m.group(1)
        parts = round_name.replace("Group Stage", "").replace("-", "").split()
        for p in parts:
            if p.strip():
                return p.strip()[:3]
        return ""

    def _h2h_scores(tied_teams, all_matches):
        """Head-to-head points, GD, GF among a set of tied teams."""
        scores = {t: {"pts": 0, "gd": 0, "gf": 0} for t in tied_teams}
        ts = set(tied_teams)
        for home, away, hg, ag in all_matches:
            if home in ts and away in ts:
                if hg > ag:
                    scores[home]["pts"] += 3
                elif ag > hg:
                    scores[away]["pts"] += 3
                else:
                    scores[home]["pts"] += 1
                    scores[away]["pts"] += 1
                scores[home]["gd"] += hg - ag
                scores[home]["gf"] += hg
                scores[away]["gd"] += ag - hg
                scores[away]["gf"] += ag
        return scores

    def _init_table(teams):
        table = {}
        for t in sorted(teams):
            table[t] = {"P": 0, "W": 0, "D": 0, "L": 0, "GF": 0, "GA": 0, "GD": 0, "Pts": 0}
        return table

    def _apply_result(table, home, away, hg, ag, game=None):
        hs = table.setdefault(home, {"P": 0, "W": 0, "D": 0, "L": 0, "GF": 0, "GA": 0, "GD": 0, "Pts": 0})
        at = table.setdefault(away, {"P": 0, "W": 0, "D": 0, "L": 0, "GF": 0, "GA": 0, "GD": 0, "Pts": 0})
        hs["P"] += 1; at["P"] += 1
        hs["GF"] += int(hg); hs["GA"] += int(ag)
        at["GF"] += int(ag); at["GA"] += int(hg)
        hs["GD"] = hs["GF"] - hs["GA"]
        at["GD"] = at["GF"] - at["GA"]
        no_draws = bool((fmt or {}).get("no_draws"))
        decided_pk = bool(game and (
            game.get("decided_by_penalties")
            or "pen" in str(game.get("detail") or game.get("status_detail") or "").lower()
        ))
        winner = str((game or {}).get("winner") or "").strip()
        if hg > ag:
            hs["W"] += 1; at["L"] += 1; hs["Pts"] += 3
        elif ag > hg:
            at["W"] += 1; hs["L"] += 1; at["Pts"] += 3
        elif no_draws and (decided_pk or winner):
            # Leagues Cup style: regulation draw → shootout awards 2 / 1.
            win_team = winner
            if not win_team:
                win_team = home  # last resort; prefer explicit winner
            if win_team == away or (not winner and False):
                at["W"] += 1; hs["L"] += 1
                at["Pts"] += 2; hs["Pts"] += 1
            else:
                hs["W"] += 1; at["L"] += 1
                hs["Pts"] += 2; at["Pts"] += 1
            hs["D"] = hs.get("D", 0)
            at["D"] = at.get("D", 0)
        else:
            hs["D"] += 1; at["D"] += 1; hs["Pts"] += 1; at["Pts"] += 1

    def _rank_uefa_league_phase(table, all_matches):
        """Rank a UEFA league-phase table with the sporting tie-breakers.

        Points, goal difference, goals scored, away goals, wins, away wins,
        then opponents' points / goal difference / goals. Disciplinary points
        and club coefficient are omitted when those feeds are unavailable.
        """
        _apply_adjustments_to_table(table, comp_name)
        away_goals = {team: 0 for team in table}
        wins = {team: 0 for team in table}
        away_wins = {team: 0 for team in table}
        opponents = {team: [] for team in table}
        for home, away, hg, ag in all_matches or []:
            if home not in table or away not in table:
                continue
            opponents[home].append(away)
            opponents[away].append(home)
            away_goals[away] += int(ag)
            if hg > ag:
                wins[home] += 1
            elif ag > hg:
                wins[away] += 1
                away_wins[away] += 1
        opp_pts = {}
        opp_gd = {}
        opp_gf = {}
        for team, opps in opponents.items():
            opp_pts[team] = sum(int(table[o]["Pts"]) for o in opps if o in table)
            opp_gd[team] = sum(int(table[o]["GD"]) for o in opps if o in table)
            opp_gf[team] = sum(int(table[o]["GF"]) for o in opps if o in table)
        return sorted(
            table.items(),
            key=lambda kv: (
                -int(kv[1]["Pts"]),
                -int(kv[1]["GD"]),
                -int(kv[1]["GF"]),
                -int(away_goals.get(kv[0], 0)),
                -int(wins.get(kv[0], 0)),
                -int(away_wins.get(kv[0], 0)),
                -int(opp_pts.get(kv[0], 0)),
                -int(opp_gd.get(kv[0], 0)),
                -int(opp_gf.get(kv[0], 0)),
                kv[0],
            ),
        )

    def _rank_table(table, all_matches=None):
        _apply_adjustments_to_table(table, comp_name)
        use_h2h = uses_h2h_tiebreaker(comp_name) and all_matches is not None
        if not use_h2h:
            return sorted(table.items(), key=lambda kv: (-kv[1]["Pts"], -kv[1]["GD"], -kv[1]["GF"], kv[0]))
        from collections import defaultdict
        pts_groups = defaultdict(list)
        for team in table:
            pts_groups[table[team]["Pts"]].append(team)
        result = []
        for pts in sorted(pts_groups, reverse=True):
            tied = pts_groups[pts]
            if len(tied) == 1:
                result.append((tied[0], table[tied[0]]))
            else:
                h2h = _h2h_scores(tied, all_matches)
                sorted_tied = sorted(
                    tied,
                    key=lambda t: (
                        -h2h[t]["pts"], -h2h[t]["gd"], -h2h[t]["gf"],
                        -table[t]["GD"], -table[t]["GF"], t,
                    ),
                )
                for team in sorted_tied:
                    result.append((team, table[team]))
        return result

    # ── Leagues Cup 2026: dual MLS / Liga MX Phase One tables ─────
    if base_comp == "North America/Leagues Cup" or (
        fmt and fmt.get("format") == "dual_league_phase_then_knockout"
    ):
        from competition_rules import (
            LEAGUES_CUP_TABLE_LIGA_MX,
            LEAGUES_CUP_TABLE_MLS,
            leagues_cup_table_side,
        )

        def _outcome_points(home, away, hg, ag, game):
            """Return (home_pts, away_pts, home_wdl, away_wdl) for one match."""
            no_draws = bool((fmt or {}).get("no_draws"))
            decided_pk = bool(game and (
                game.get("decided_by_penalties")
                or "pen" in str(game.get("detail") or game.get("status_detail") or "").lower()
            ))
            winner = str((game or {}).get("winner") or "").strip()
            if hg > ag:
                return 3, 0, "W", "L"
            if ag > hg:
                return 0, 3, "L", "W"
            if no_draws and (decided_pk or winner):
                if winner == away:
                    return 1, 2, "L", "W"
                return 2, 1, "W", "L"
            return 1, 1, "D", "D"

        def _credit_team(table, team, gf, ga, pts, wdl):
            row = table.setdefault(
                team, {"P": 0, "W": 0, "D": 0, "L": 0, "GF": 0, "GA": 0, "GD": 0, "Pts": 0}
            )
            row["P"] += 1
            row["GF"] += int(gf)
            row["GA"] += int(ga)
            row["GD"] = row["GF"] - row["GA"]
            row["Pts"] += int(pts)
            if wdl == "W":
                row["W"] += 1
            elif wdl == "L":
                row["L"] += 1
            else:
                row["D"] += 1

        phase_games = group_stage_games or [
            g for g in comp_games
            if classify_match_stage(g, base_comp, team_to_group) != "knockout"
        ]
        mls_table = {}
        liga_table = {}
        for g in phase_games:
            ht = str(g.get("home_team", "")).strip()
            at = str(g.get("away_team", "")).strip()
            if not ht or not at:
                continue
            try:
                hs = int(g.get("home_score", 0))
                as_ = int(g.get("away_score", 0))
            except (TypeError, ValueError):
                continue
            hp, ap, hwdl, awdl = _outcome_points(ht, at, hs, as_, g)
            side_map = {
                LEAGUES_CUP_TABLE_MLS: mls_table,
                LEAGUES_CUP_TABLE_LIGA_MX: liga_table,
            }
            home_side = leagues_cup_table_side(ht)
            away_side = leagues_cup_table_side(at)
            if home_side in side_map:
                _credit_team(side_map[home_side], ht, hs, as_, hp, hwdl)
            if away_side in side_map:
                _credit_team(side_map[away_side], at, as_, hs, ap, awdl)

        def _entries(table):
            ranked = _rank_table(table)
            return [{"team": team, "rank": pos, **stats} for pos, (team, stats) in enumerate(ranked, 1)]

        groups = [
            {"name": LEAGUES_CUP_TABLE_MLS, "entries": _entries(mls_table)},
            {"name": LEAGUES_CUP_TABLE_LIGA_MX, "entries": _entries(liga_table)},
        ]
        return _finalize(
            groups,
            source="computed",
            current_phase=current_competition_phase(comp_games, base_comp),
        )

    # ── World Cup / group-stage cups ─────────────────────────────
    if base_comp == "International/World Cup" or (
        fmt and fmt.get("format") == "group_stage_then_knockout" and group_stage_games
    ):
        groups_data = {}
        games_for_groups = group_stage_games or [
            g for g in comp_games if "group" in str(g.get("round", "")).lower()
        ]
        for g in games_for_groups:
            group = extract_group_label(g, team_to_group)
            if not group:
                continue
            groups_data.setdefault(group, []).append(g)

        groups = []
        for group_name in sorted(groups_data):
            games = groups_data[group_name]
            teams = set()
            for g in games:
                teams.add(str(g.get("home_team", "")))
                teams.add(str(g.get("away_team", "")))
            teams.discard("")
            if not teams:
                continue
            table = _init_table(teams)
            match_records = []
            for g in games:
                ht = str(g.get("home_team", ""))
                at = str(g.get("away_team", ""))
                hs = int(g.get("home_score", 0))
                as_ = int(g.get("away_score", 0))
                if ht and at:
                    _apply_result(table, ht, at, hs, as_)
                    match_records.append((ht, at, hs, as_))
            ranked = _rank_table(table, match_records if uses_h2h_tiebreaker(base_comp) else None)
            entries = [{"team": team, "rank": pos, **stats} for pos, (team, stats) in enumerate(ranked, 1)]
            groups.append({"name": f"Group {group_name}", "entries": entries})

        if groups:
            return _finalize(
                groups,
                source="computed",
                current_phase=current_competition_phase(comp_games, base_comp),
            )

        if base_comp == "International/World Cup" or (
            fmt and fmt.get("format") == "group_stage_then_knockout"
        ):
            return _finalize(
                [],
                source="computed",
                current_phase=current_competition_phase(comp_games, base_comp),
            )

    # ── League-phase format (UCL/UEL/UECL) ──────────────────────
    # ESPN league-phase games often arrive with a blank round, and
    # classify_match_stage labels them "group". Build the single 36-team
    # table from every non-knockout result instead of requiring has_groups
    # to be false (that path used to drop every blank-round game).
    is_league_phase = base_comp in _UEFA_COMPETITIONS
    is_mls = base_comp == "United States/MLS"
    is_belgian = "belgium" in comp_name.lower() or "belgian" in comp_name.lower()
    is_scottish = "scotland" in comp_name.lower() or "scottish" in comp_name.lower()
    is_liga_mx = base_comp == config.LIGA_MX_COMPETITION

    if is_league_phase:
        teams = set()
        match_records = []
        phase_games = [
            g for g in comp_games
            if classify_match_stage(g, base_comp, team_to_group) != "knockout"
        ]
        for g in phase_games:
            ht = str(g.get("home_team", ""))
            at = str(g.get("away_team", ""))
            if ht and at:
                teams.add(ht)
                teams.add(at)
        if not teams:
            return None
        table = _init_table(teams)
        for g in phase_games:
            ht = str(g.get("home_team", ""))
            at = str(g.get("away_team", ""))
            hs = int(g.get("home_score", 0))
            as_ = int(g.get("away_score", 0))
            if ht and at:
                _apply_result(table, ht, at, hs, as_)
                match_records.append((ht, at, hs, as_))
        ranked = _rank_uefa_league_phase(table, match_records)
        entries = []
        for pos, (team, stats) in enumerate(ranked, 1):
            row = {"team": team, "rank": pos, **stats}
            entries.append(row)
        groups = [{"name": "League Phase", "entries": entries}]
        return _finalize(groups, source="computed")

    if base_comp in getattr(config, "TIERED_NATIONS_LEAGUES", {}):
        # Tiered Nations League: one table per ESPN group (League A, Group A
        # ...). Only games between two teams of the same group count, so
        # knockout ties and Gold Cup play-ins never enter a table.
        try:
            from nations_league import group_membership
            membership = group_membership(base_comp)
        except Exception:
            membership = []
        if membership:
            tier_groups = []
            for grp in membership:
                members = {_normalize_team_name(t, base_comp) for t in grp["teams"]}
                table = _init_table(members)
                match_records = []
                for g in comp_games:
                    ht, at = str(g.get("home_team", "")), str(g.get("away_team", ""))
                    stage = f"{g.get('stage', '')} {g.get('round', '')}".lower()
                    if ht not in members or at not in members:
                        continue
                    if any(word in stage for word in ("quarter", "semi", "final", "play", "prelim")):
                        continue
                    hs, as_ = int(g.get("home_score", 0)), int(g.get("away_score", 0))
                    _apply_result(table, ht, at, hs, as_)
                    match_records.append((ht, at, hs, as_))
                ranked = _rank_table(table, match_records if uses_h2h_tiebreaker(comp_name) else None)
                tier_groups.append({
                    "name": grp["name"], "tier": grp["tier"], "group": grp["group"],
                    "entries": [{"team": team, "rank": pos, **stats} for pos, (team, stats) in enumerate(ranked, 1)],
                })
            return _finalize(tier_groups, source="computed")

    if has_groups:
        groups_data = {}
        group_games_map = {}
        games_for_groups = group_stage_games or comp_games
        for g in games_for_groups:
            if classify_match_stage(g, base_comp, team_to_group) == "knockout":
                continue
            group = extract_group_label(g, team_to_group) or _extract_group(str(g.get("round", "")))
            if not group:
                continue
            group_games_map.setdefault(group, []).append(g)

        for group_name in sorted(group_games_map):
            games = group_games_map[group_name]
            teams = set()
            for g in games:
                teams.add(str(g.get("home_team", "")))
                teams.add(str(g.get("away_team", "")))
            teams.discard("")
            if not teams:
                continue
            table = _init_table(teams)
            match_records = []
            for g in games:
                ht = str(g.get("home_team", ""))
                at = str(g.get("away_team", ""))
                hs = int(g.get("home_score", 0))
                as_ = int(g.get("away_score", 0))
                if ht and at:
                    _apply_result(table, ht, at, hs, as_)
                    match_records.append((ht, at, hs, as_))
            ranked = _rank_table(table, match_records if uses_h2h_tiebreaker(comp_name) else None)
            entries = []
            for pos, (team, stats) in enumerate(ranked, 1):
                entries.append({"team": team, "rank": pos, **stats})
            groups_data[group_name] = {"name": f"Group {group_name}", "entries": entries}

        if not groups_data:
            return None
        groups = [{"name": gd["name"], "entries": gd["entries"]} for _, gd in sorted(groups_data.items())]
        return _finalize(groups, source="computed")


    # ── MLS conference split ─────────────────────────────────
    if is_mls:
        teams = set()
        match_records = []
        for g in comp_games:
            ht = str(g.get("home_team", ""))
            at = str(g.get("away_team", ""))
            if ht and at:
                teams.add(ht)
                teams.add(at)
        if not teams:
            return None
        # Build full MLS table
        full_table = _init_table(teams)
        for g in comp_games:
            ht = str(g.get("home_team", ""))
            at = str(g.get("away_team", ""))
            hs = int(g.get("home_score", 0))
            as_ = int(g.get("away_score", 0))
            if ht and at:
                full_table[ht] = full_table.get(ht, _init_table([ht])[ht])
                full_table[at] = full_table.get(at, _init_table([at])[at])
                _apply_result(full_table, ht, at, hs, as_)
                match_records.append((ht, at, hs, as_))
        ranked = _rank_table(full_table, match_records)
        all_entries = [{"team": team, "rank": pos, **stats} for pos, (team, stats) in enumerate(ranked, 1)]

        # Conference tables use full-season stats (all 34 games), same as Supporters Shield.
        # Copy rows so East/West ranking cannot mutate shared Shield dicts.
        east_teams = {t for t in teams if _mls_conference(t) == "east"}
        west_teams = {t for t in teams if _mls_conference(t) == "west"}
        east_table = {team: dict(full_table[team]) for team in east_teams if team in full_table}
        west_table = {team: dict(full_table[team]) for team in west_teams if team in full_table}
        east_ranked = _rank_table(east_table, match_records)
        west_ranked = _rank_table(west_table, match_records)

        groups = [
            {"name": "Supporters Shield", "entries": all_entries},
            {
                "name": "Eastern Conference",
                "entries": [
                    {"team": t, "rank": i + 1, **dict(s)}
                    for i, (t, s) in enumerate(east_ranked)
                ],
            },
            {
                "name": "Western Conference",
                "entries": [
                    {"team": t, "rank": i + 1, **dict(s)}
                    for i, (t, s) in enumerate(west_ranked)
                ],
            },
        ]
        return _finalize(groups, source="computed")


    # ── Scottish Premiership split ───────────────────────────
    if is_scottish:
        teams = set()
        match_records = []
        phase_games = group_stage_games or comp_games
        for g in phase_games:
            ht = str(g.get("home_team", ""))
            at = str(g.get("away_team", ""))
            if ht and at:
                teams.add(ht)
                teams.add(at)
        if not teams:
            return None
        table = _init_table(teams)
        for g in phase_games:
            ht = str(g.get("home_team", ""))
            at = str(g.get("away_team", ""))
            hs = int(g.get("home_score", 0))
            as_ = int(g.get("away_score", 0))
            if ht and at:
                _apply_result(table, ht, at, hs, as_)
                match_records.append((ht, at, hs, as_))
        ranked = _rank_table(table, match_records if uses_h2h_tiebreaker(comp_name) else None)
        total_games = sum(1 for t, s in ranked if s["P"] > 0) and max(s["P"] for _, s in ranked) if ranked else 0
        # Split into top 6 / bottom 6 after 33 games
        if total_games >= 33:
            top6 = [t for t, s in ranked[:6]]
            bottom6 = [t for t, s in ranked[6:]]
            top_table = {t: table[t] for t in top6 if t in table}
            bottom_table = {t: table[t] for t in bottom6 if t in table}
            top_ranked = _rank_table(top_table)
            bottom_ranked = _rank_table(bottom_table)
            groups = [
                {"name": "Championship Group", "entries": [{"team": t, "rank": i+1, **s} for i, (t, s) in enumerate(top_ranked)]},
                {"name": "Relegation Group", "entries": [{"team": t, "rank": i+1, **s} for i, (t, s) in enumerate(bottom_ranked)]},
            ]
        else:
            entries = [{"team": team, "rank": pos, **stats} for pos, (team, stats) in enumerate(ranked, 1)]
            groups = [{"name": "Overall", "entries": entries}]

        return _finalize(groups, source="computed")
    if is_belgian:
        teams = set()
        match_records = []
        phase_games = group_stage_games or comp_games
        for g in phase_games:
            ht = str(g.get("home_team", ""))
            at = str(g.get("away_team", ""))
            if ht and at:
                teams.add(ht)
                teams.add(at)
        if not teams:
            return None
        table = _init_table(teams)
        for g in phase_games:
            ht = str(g.get("home_team", ""))
            at = str(g.get("away_team", ""))
            hs = int(g.get("home_score", 0))
            as_ = int(g.get("away_score", 0))
            if ht and at:
                _apply_result(table, ht, at, hs, as_)
                match_records.append((ht, at, hs, as_))
        ranked = _rank_table(table, match_records if uses_h2h_tiebreaker(comp_name) else None)
        max_gp = max(s["P"] for _, s in ranked) if ranked else 0
        entries = [{"team": team, "rank": pos, **stats} for pos, (team, stats) in enumerate(ranked, 1)]

        if max_gp >= BELGIAN_REGULAR_LIMIT:
            # Phase 2: split into championship / europe / relegation groups
            championship = entries[:6]
            europe = entries[6:12]
            relegation = entries[12:]
            groups = [
                {"name": "Championship Play-off", "entries": championship},
                {"name": "Europe Play-off", "entries": europe},
                {"name": "Relegation Play-off", "entries": relegation},
            ]
        else:
            groups = [{"name": "Regular Season", "entries": entries}]

        return _finalize(groups, source="computed")


    # ── Liga MX active tournament (Apertura / Clausura) ────────
    if is_liga_mx:
        tournament_label = active_liga_mx_tournament_label()
        tournament_games = filter_games_to_liga_mx_tournament(comp_games, tournament_label)
        if not tournament_games:
            fallback = _build_fallback_standings(comp_name)
            if fallback is not None:
                with _real_tables_lock:
                    _real_tables[comp_name] = fallback
                _persist_real_tables()
                return fallback
            return None
        teams = set()
        match_records = []
        for g in tournament_games:
            ht = str(g.get("home_team", ""))
            at = str(g.get("away_team", ""))
            if ht and at:
                teams.add(ht)
                teams.add(at)
        if not teams:
            return None
        table = _init_table(teams)
        for g in tournament_games:
            ht = str(g.get("home_team", ""))
            at = str(g.get("away_team", ""))
            hs = int(g.get("home_score", 0))
            as_ = int(g.get("away_score", 0))
            if ht and at:
                _apply_result(table, ht, at, hs, as_)
                match_records.append((ht, at, hs, as_))
        ranked = _rank_table(table, match_records if uses_h2h_tiebreaker(comp_name) else None)
        entries = [{"team": team, "rank": pos, **stats} for pos, (team, stats) in enumerate(ranked, 1)]
        groups = [{"name": tournament_label, "entries": entries}]
        return _finalize(groups, source="computed")


    # ── Standard single table ────────────────────────────────
    if fmt and fmt.get("format") == "group_stage_then_knockout":
        return None
    table_games = league_games or comp_games
    teams = set()
    match_records = []
    for g in table_games:
        ht = str(g.get("home_team", ""))
        at = str(g.get("away_team", ""))
        if ht and at:
            teams.add(ht)
            teams.add(at)
    if not teams:
        return None
    table = _init_table(teams)
    for g in table_games:
        ht = str(g.get("home_team", ""))
        at = str(g.get("away_team", ""))
        hs = int(g.get("home_score", 0))
        as_ = int(g.get("away_score", 0))
        if ht and at:
            _apply_result(table, ht, at, hs, as_)
            match_records.append((ht, at, hs, as_))
    ranked = _rank_table(table, match_records if uses_h2h_tiebreaker(comp_name) else None)
    entries = [{"team": team, "rank": pos, **stats} for pos, (team, stats) in enumerate(ranked, 1)]
    groups = [{"name": "Overall", "entries": entries}]
    return _finalize(groups, source="computed")


def _get_or_fetch_standings(comp_name, computed=True):
    """Return cached standings for *comp_name*.

    Defaults to *computed* (from ``live_score_history.json``).
    Set *computed* = ``False`` to fetch from ESPN instead (legacy).
    """
    if not computed:
        espn_id = config.LIVE_SCORE_COMPETITIONS.get(comp_name)
        if espn_id:
            now = datetime.now()
            with _real_tables_lock:
                cached = _real_tables.get(comp_name)
                if cached:
                    updated = cached.get("updated_at", "")
                    try:
                        age = (now - datetime.fromisoformat(updated)).total_seconds()
                    except Exception:
                        age = config.REAL_TABLES_CACHE_TTL + 1
                    if age < config.REAL_TABLES_CACHE_TTL:
                        return cached
            data = _fetch_standings(comp_name, espn_id)
            if data:
                with _real_tables_lock:
                    _real_tables[comp_name] = data
                _persist_real_tables()
            return data
    return _compute_standings_from_history(comp_name)


def _clear_standings_cache(comp_name):
    """Force next fetch of *comp_name* standings to hit ESPN and reload points adjustments."""
    clear_points_adjustments_cache()
    with _real_tables_lock:
        _real_tables.pop(comp_name, None)

def _get_or_fetch_leaders(comp_name):
    """Return cached leaders for *comp_name*, or fetch+store if stale/missing."""
    espn_id = config.LIVE_SCORE_COMPETITIONS.get(comp_name)
    if not espn_id:
        return None
    now = datetime.now()
    with _real_leaders_lock:
        cached = _real_leaders.get(comp_name)
        if cached:
            updated = cached.get("updated_at", "")
            try:
                age = (now - datetime.fromisoformat(updated)).total_seconds()
            except Exception:
                age = config.REAL_LEADERS_CACHE_TTL + 1
            if age < config.REAL_LEADERS_CACHE_TTL:
                return cached
    data = _fetch_leaders(comp_name, espn_id)
    if data:
        with _real_leaders_lock:
            _real_leaders[comp_name] = data
    return data


def _clear_leaders_cache(comp_name):
    """Force next fetch of *comp_name* leaders to hit ESPN."""
    with _real_leaders_lock:
        _real_leaders.pop(comp_name, None)


def _clear_all_real_data_caches():
    """Drop all in-memory ESPN standings/leaders caches (e.g. after pipeline refresh)."""
    clear_points_adjustments_cache()
    with _real_tables_lock:
        _real_tables.clear()
    with _real_leaders_lock:
        _real_leaders.clear()
    try:
        from routes.leagues import clear_league_leaders_cache
        clear_league_leaders_cache()
    except Exception:
        pass

def _fill_placeholder_tables(data):
    """Fill ``data["tables"]`` with zero-stat team entries from league_teams.json
    for any competition in ``data["leagues"]`` that has no projected table data.

    Falls back to team discovery from local prediction/projected CSVs when the
    persisted roster file is missing (common for Liga MX early in the season).

    Mutates ``data["tables"]`` in place.
    """
    league_teams = _load_league_teams()
    tables = data.get("tables", {})
    leagues = data.get("leagues", [])
    for comp_name in leagues:
        if comp_name in tables and tables[comp_name]:
            continue
        roster = league_teams.get(comp_name)
        if not roster:
            roster = _fetch_espn_roster_for_competition(comp_name)
        if roster:
            entries = []
            for pos, team in enumerate(sorted(roster), start=1):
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
            continue

        fallback = _build_fallback_standings(comp_name)
        if not fallback or not fallback.get("groups"):
            continue
        entries = []
        for group in fallback["groups"]:
            for entry in group.get("entries", []):
                team = str(entry.get("team", "")).strip()
                if not team:
                    continue
                rank = entry.get("rank") or entry.get("position") or (len(entries) + 1)
                entries.append({
                    "position": rank,
                    "team": team,
                    "P": int(entry.get("P") or 0),
                    "W": int(entry.get("W") or 0),
                    "D": int(entry.get("D") or 0),
                    "L": int(entry.get("L") or 0),
                    "GF": int(entry.get("GF") or 0),
                    "GA": int(entry.get("GA") or 0),
                    "GD": int(entry.get("GD") or 0),
                    "Pts": int(entry.get("Pts") or 0),
                    "PlayedReal": 0,
                    "PlayedPred": 0,
                    "win_league_pct": 0.0,
                    "top4_pct": 0.0,
                    "bottom3_pct": 0.0,
                    "most_likely_position": rank,
                    "most_likely_position_pct": 0.0,
                    "position_odds": {},
                    "sim_runs": 0,
                })
        if entries:
            entries.sort(key=lambda item: item.get("position") or 999)
            tables[comp_name] = entries
    for c_name, tbl_entries in list(tables.items()):
        if isinstance(tbl_entries, list):
            for e in tbl_entries:
                if isinstance(e, dict):
                    decorate_standings_entry(e, c_name)
    data["tables"] = tables

def _build_fallback_standings(comp_name):
    """Return a placeholder standings dict with all known teams on 0 points.

    Reads every upcoming prediction CSV source (including ``Output/`` dirs)
    and projected table CSVs for *comp_name* and returns teams sorted
    alphabetically.  If no teams are found, returns ``None``.

    Does NOT call ESPN API — teams are discovered from local CSV data only.

    Response shape (matches ``_compute_standings_from_history``):
    ``{"competition": str, "groups": [{"name": "...", "entries": [...]}, ...]}``
    where group names follow each competition's real table rules (MLS conferences,
    Belgian regular season, UEFA league phase, World Cup groups, etc.).
    """
    base_comp, _view = resolve_competition_query(comp_name)
    lookup_names = _competition_names_for_lookup(comp_name)
    teams = set()
    used_current_season_roster = False

    # 1. Prefer current-season roster, then broader league_teams.json
    try:
        if os.path.exists(config.CURRENT_SEASON_TEAMS_FILE):
            with open(config.CURRENT_SEASON_TEAMS_FILE, "r", encoding="utf-8-sig") as fh:
                current = json.load(fh)
            if isinstance(current, dict):
                for lookup_name in lookup_names:
                    cached = current.get(lookup_name)
                    if isinstance(cached, list) and len(cached) >= 2:
                        teams.update(cached)
                        used_current_season_roster = True
                        break
    except Exception:
        pass
    league_teams = _load_league_teams()
    if not teams:
        for lookup_name in lookup_names:
            cached = league_teams.get(lookup_name)
            if cached:
                teams.update(cached)

    # 2. Upcoming / projected CSVs — ONLY when no authoritative current-season
    # roster exists. Unioning CSVs reintroduces relegated clubs still present
    # in stale prediction files (PL Burnley/West Ham/Wolves symptom).
    if not used_current_season_roster:
        csv_sources = [
            config.GLOBAL_UPCOMING_FILE,
            config.MLS_UPCOMING_FILE,
            config.EXTRA_UPCOMING_FILE,
            config.CUP_UPCOMING_FILE,
            config.NATIONAL_UPCOMING_FILE,
            os.path.join(config.PROJECT_DIR, "Output", "Upcoming", "all_upcoming.csv"),
            os.path.join(config.PROJECT_DIR, "Output", "Europe", "Upcoming", "europe_upcoming.csv"),
            os.path.join(config.PROJECT_DIR, "Output", "National", "Upcoming", "national_upcoming.csv"),
            config.GLOBAL_PROJECTED_TABLE_FILE,
            config.MLS_PROJECTED_TABLE_FILE,
            config.EXTRA_PROJECTED_TABLE_FILE,
            config.CUP_PROJECTED_TABLE_FILE,
        ]
        for path in csv_sources:
            if not os.path.exists(path):
                continue
            try:
                df = pd.read_csv(path, dtype=str, encoding="utf-8")
            except Exception:
                continue
            if "competition" not in df.columns:
                continue
            mask = df["competition"].astype(str).str.strip().isin(lookup_names)
            sub = df[mask]
            if sub.empty:
                continue
            if "team" in sub.columns:
                teams.update(sub["team"].dropna().astype(str).str.strip())
            elif "home_team" in sub.columns:
                teams.update(sub["home_team"].dropna().astype(str).str.strip())
            if "away_team" in sub.columns:
                teams.update(sub["away_team"].dropna().astype(str).str.strip())

    # Normalize all team names through the mapping file to prevent duplicates
    normalized = set()
    for team in teams:
        normed = _normalize_team_name(team, base_comp)
        if normed:
            normalized.add(normed)
    if base_comp == "United States/MLS":
        normalized = {resolve_mls_team_name(team) for team in normalized if resolve_mls_team_name(team)}
    teams = normalized

    if not teams:
        return None

    groups = build_structured_standings_groups(comp_name, sorted(teams))
    if not groups:
        return None
    response = package_real_standings(comp_name, groups, "placeholder")
    return _sanitize_real_standings(response, comp_name) or response


# ---------------------------------------------------------------------------
# League Form Table Computation
# ---------------------------------------------------------------------------

def compute_league_form_table(comp_name: str, window: int = 5) -> dict:
    """Compute league form tables (overall, home, away splits) for the past N matches.

    Returns dict with keys:
        competition, window, overall, home, away
    Where each split contains ranked rows with P, W, D, L, GF, GA, GD, Pts, ppg, form, form_details.
    """
    if config.is_one_off_competition(comp_name):
        return {"competition": comp_name, "window": window, "overall": [], "home": [], "away": []}
    from competition_rules import (
        collect_competition_games,
        canonical_team_name,
        resolve_competition_query,
    )
    from team_utils import decorate_standings_entry, _to_int

    base_comp, _view = resolve_competition_query(comp_name)
    all_games = collect_competition_games(comp_name)
    if not all_games and base_comp != comp_name:
        all_games = collect_competition_games(base_comp)

    # Filter to completed games with valid scores
    valid_games = []
    for g in (all_games or []):
        hg = _to_int(g.get("home_score"))
        ag = _to_int(g.get("away_score"))
        if hg is None or ag is None:
            continue
        status = str(g.get("status") or "").lower()
        if status in {"pre", "in", "live", "sched", "scheduled"}:
            continue
        dt_str = str(g.get("match_date") or g.get("date") or g.get("kickoff_utc") or "")[:10]
        h_team = canonical_team_name(str(g.get("home_team") or ""), base_comp)
        a_team = canonical_team_name(str(g.get("away_team") or ""), base_comp)
        if not h_team or not a_team or h_team == a_team:
            continue
        valid_games.append({
            "date": dt_str,
            "home_team": h_team,
            "away_team": a_team,
            "home_score": hg,
            "away_score": ag,
            "match_id": str(g.get("match_id") or ""),
        })

    # Sort games chronologically ascending (oldest to newest)
    valid_games.sort(key=lambda x: (x["date"], x["match_id"]))

    team_matches_overall: dict[str, list[dict]] = {}
    team_matches_home: dict[str, list[dict]] = {}
    team_matches_away: dict[str, list[dict]] = {}

    for g in valid_games:
        ht = g["home_team"]
        at = g["away_team"]
        hg = g["home_score"]
        ag = g["away_score"]
        dt = g["date"]

        # Home perspective
        if hg > ag:
            res_h = "W"
        elif hg < ag:
            res_h = "L"
        else:
            res_h = "D"
        h_info = {
            "date": dt,
            "opponent": at,
            "venue": "H",
            "gf": hg,
            "ga": ag,
            "result": res_h,
            "score": f"{hg}-{ag}",
        }
        team_matches_overall.setdefault(ht, []).append(h_info)
        team_matches_home.setdefault(ht, []).append(h_info)

        # Away perspective
        if ag > hg:
            res_a = "W"
        elif ag < hg:
            res_a = "L"
        else:
            res_a = "D"
        a_info = {
            "date": dt,
            "opponent": ht,
            "venue": "A",
            "gf": ag,
            "ga": hg,
            "result": res_a,
            "score": f"{ag}-{hg}",
        }
        team_matches_overall.setdefault(at, []).append(a_info)
        team_matches_away.setdefault(at, []).append(a_info)

    def _build_split_table(matches_map: dict[str, list[dict]]) -> list[dict]:
        rows = []
        for team, matches in matches_map.items():
            recent = matches[-window:] if len(matches) >= window else matches
            p = len(recent)
            w = sum(1 for m in recent if m["result"] == "W")
            d = sum(1 for m in recent if m["result"] == "D")
            l = sum(1 for m in recent if m["result"] == "L")
            gf = sum(m["gf"] for m in recent)
            ga = sum(m["ga"] for m in recent)
            gd = gf - ga
            pts = w * 3 + d
            ppg = round(pts / p, 2) if p > 0 else 0.0
            form_seq = [m["result"] for m in recent]
            rows.append({
                "team": team,
                "P": p,
                "W": w,
                "D": d,
                "L": l,
                "GF": gf,
                "GA": ga,
                "GD": gd,
                "Pts": pts,
                "ppg": ppg,
                "form": form_seq,
                "form_string": "".join(form_seq),
                "form_details": recent,
            })

        rows.sort(key=lambda r: (-r["Pts"], -r["GD"], -r["GF"], -r["W"], r["team"]))
        for idx, r in enumerate(rows, start=1):
            r["rank"] = idx
            r["position"] = idx
            decorate_standings_entry(r, comp_name)
        return rows

    overall_table = _build_split_table(team_matches_overall)
    home_table = _build_split_table(team_matches_home)
    away_table = _build_split_table(team_matches_away)

    return {
        "competition": comp_name,
        "window": window,
        "overall": overall_table,
        "home": home_table,
        "away": away_table,
    }
