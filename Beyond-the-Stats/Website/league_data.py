"""Unified ``/api/league-data`` response builder.

Every competition returns the same top-level shape. Competition-specific
rules (MLS conferences, Liga MX tournaments, cup knockouts) are described in
``format`` and surfaced in ``predicted.groups`` / ``bracket`` / ``real.standings``.
"""
from __future__ import annotations

import concurrent.futures
import json
import os
import threading
import time
from datetime import date, datetime, timedelta, timezone

import config
from competition_rules import (
    build_structured_standings_groups,
    competition_format_spec,
    get_league_qualification_zones,
    normalize_team_key,
    resolve_competition_query,
    standings_layout_for,
    STANDINGS_LAYOUT_KNOCKOUT,
    STANDINGS_LAYOUT_LEAGUES_CUP,
    STANDINGS_LAYOUT_MLS,
)
from knockout import (
    _build_cup_knockout_payload,
    _build_knockout_framework,
    _enrich_league_data_cup_fields,
    _gather_competition_cup_matches,
)
from predictions import (
    _build_mls_winners_odds_bundle,
    _build_winner_probability_payload,
    _load_json_payload,
    _load_projected_competition_table,
    _load_upcoming_rows,
)
from team_utils import (
    decorate_standings_table,
    decorate_standings_entry,
    decorate_game_team_names,
    resolve_team_info,
)
from standings import (
    _build_fallback_standings,
    _compute_standings_from_history,
    _dedupe_standings_groups,
    _load_league_teams,
    _normalize_team_name,
    _real_tables,
    _real_tables_lock,
    _UEFA_COMPETITIONS,
    compute_league_form_table,
)


_MLS_EAST_TEAMS = {
    "Atlanta Utd", "CF Montreal", "Charlotte", "Chicago Fire",
    "Columbus Crew", "DC United", "FC Cincinnati", "Inter Miami",
    "Nashville SC", "New England Revolution", "New York City",
    "New York Red Bulls", "Orlando City", "Philadelphia Union", "Toronto FC",
}
_MLS_WEST_TEAMS = {
    "Austin FC", "Colorado Rapids", "FC Dallas", "Houston Dynamo",
    "Los Angeles Galaxy", "Los Angeles FC", "Minnesota United",
    "Portland Timbers", "Real Salt Lake", "San Diego FC",
    "San Jose Earthquakes", "Seattle Sounders", "Sporting Kansas City",
    "St. Louis City", "Vancouver Whitecaps",
}

# Process-local league-data cache (avoids disk JSON parse on hot path).
_LEAGUE_DATA_MEM: dict[str, tuple[float, dict]] = {}
_LEAGUE_DATA_MEM_LOCK = threading.Lock()
_LEAGUE_DATA_CSV_CACHE: dict[str, tuple[float, list[dict], object]] = {}
_LEAGUE_DATA_CSV_CACHE_LOCK = threading.Lock()
_LEAGUE_DATA_BUILD_LOCKS: dict[str, threading.Lock] = {}
_LEAGUE_DATA_BUILD_LOCKS_GUARD = threading.Lock()


def _slugify_competition(competition):
    out = (competition or "").strip().lower()
    out = out.replace("/", "_").replace(" ", "_").replace("-", "_")
    out = out.replace(".", "").replace(",", "").replace("'", "")
    while "__" in out:
        out = out.replace("__", "_")
    return out.strip("_") or "unknown"


def _league_data_cache_path(comp_name):
    slug = _slugify_competition(comp_name)
    return os.path.join(config.LEAGUE_DATA_DIR, f"{slug}.json")


def _league_data_ttl_seconds() -> float:
    return float(getattr(config, "CACHE_TTL_LONG", 600))


def _mem_get_league_data(comp_name: str) -> dict | None:
    now = time.time()
    with _LEAGUE_DATA_MEM_LOCK:
        entry = _LEAGUE_DATA_MEM.get(comp_name)
        if not entry:
            return None
        expires_at, payload = entry
        if now >= expires_at:
            _LEAGUE_DATA_MEM.pop(comp_name, None)
            return None
        return payload


def _mem_set_league_data(comp_name: str, payload: dict) -> None:
    expires_at = time.time() + _league_data_ttl_seconds()
    with _LEAGUE_DATA_MEM_LOCK:
        _LEAGUE_DATA_MEM[comp_name] = (expires_at, payload)


def _apply_real_table_patch(payload: dict, real_standings: dict) -> dict:
    """Return a copy of *payload* with only real-standings fields updated."""
    patched = dict(payload)
    real = dict(patched.get("real") or {})
    real["standings"] = real_standings
    patched["real"] = real
    if "real_table" in patched:
        patched["real_table"] = real_standings
    return patched


def patch_league_data_real_table(comp_name: str, real_standings: dict | None) -> None:
    """Update only the real standings inside an existing league-data cache entry.

    Predicted tables, position odds, and other pipeline-driven fields are left
    untouched so they continue to change only on scheduled refreshes.
    """
    if not isinstance(real_standings, dict) or not real_standings.get("groups"):
        return

    # In-memory cache
    with _LEAGUE_DATA_MEM_LOCK:
        entry = _LEAGUE_DATA_MEM.get(comp_name)
        if entry:
            expires_at, payload = entry
            if isinstance(payload, dict):
                _LEAGUE_DATA_MEM[comp_name] = (
                    expires_at,
                    _apply_real_table_patch(payload, real_standings),
                )

    # On-disk cache
    path = _league_data_cache_path(comp_name)
    if not os.path.exists(path):
        return
    try:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
        if not isinstance(payload, dict):
            return
        patched = _apply_real_table_patch(payload, real_standings)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(patched, handle, ensure_ascii=False, separators=(",", ":"), default=str)
        with _LEAGUE_DATA_MEM_LOCK:
            expires_at = time.time() + _league_data_ttl_seconds()
            _LEAGUE_DATA_MEM[comp_name] = (expires_at, patched)
    except Exception:
        pass


def _build_lock_for(comp_name: str) -> threading.Lock:
    with _LEAGUE_DATA_BUILD_LOCKS_GUARD:
        lock = _LEAGUE_DATA_BUILD_LOCKS.get(comp_name)
        if lock is None:
            lock = threading.Lock()
            _LEAGUE_DATA_BUILD_LOCKS[comp_name] = lock
        return lock


def _ensure_cached_league_teams_section(comp_name: str, payload: dict) -> dict:
    """Older LeagueData caches predate ``teams``; attach it without a full rebuild."""
    if not isinstance(payload, dict):
        return payload
    teams = payload.get("teams")
    if isinstance(teams, dict) and teams.get("by_id"):
        return payload
    try:
        return _attach_league_teams_section(payload, comp_name)
    except Exception:
        payload["teams"] = {"count": 0, "by_id": {}, "by_name": {}, "list": []}
        return payload


def _load_league_data_from_cache(comp_name):
    if config.is_one_off_competition(comp_name):
        return None  # one-off competitions are never cached (always current upcoming list)
    mem = _mem_get_league_data(comp_name)
    if mem is not None:
        if _league_data_cache_is_stale_zeroed(comp_name, mem):
            with _LEAGUE_DATA_MEM_LOCK:
                _LEAGUE_DATA_MEM.pop(comp_name, None)
        else:
            return _ensure_cached_league_teams_section(comp_name, mem)

    path = _league_data_cache_path(comp_name)
    if os.path.exists(path):
        try:
            age = datetime.now(timezone.utc).timestamp() - os.path.getmtime(path)
            # Short TTL so preseason roster / PATH B fixes show up quickly.
            if age > _league_data_ttl_seconds():
                return None
            with open(path, "r", encoding="utf-8") as f:
                payload = json.load(f)
            if _mls_league_data_cache_missing_cup(comp_name, payload):
                return None
            if _league_data_cache_is_stale_zeroed(comp_name, payload):
                return None
            if isinstance(payload, dict):
                payload = _ensure_cached_league_teams_section(comp_name, payload)
                _mem_set_league_data(comp_name, payload)
            return payload
        except Exception:
            pass
    return None


def _league_data_cache_is_stale_zeroed(comp_name: str, payload: dict) -> bool:
    """True when cached predicted rows are all zeros (sticky empty projections).

    All-zero LeagueData caches must not stick across pipeline rebuilds. Treat
    them as a miss whenever every ``sim_runs`` value is <= 0 so the next request
    rebuilds from CSV / PATH B output as soon as real projections land.
    """
    if not isinstance(payload, dict):
        return True
    table = ((payload.get("predicted") or {}).get("table")) or []
    if not table:
        return False
    try:
        return all(float(r.get("sim_runs") or 0) <= 0 for r in table)
    except Exception:
        return True


def _mls_league_data_cache_missing_cup(comp_name: str, payload: dict) -> bool:
    """Rebuild MLS cache entries that omit Cup bracket / winner odds."""
    if not str(comp_name or "").startswith("United States/MLS"):
        return False
    if not isinstance(payload, dict):
        return True
    winners = payload.get("mls_winners_odds") or {}
    cup_odds = winners.get("mls_cup") if isinstance(winners, dict) else None
    has_cup_odds = isinstance(cup_odds, dict) and bool(
        cup_odds.get("winner_probabilities") or cup_odds.get("winners_odds") or cup_odds.get("champion")
    )
    has_playoff_odds = bool(
        payload.get("make_playoffs_probabilities")
        or payload.get("round_reach_probabilities")
        or (isinstance(cup_odds, dict) and (
            cup_odds.get("make_playoffs_probabilities")
            or cup_odds.get("round_reach_probabilities")
        ))
    )
    projected = ((payload.get("bracket") or {}).get("projected") or {})
    has_real_bracket = isinstance(projected, dict) and any(
        key in projected
        for key in ("mls_cup", "wildcard", "round_one", "eastern_seeds", "mls_cup_winner_probabilities")
    )
    bracket_path = getattr(config, "MLS_PROJECTED_BRACKET_FILE", "")
    if bracket_path and os.path.exists(bracket_path):
        # Force rebuild when Cup winner odds exist in the file but playoff-round
        # odds were never written into the LeagueData cache.
        try:
            with open(bracket_path, "r", encoding="utf-8") as fh:
                bracket_file = json.load(fh)
        except Exception:
            bracket_file = {}
        file_has_playoff_odds = isinstance(bracket_file, dict) and bool(
            bracket_file.get("make_playoffs_probabilities")
            or bracket_file.get("round_reach_probabilities")
            or bracket_file.get("mls_cup_winner_probabilities")
        )
        if file_has_playoff_odds and not (has_cup_odds and has_real_bracket and has_playoff_odds):
            return True
        return not (has_cup_odds and has_real_bracket)
    # Even without the pipeline file, keep a stable mls_cup slot in winners_odds.
    return "mls_cup" not in (winners or {})


def _write_league_data_cache(comp_name, payload):
    if config.is_one_off_competition(comp_name):
        return  # no tables / projection snapshots for friendlies
    path = _league_data_cache_path(comp_name)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        # Compact JSON — faster write/read than pretty-printed caches.
        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, separators=(",", ":"), default=str)
        if isinstance(payload, dict):
            _mem_set_league_data(comp_name, payload)
    except Exception:
        pass

    # Automatically snapshot into SQLite for weekly/refresh comparisons
    try:
        if isinstance(payload, dict) and payload.get("ok"):
            from shared.sqlite_store import save_league_projection_snapshot
            season = str((payload.get("format") or {}).get("season") or "2026-27")
            winners = payload.get("winners_odds") or payload.get("predicted", {}).get("winners_odds") or []
            ptable = payload.get("predicted_table") or payload.get("predicted", {}).get("table") or []
            if winners or ptable:
                save_league_projection_snapshot(
                    competition=comp_name,
                    season=season,
                    winner_odds=winners,
                    table_rows=ptable,
                )
    except Exception:
        pass


MLS_PREDICTED_GROUP_NAMES = (
    ("Supporters Shield", "United States/MLS - Supporters Shield Table"),
    ("Eastern Conference", "United States/MLS - Eastern Conference"),
    ("Western Conference", "United States/MLS - Western Conference"),
)


def _build_position_odds(comp_table: list[dict]) -> dict:
    simple: dict[str, list] = {}
    detailed: list[dict] = []
    for row in comp_table:
        team = str(row.get("team", "")).strip()
        raw = row.get("position_odds")
        if not team or not raw or not isinstance(raw, dict):
            continue
        entry = {"team": team, "odds": {}}
        for pos_str, pct in raw.items():
            pct_f = float(pct) if pct is not None else 0.0
            entry["odds"][str(pos_str)] = pct_f
            simple.setdefault(str(pos_str), []).append({"team": team, "pct": pct_f})
        detailed.append(entry)
    for pos_rows in simple.values():
        pos_rows.sort(key=lambda item: item["pct"], reverse=True)
    simple = dict(
        sorted(simple.items(), key=lambda kv: int(kv[0]) if kv[0].isdigit() else 999)
    )
    return {
        "simple": simple,
        "detailed": detailed,
        "detailed_same_as_simple": _position_odds_views_equivalent(simple, detailed),
    }


def _position_odds_views_equivalent(simple: dict, detailed: list[dict]) -> bool:
    if not simple and not detailed:
        return True
    if not simple or not detailed:
        return False
    rebuilt: dict[str, list] = {}
    for entry in detailed:
        team = entry.get("team")
        odds = entry.get("odds") or {}
        if not team:
            continue
        for pos, pct in odds.items():
            rebuilt.setdefault(str(pos), []).append({"team": team, "pct": float(pct)})
    for pos_rows in rebuilt.values():
        pos_rows.sort(key=lambda item: item["pct"], reverse=True)
    return rebuilt == simple


def _rows_to_group_entries(rows: list[dict]) -> list[dict]:
    entries = []
    for row in rows:
        team = str(row.get("team", "")).strip()
        if not team:
            continue
        pos = row.get("position") or row.get("rank") or 0
        entries.append({
            "team": team,
            "rank": pos,
            "position": pos,
            "P": row.get("P", 0),
            "W": row.get("W", 0),
            "D": row.get("D", 0),
            "L": row.get("L", 0),
            "GF": row.get("GF", 0),
            "GA": row.get("GA", 0),
            "GD": row.get("GD", 0),
            "Pts": row.get("Pts", 0),
        })
    entries.sort(key=lambda item: item.get("rank") or item.get("position") or 999)
    return entries


def _load_mls_predicted_groups() -> list[dict]:
    groups = []
    for group_name, comp_key in MLS_PREDICTED_GROUP_NAMES:
        rows = _load_projected_competition_table(comp_key)
        if rows:
            groups.append({"name": group_name, "entries": _rows_to_group_entries(rows)})
    return groups


def _load_predicted_groups(
    comp_name: str,
    comp_table: list[dict],
    real_standings: dict | None = None,
) -> list[dict] | None:
    base_comp, mls_view = resolve_competition_query(comp_name)
    layout = standings_layout_for(comp_name)

    def _real():
        if real_standings is not None:
            return real_standings
        return _load_real_standings(comp_name)

    if layout == STANDINGS_LAYOUT_MLS:
        if mls_view:
            view_map = {
                "east": "Eastern Conference",
                "west": "Western Conference",
                "shield": "Supporters Shield",
            }
            label = view_map.get(mls_view)
            if label and comp_table:
                return [{"name": label, "entries": _rows_to_group_entries(comp_table)}]
            real = _real()
            if real and real.get("groups"):
                target = label
                if target:
                    filtered = [g for g in real["groups"] if g.get("name") == target]
                    if filtered:
                        return filtered
            return None
        groups = _load_mls_predicted_groups()
        if groups:
            return groups
        real = _real()
        if real and real.get("groups"):
            return real["groups"]
        league_teams = _load_league_teams()
        roster = league_teams.get(base_comp) or league_teams.get(comp_name)
        if roster:
            return build_structured_standings_groups(comp_name, roster)
        return None

    fmt = competition_format_spec(comp_name)

    # Leagues Cup 2026: split projected rows into MLS vs Liga MX tables.
    if standings_layout_for(comp_name) == STANDINGS_LAYOUT_LEAGUES_CUP and comp_table:
        from competition_rules import (
            LEAGUES_CUP_TABLE_LIGA_MX,
            LEAGUES_CUP_TABLE_MLS,
            leagues_cup_table_side,
        )
        buckets = {
            LEAGUES_CUP_TABLE_MLS: [],
            LEAGUES_CUP_TABLE_LIGA_MX: [],
        }
        for row in _rows_to_group_entries(comp_table):
            side = leagues_cup_table_side(str(row.get("team", "")).strip())
            if side in buckets:
                buckets[side].append(row)
        for entries in buckets.values():
            entries.sort(key=lambda e: e.get("rank") or e.get("position") or 999)
            for idx, entry in enumerate(entries, start=1):
                entry["rank"] = idx
                entry["position"] = idx
        return [
            {"name": LEAGUES_CUP_TABLE_MLS, "entries": buckets[LEAGUES_CUP_TABLE_MLS]},
            {"name": LEAGUES_CUP_TABLE_LIGA_MX, "entries": buckets[LEAGUES_CUP_TABLE_LIGA_MX]},
        ]

    # For cup competitions with group stages (like World Cup), try ESPN standings first
    if fmt and fmt.get("format") == "group_stage_then_knockout" and comp_table:
        from standings import _get_or_fetch_standings
        espn_standings = _get_or_fetch_standings(comp_name, computed=False)
        if espn_standings and isinstance(espn_standings.get("groups"), list) and len(espn_standings["groups"]) > 1:
            team_map = {}
            for grp in espn_standings["groups"]:
                for entry in grp.get("entries", []):
                    team_map[str(entry.get("team", "")).strip()] = grp.get("name", "Overall")
            if team_map:
                groups_dict = {}
                for row in _rows_to_group_entries(comp_table):
                    t = str(row.get("team", "")).strip()
                    gname = team_map.get(t, "Overall")
                    groups_dict.setdefault(gname, {"name": gname, "entries": []})["entries"].append(row)
                if groups_dict:
                    result = list(groups_dict.values())
                    for g in result:
                        g["entries"].sort(key=lambda e: e.get("rank") or e.get("position") or 999)
                    return result

    # Fallback: infer groups from actual fixture matchups (who plays whom).
    if fmt and fmt.get("format") == "group_stage_then_knockout" and comp_table:
        groups = _infer_groups_from_fixtures(comp_name, comp_table)
        if groups:
            return groups

    real = _real()
    if real and isinstance(real.get("groups"), list) and real["groups"]:
        if comp_table:
            group_name = str(real["groups"][0].get("name") or "Overall")
            return [{"name": group_name, "entries": _rows_to_group_entries(comp_table)}]
        return real["groups"]

    if comp_table:
        return [{"name": "Overall", "entries": _rows_to_group_entries(comp_table)}]

    league_teams = _load_league_teams()
    roster = league_teams.get(comp_name) or league_teams.get(base_comp)
    if roster:
        return build_structured_standings_groups(comp_name, roster)
    return None


def _standings_entry_fresh(entry: dict | None) -> bool:
    if not isinstance(entry, dict) or not entry.get("groups"):
        return False
    updated = entry.get("updated_at", "")
    if not updated:
        return True  # Persisted tables without timestamp are still usable.
    from standings import table_age_seconds

    age = table_age_seconds(updated)
    if age is None:
        return False  # unparseable timestamp: recompute rather than trust it
    return age < float(getattr(config, "REAL_TABLES_CACHE_TTL", 300))


def _load_real_standings(comp_name: str) -> dict | None:
    """Active-season real table, or a zeroed current roster in preseason.

    Prior-season history is excluded via ``filter_games_to_active_season``.
    When the active window has no games yet (typical Jul–mid-Aug), return the
    roster placeholder instead of a stale end-of-season table.

    Deduping / roster alignment happen inside standings helpers so real tables
    share the same football-data canonical team set as predicted tables.
    """
    with _real_tables_lock:
        cached = _real_tables.get(comp_name)
    if _standings_entry_fresh(cached):
        return cached

    result = _compute_standings_from_history(comp_name)
    if result and result.get("groups"):
        return result
    fallback = _build_fallback_standings(comp_name)
    if fallback:
        # Cache fallbacks so predicted-groups + payload build share one compute.
        if "updated_at" not in fallback:
            fallback = dict(fallback)
            fallback["updated_at"] = datetime.now().isoformat()
        with _real_tables_lock:
            _real_tables[comp_name] = fallback
        return fallback
    return None


def _infer_groups_from_fixtures(comp_name: str, comp_table: list[dict]) -> list[dict] | None:
    """Infer groups from the actual fixture matchups for group-stage cups.

    For competitions like Leagues Cup, each team plays 3 group-stage games.
    By building a graph from the fixtures (edges = matchups), connected
    components directly correspond to groups.
    """
    import csv

    base, _view = resolve_competition_query(comp_name)
    candidates = {comp_name, base}
    csv_path = config.CUP_UPCOMING_FILE
    if not os.path.exists(csv_path):
        return None
    try:
        with open(csv_path, "r", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            fixtures = [r for r in reader if str(r.get("competition", "")).strip() in candidates]
    except Exception:
        return None
    if not fixtures:
        return None

    adj = {}
    for r in fixtures:
        h = str(r.get("home_team", "")).strip().lower()
        a = str(r.get("away_team", "")).strip().lower()
        if h and a:
            adj.setdefault(h, []).append(a)
            adj.setdefault(a, []).append(h)

    visited = set()
    groups_raw = []
    for team in adj:
        if team in visited:
            continue
        stack = [team]
        group = []
        while stack:
            t = stack.pop()
            if t in visited:
                continue
            visited.add(t)
            group.append(t)
            for neighbor in adj.get(t, []):
                if neighbor not in visited:
                    stack.append(neighbor)
        if group:
            groups_raw.append(sorted(group))

    if len(groups_raw) < 2:
        return None

    table_by_team = {}
    table_lower = {}
    for row in comp_table:
        t = str(row.get("team", "")).strip()
        if t:
            table_by_team[t] = row
            table_lower[t.lower()] = row

    labels = "ABCDEFGHIJKL"
    result = []
    for idx, grp_teams in enumerate(groups_raw):
        label = f"Group {labels[idx]}" if idx < len(labels) else f"Group {idx + 1}"
        entries = []
        for lt in grp_teams:
            row = table_by_team.get(lt, table_lower.get(lt))
            if row:
                entries.append(row)
        entries.sort(key=lambda e: e.get("rank") or e.get("position") or 999)
        result.append({"name": label, "entries": entries})

    return result if result else None


def _load_cached_upcoming_rows(csv_path, competition_filter=None):
    cache_key = f"{csv_path}|{','.join(sorted(competition_filter or []))}"
    try:
        mtime = os.path.getmtime(csv_path)
    except Exception:
        mtime = 0
    with _LEAGUE_DATA_CSV_CACHE_LOCK:
        entry = _LEAGUE_DATA_CSV_CACHE.get(cache_key)
        if entry:
            ts, rows, cached_mtime = entry
            if cached_mtime == mtime and time.time() - ts < 120:
                return rows
    try:
        rows, _, _ = _load_upcoming_rows(
            csv_path,
            date_range="all",
            fixtures_only=True,
            competition_filter=competition_filter,
        )
    except Exception:
        rows = []
    with _LEAGUE_DATA_CSV_CACHE_LOCK:
        _LEAGUE_DATA_CSV_CACHE[cache_key] = (time.time(), rows, mtime)
    return rows


def _load_fixtures(comp_name: str) -> list[dict]:
    base_comp, _view = resolve_competition_query(comp_name)
    fixture_comps = {comp_name, base_comp}
    if base_comp == "United States/MLS":
        fixture_comps.add("United States/MLS")
    if base_comp == config.LIGA_MX_COMPETITION:
        fixture_comps.add(config.LIGA_MX_COMPETITION)

    # Cups: prefer the cup predictions CSV (fixtures_only + filter) and skip
    # scanning league CSVs first — same speedup league-data got in PR #179.
    try:
        from competition_rules import is_cup_competition

        is_cup = is_cup_competition(comp_name) or is_cup_competition(base_comp)
    except Exception:
        is_cup = False

    if is_cup:
        csv_paths = (
            config.CUP_UPCOMING_FILE,
            config.GLOBAL_UPCOMING_FILE,
            config.MLS_UPCOMING_FILE,
            config.EXTRA_UPCOMING_FILE,
        )
    else:
        csv_paths = (
            config.GLOBAL_UPCOMING_FILE,
            config.MLS_UPCOMING_FILE,
            config.EXTRA_UPCOMING_FILE,
            config.CUP_UPCOMING_FILE,
        )

    comp_filter = list(fixture_comps)
    # Cup path: try the cup CSV alone first so we avoid 3 extra pandas scans.
    if is_cup:
        cup_rows = _load_cached_upcoming_rows(
            config.CUP_UPCOMING_FILE, competition_filter=comp_filter
        )
        if cup_rows:
            return cup_rows

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(csv_paths)) as pool:
        all_rows = list(pool.map(
            lambda p: _load_cached_upcoming_rows(p, competition_filter=comp_filter),
            csv_paths,
        ))

    for rows in all_rows:
        if rows:
            return rows
    return []


def _generate_mls_playoff_bracket():
    """Generate MLS playoff bracket from current projected conference positions.

    First round is 1v8, 2v7, 3v6, 4v5 per conference (static format).
    Later rounds use TBD placeholders. Topology (feeds_to) is included.
    """
    east_rows = _load_projected_competition_table("United States/MLS - Eastern Conference")
    west_rows = _load_projected_competition_table("United States/MLS - Western Conference")
    east_rows = [r for r in (east_rows or []) if r.get("team")]
    west_rows = [r for r in (west_rows or []) if r.get("team")]
    east_rows.sort(key=lambda r: int(r.get("position", 999)))
    west_rows.sort(key=lambda r: int(r.get("position", 999)))

    first_round = []
    for conf_name, conf_rows, offset in [
        ("East", east_rows, 0),
        ("West", west_rows, 4),
    ]:
        if len(conf_rows) < 8:
            continue
        pairings = [(0, 7), (1, 6), (2, 5), (3, 4)]
        for slot_idx, (hi, lo) in enumerate(pairings):
            home = conf_rows[hi].get("team", "")
            away = conf_rows[lo].get("team", "")
            if home and away:
                first_round.append({
                    "slot": offset + slot_idx + 1,
                    "home_team": home,
                    "away_team": away,
                    "home_seed": hi + 1,
                    "away_seed": lo + 1,
                    "conference": conf_name,
                })

    if not first_round:
        return {"knockout_rounds": []}

    rounds = [
        {
            "name": "First Round",
            "order": 1,
            "matches_count": len(first_round),
            "matchups": [
                {"slot": i + 1, "feeds_to": {
                    "round": "Conference Semifinals",
                    "slot": ((i) // 2) + 1,
                }}
                for i in range(len(first_round))
            ],
        },
        {
            "name": "Conference Semifinals",
            "order": 2,
            "matches_count": len(first_round) // 2,
            "matchups": [
                {"slot": i + 1, "feeds_to": {
                    "round": "Conference Finals",
                    "slot": (i // 2) + 1,
                }}
                for i in range(len(first_round) // 2)
            ],
        },
        {
            "name": "Conference Finals",
            "order": 3,
            "matches_count": 2,
            "matchups": [
                {"slot": 1, "feeds_to": {"round": "MLS Cup", "slot": 1}},
                {"slot": 2, "feeds_to": {"round": "MLS Cup", "slot": 1}},
            ],
        },
        {"name": "MLS Cup", "order": 4, "matches_count": 1},
    ]

    return {
        "rounds": [
            {"name": "First Round", "matches": first_round},
            {"name": "Conference Semifinals", "matches": [
                {"slot": i + 1, "home_team": "TBD", "away_team": "TBD"}
                for i in range(len(first_round) // 2)
            ]},
            {"name": "Conference Finals", "matches": [
                {"slot": 1, "home_team": "TBD", "away_team": "TBD"},
                {"slot": 2, "home_team": "TBD", "away_team": "TBD"},
            ]},
            {"name": "MLS Cup", "matches": [
                {"slot": 1, "home_team": "TBD", "away_team": "TBD"},
            ]},
        ],
        "knockout_rounds": rounds,
    }


def _load_mls_projected_bracket() -> dict | None:
    """Load the pipeline MLS Cup / playoff bracket JSON when present."""
    data = _load_json_payload(config.MLS_PROJECTED_BRACKET_FILE)
    return data if isinstance(data, dict) and data else None


def _mls_bracket_has_playoff_structure(bracket: dict | None) -> bool:
    if not isinstance(bracket, dict):
        return False
    return any(
        key in bracket
        for key in ("mls_cup", "wildcard", "round_one", "eastern_seeds", "mls_cup_winner_probabilities")
    )


def _build_bracket_section(comp_name: str) -> dict:
    bracket = {
        "projected": None,
        "knockout": None,
        "odds_knockout": None,
        "real_knockout": None,
        "knockout_rounds": None,
    }
    base_comp, _view = resolve_competition_query(comp_name)

    if base_comp == "United States/MLS" or comp_name.startswith("United States/MLS"):
        # Prefer the full simulated playoff bracket from Project_League_Table.
        projected = _load_mls_projected_bracket()
        stub = _generate_mls_playoff_bracket()
        if _mls_bracket_has_playoff_structure(projected):
            bracket["projected"] = projected
            # Keep round topology for clients that only understand knockout_rounds.
            bracket["knockout_rounds"] = stub.get("knockout_rounds")
        elif stub.get("rounds"):
            bracket["projected"] = stub
            bracket["knockout_rounds"] = stub.get("knockout_rounds")
        return bracket

    cup_fmt = config._CUP_FORMATS.get(base_comp) or config._CUP_FORMATS.get(comp_name)
    is_cup = bool(cup_fmt) or base_comp in _UEFA_COMPETITIONS or comp_name in _UEFA_COMPETITIONS
    if not is_cup:
        return bracket

    ko_framework = _build_knockout_framework(base_comp) or _build_knockout_framework(comp_name)
    if ko_framework:
        bracket["knockout_rounds"] = ko_framework

    projected_brackets = _load_json_payload(config.CUP_PROJECTED_BRACKET_FILE)
    if isinstance(projected_brackets, dict):
        comps = projected_brackets.get("competitions", projected_brackets)
        if isinstance(comps, dict):
            entry = comps.get(comp_name) or comps.get(base_comp)
            if entry:
                bracket["projected"] = entry

    matches = _gather_competition_cup_matches(comp_name)
    if matches:
        knockout, odds_knockout, real_knockout = _build_cup_knockout_payload(matches, comp_name)
        bracket["knockout"] = knockout
        bracket["odds_knockout"] = odds_knockout
        bracket["real_knockout"] = real_knockout
    return bracket


def _roster_predicted_table(comp_name: str) -> tuple[list[dict], list[dict]]:
    """Zeroed preseason table from the best available current roster.

    Prefers ``current_season_teams.json`` (updated for the active season) over
    the broader ``league_teams.json`` historical roster when available.
    """
    base_comp, _ = resolve_competition_query(comp_name)
    roster = None
    # Prefer current-season roster when present (preseason 26-27 lists, etc.)
    try:
        if os.path.exists(config.CURRENT_SEASON_TEAMS_FILE):
            with open(config.CURRENT_SEASON_TEAMS_FILE, "r", encoding="utf-8") as fh:
                current = json.load(fh)
            if isinstance(current, dict):
                roster = current.get(comp_name) or current.get(base_comp)
    except Exception:
        roster = None
    if not roster:
        league_teams = _load_league_teams()
        roster = league_teams.get(comp_name) or league_teams.get(base_comp)
    if not roster:
        return [], []
    # Map ESPN long names → football-data canonicals and drop blanks/dupes.
    seen = set()
    canonical_roster = []
    for team in roster:
        canon = _normalize_team_name(str(team).strip(), base_comp)
        if not canon:
            continue
        key = canon.lower()
        if key in seen:
            continue
        seen.add(key)
        canonical_roster.append(canon)
    if not canonical_roster:
        return [], []
    predicted_table = []
    winners_odds = []
    for pos, team in enumerate(sorted(canonical_roster), start=1):
        predicted_table.append({
            "position": pos,
            "team": team,
            "P": 0, "W": 0, "D": 0, "L": 0,
            "GF": 0, "GA": 0, "GD": 0, "Pts": 0,
            "PlayedReal": 0, "PlayedPred": 0,
            "win_league_pct": 0.0, "top4_pct": 0.0, "bottom3_pct": 0.0,
            "most_likely_position": 0, "most_likely_position_pct": 0.0,
            "position_odds": {},
            "sim_runs": 0,
        })
        winners_odds.append({
            "team": team,
            "win_league_pct": 0.0,
            "top4_pct": 0.0,
            "bottom3_pct": 0.0,
            "most_likely_position": 0,
            "most_likely_position_pct": 0.0,
        })
    return predicted_table, winners_odds


def _mls_match_entry(home, away, winner=None, label="", stage="", extras=None):
    home_t = str(home or "").strip()
    away_t = str(away or "").strip()
    win = str(winner or "").strip()
    if win.lower().startswith("seed ") or win.lower() in {"tbd", "draw", "tie", ""}:
        win = "NONE"
    if home_t.lower().startswith("seed ") or home_t.lower() in {"tbd", ""}:
        home_t = home_t or "TBD"
    if away_t.lower().startswith("seed ") or away_t.lower() in {"tbd", ""}:
        away_t = away_t or "TBD"
    predicted = "NONE"
    if win == home_t and home_t and home_t.upper() != "NONE":
        predicted = "H"
    elif win == away_t and away_t and away_t.upper() != "NONE":
        predicted = "A"
    entry = {
        "label": label,
        "stage": stage,
        "home_team": home_t,
        "away_team": away_t,
        "winner": win if win else "NONE",
        "predicted_result": predicted,
        "status": "Projected",
        "prob_home": None,
        "prob_draw": 0.0,
        "prob_away": None,
    }
    if isinstance(extras, dict):
        entry.update(extras)
    return entry


def _mls_bracket_to_cup_knockout(projected: dict) -> dict:
    """Normalize MLS playoff JSON into cup-style knockout / odds / real maps."""
    if not isinstance(projected, dict):
        return {}

    knockout = {}
    odds_knockout = {}

    # Wildcard
    wc = projected.get("wildcard") or {}
    wc_list = []
    for conf in ("east", "west"):
        m = wc.get(conf) or {}
        if not m:
            continue
        wc_list.append(_mls_match_entry(
            m.get("home_team"), m.get("away_team"), m.get("winner"),
            label=f"Wildcard {conf.title()}", stage="wildcard",
            extras={"conference": conf},
        ))
    if wc_list:
        knockout["wildcard"] = wc_list
        odds_knockout["wildcard"] = [dict(x, odds_weighted=True) for x in wc_list]

    # Round One (Bo3 payloads)
    r1 = projected.get("round_one") or {}
    r1_list = []
    for conf in ("east", "west"):
        conf_block = r1.get(conf) or {}
        for slot, series in sorted(conf_block.items()):
            if not isinstance(series, dict):
                continue
            home = series.get("high_seed_team") or series.get("home_team")
            away = series.get("low_seed_team") or series.get("away_team")
            r1_list.append(_mls_match_entry(
                home, away, series.get("winner"),
                label=f"Round One {conf.title()} {slot}",
                stage="round_one",
                extras={"conference": conf, "series": series.get("games")},
            ))
    if r1_list:
        knockout["round_one"] = r1_list
        odds_knockout["round_one"] = [dict(x, odds_weighted=True) for x in r1_list]

    for stage_key, src_key in (
        ("conference_semifinals", "conference_semifinals"),
        ("conference_finals", "conference_finals"),
    ):
        block = projected.get(src_key) or {}
        rows = []
        for conf in ("east", "west"):
            conf_val = block.get(conf)
            matches = conf_val if isinstance(conf_val, list) else ([conf_val] if isinstance(conf_val, dict) else [])
            for idx, m in enumerate(matches, start=1):
                if not isinstance(m, dict):
                    continue
                rows.append(_mls_match_entry(
                    m.get("home_team"), m.get("away_team"), m.get("winner"),
                    label=f"{stage_key.replace('_', ' ').title()} {conf.title()} {idx}",
                    stage=stage_key,
                    extras={"conference": conf},
                ))
        if rows:
            knockout[stage_key] = rows
            odds_knockout[stage_key] = [dict(x, odds_weighted=True) for x in rows]

    cup = projected.get("mls_cup") or {}
    if cup:
        cup_row = _mls_match_entry(
            cup.get("home_team"), cup.get("away_team"), cup.get("winner"),
            label="MLS Cup", stage="mls_cup",
        )
        knockout["mls_cup"] = [cup_row]
        odds_knockout["mls_cup"] = [dict(cup_row, odds_weighted=True)]

    # Real bracket: same topology, winners cleared until live results land.
    real_knockout = {}
    for stage, matches in knockout.items():
        real_knockout[stage] = [
            {**dict(m), "winner": None, "predicted_result": "NONE", "status": "pre", "from_live": False}
            for m in matches
        ]

    stages = list(knockout.keys())
    return {
        "format_style": "knockout",
        "no_draws": True,
        "knockout": knockout,
        "odds_knockout": odds_knockout,
        "real_knockout": real_knockout,
        "position_stages": ["Winner", "Final", "SF", "QF", "Playoff"],
        "round_reach_probabilities": projected.get("round_reach_probabilities") or {},
        "elimination_round_probabilities": projected.get("elimination_round_probabilities") or {},
        "winner_probabilities": projected.get("mls_cup_winner_probabilities") or {},
        "simulations_run": projected.get("simulations_run"),
        "stages": stages,
    }


NWSL_COMPETITION = "United States/NWSL"
_NWSL_STAGE_LABELS = {"quarterfinals": "Quarterfinal", "semifinals": "Semifinal", "final": "NWSL Championship"}


def _load_nwsl_projected_bracket() -> dict | None:
    """Pipeline NWSL playoff projection (pipelines/womens Project_League_Table)."""
    data = _load_json_payload(getattr(config, "NWSL_PROJECTED_BRACKET_FILE", ""))
    return data if isinstance(data, dict) and data.get("seeds") else None


def _nwsl_bracket_to_cup_knockout(projected: dict) -> dict:
    """NWSL playoff JSON -> cup-style knockout / odds / real maps (same shape as MLS)."""
    knockout: dict = {}
    real_knockout: dict = {}
    for stage in ("quarterfinals", "semifinals", "final"):
        games = projected.get(stage)
        games = [games] if isinstance(games, dict) else (games or [])
        rows, real_rows = [], []
        for g in games:
            if not isinstance(g, dict):
                continue
            p_home = g.get("prob_home_advances")
            entry = _mls_match_entry(
                g.get("home_team"), g.get("away_team"), g.get("winner"),
                label=f"{_NWSL_STAGE_LABELS[stage]} {g.get('label', '')}".strip() if stage != "final"
                else _NWSL_STAGE_LABELS[stage],
                stage=stage,
                extras={
                    "home_seed": g.get("home_seed"), "away_seed": g.get("away_seed"),
                    "played": bool(g.get("played")), "score": g.get("score"),
                    "match_id": g.get("match_id"), "date": g.get("date"), "time": g.get("time"),
                    "kickoff_utc": g.get("kickoff_utc"),
                },
            )
            if g.get("played"):
                entry["status"] = "FT"
                entry["prob_home"] = 100.0 if g.get("winner") == g.get("home_team") else 0.0
                entry["prob_away"] = 100.0 - entry["prob_home"]
            elif p_home is not None:
                entry["status"] = "Scheduled" if g.get("scheduled") else "Projected"
                entry["prob_home"] = p_home
                entry["prob_away"] = round(100.0 - float(p_home), 1)
            rows.append(entry)
            real = dict(entry)
            if not g.get("played"):
                real.update({"winner": None, "predicted_result": "NONE",
                             "status": "Scheduled" if g.get("scheduled") else "pre"})
            real["from_live"] = bool(g.get("played"))
            real_rows.append(real)
        if rows:
            knockout[stage] = rows
            real_knockout[stage] = real_rows
    return {
        "format_style": "knockout",
        "no_draws": True,
        "knockout": knockout,
        "odds_knockout": {k: [dict(x, odds_weighted=True) for x in v] for k, v in knockout.items()},
        "real_knockout": real_knockout,
        "position_stages": ["Winner", "Final", "SF", "QF", "Playoff"],
        "stages": list(knockout.keys()),
    }


def _enrich_nwsl_payload(comp: str, payload: dict) -> dict:
    """Attach the NWSL playoff bracket (seeded from the regular season) and
    Championship odds beside the NWSL Shield table odds."""
    base_comp, _view = resolve_competition_query(comp)
    if base_comp != NWSL_COMPETITION:
        return payload
    projected = _load_nwsl_projected_bracket()
    if not projected:
        return payload
    cup_ko = _nwsl_bracket_to_cup_knockout(projected)
    bracket_section = payload.get("bracket") if isinstance(payload.get("bracket"), dict) else {}
    bracket_section.update({
        "projected": projected,
        "knockout": cup_ko.get("knockout"),
        "odds_knockout": cup_ko.get("odds_knockout"),
        "real_knockout": cup_ko.get("real_knockout"),
        "knockout_rounds": [
            {"name": _NWSL_STAGE_LABELS[s], "stage": s, "order": i + 1,
             "matches_count": len(cup_ko["knockout"].get(s, []))}
            for i, s in enumerate(cup_ko.get("stages") or [])
        ],
    })
    payload["bracket"] = bracket_section
    predicted = payload.setdefault("predicted", {})
    for key in ("knockout", "odds_knockout", "real_knockout"):
        payload[key] = cup_ko.get(key)
        predicted[key] = cup_ko.get(key)
    payload["round_reach_probabilities"] = projected.get("round_reach_probabilities") or {}
    payload["elimination_round_odds"] = projected.get("elimination_round_probabilities") or {}
    predicted["round_reach_probabilities"] = payload["round_reach_probabilities"]
    predicted["elimination_round_odds"] = payload["elimination_round_odds"]

    champ_probs = projected.get("championship_winner_probabilities") or {}
    championship = {
        "winner_probabilities": champ_probs,
        "winners_odds": [{"team": t, "win_pct": p} for t, p in champ_probs.items()],
        "champion": projected.get("champion"),
        "status": projected.get("status"),
        "simulations_run": projected.get("simulations_run"),
    }
    shield = {
        "winners_odds": payload.get("winners_odds"),
        "winner_probabilities": (payload.get("predicted") or {}).get("winner", {}).get("probabilities"),
    }
    payload["nwsl_winners_odds"] = {"nwsl_shield": shield, "nwsl_championship": championship}
    predicted["nwsl_winner_views"] = payload["nwsl_winners_odds"]
    payload["nwsl_playoffs"] = {
        "status": projected.get("status"),
        "champion": projected.get("champion"),
        "seeds": projected.get("seeds"),
        "regular_season_complete": projected.get("regular_season_complete"),
        "generated_at_utc": projected.get("generated_at_utc"),
    }
    payload.setdefault("format", {}).setdefault("extensions", {})["nwsl_winner_views"] = list(payload["nwsl_winners_odds"])
    return payload


def _enrich_tiered_nations_league_payload(comp: str, payload: dict) -> dict:
    """CONCACAF / UEFA Nations League: tiers, two-legged knockout ties, fixtures.

    Real/predicted groups are already per ESPN group (``standings``); this adds
    ``tiers`` (League A/B/C -> groups), ``knockout_ties`` (quarterfinals,
    Gold Cup play-ins, ... with legs and aggregate), cup-style ``knockout``
    rows, and ``fixtures`` (upcoming games with stage / tier / group and the
    model prediction when one exists).
    """
    base_comp, _view = resolve_competition_query(comp)
    if base_comp not in getattr(config, "TIERED_NATIONS_LEAGUES", {}):
        return payload
    try:
        import nations_league as nl
    except Exception:
        return payload

    tiers: dict[str, list[str]] = {}
    for grp in nl.group_membership(base_comp):
        tiers.setdefault(grp["tier"] or "Group Stage", []).append(grp["name"])
    payload["tiers"] = [{"tier": t, "groups": names} for t, names in tiers.items()]

    ties = nl.knockout_ties(base_comp)
    payload["knockout_ties"] = ties
    knockout = {}
    for stage, rows in ties.items():
        knockout[stage] = []
        for tie in rows:
            agg = tie.get("aggregate") or {}
            entry = _mls_match_entry(
                tie["home_team"], tie["away_team"], tie.get("winner"),
                label=tie["stage_label"], stage=stage,
                extras={
                    "two_legged": tie["legs_total"] > 1,
                    "aggregate_home": agg.get(tie["home_team"]),
                    "aggregate_away": agg.get(tie["away_team"]),
                    "legs": tie["legs"], "legs_played": tie["legs_played"],
                    "note": tie.get("note"), "tie_status": tie["status"],
                },
            )
            entry["status"] = {"complete": "FT", "in_progress": "In progress"}.get(tie["status"], "Scheduled")
            knockout[stage].append(entry)
    if knockout:
        bracket_section = payload.get("bracket") if isinstance(payload.get("bracket"), dict) else {}
        bracket_section["knockout"] = knockout
        bracket_section["real_knockout"] = knockout
        bracket_section["knockout_rounds"] = [
            {"name": rows[0]["label"], "stage": stage, "order": i + 1, "matches_count": len(rows)}
            for i, (stage, rows) in enumerate(knockout.items())
        ]
        payload["bracket"] = bracket_section
        payload["knockout"] = knockout
        payload["real_knockout"] = knockout

    fixtures = nl.upcoming_fixtures(base_comp)
    preds: dict = {}
    from competition_rules import canonical_team_name

    def _fixture_key(date, home, away):
        return (str(date)[:10], canonical_team_name(home, base_comp), canonical_team_name(away, base_comp))

    try:
        from shared import sqlite_store
        for row in sqlite_store.load_upcoming_games(competition_substr=base_comp) or []:
            if row.get("prob_home") in (None, ""):
                continue
            mid = str(row.get("match_id") or "").strip()
            if mid:
                preds.setdefault(mid, row)
            # Many stored prediction rows have no ESPN id: match on date + teams.
            preds.setdefault(_fixture_key(row.get("match_date_iso") or row.get("match_date"),
                                          row.get("home_team"), row.get("away_team")), row)
    except Exception:
        preds = {}
    for fx in fixtures:
        pred = preds.get(fx["match_id"]) or preds.get(_fixture_key(fx["match_date"], fx["home_team"], fx["away_team"]))
        if pred:
            for key in ("prob_home", "prob_draw", "prob_away", "pred_home_goals", "pred_away_goals",
                        "winner_label", "has_prediction", "sync_key"):
                if pred.get(key) not in (None, ""):
                    fx[key] = pred.get(key)
            # Stored sources mix 0-1 and 0-100 scales: expose percentages.
            probs = [fx.get(k) for k in ("prob_home", "prob_draw", "prob_away")]
            try:
                nums = [float(x) for x in probs]
                if sum(nums) <= 1.5:
                    for k, v in zip(("prob_home", "prob_draw", "prob_away"), nums):
                        fx[k] = round(v * 100.0, 1)
            except (TypeError, ValueError):
                pass
    payload["fixtures"] = fixtures
    return payload


def _empty_mls_cup_odds() -> dict:
    """Placeholder ``mls_cup`` winner-odds view (no bracket simulated yet).

    Restored: the definition was dropped in a refactor while two callers
    remained, so MLS league-data raised NameError whenever the MLS Cup
    bracket file had no odds (e.g. before the playoffs are projected).
    """
    return {
        "competition": config.MLS_CUP_COMPETITION,
        "winner_probabilities": {},
        "winners_odds": [],
        "champion": None,
        "simulations_run": None,
    }


def _enrich_mls_payload(comp: str, payload: dict) -> dict:
    """Attach MLS Cup playoff bracket + Shield/East/West/Cup winner odds."""
    if not str(comp or "").startswith("United States/MLS"):
        return payload

    mls_winners = _build_mls_winners_odds_bundle() or {}
    # Always expose an mls_cup slot so clients can rely on the key.
    if "mls_cup" not in mls_winners:
        mls_winners["mls_cup"] = _empty_mls_cup_odds()

    payload["mls_winners_odds"] = mls_winners
    payload.setdefault("format", {}).setdefault("extensions", {})
    payload["format"]["extensions"]["mls_winner_views"] = list(mls_winners.keys())
    payload.setdefault("predicted", {})
    payload["predicted"]["mls_winner_views"] = mls_winners

    _, view = resolve_competition_query(comp)
    view_key_map = {
        "shield": "supporters_shield",
        "east": "eastern_conference",
        "west": "western_conference",
    }
    if comp == config.MLS_CUP_COMPETITION:
        view_key = "mls_cup"
    elif view:
        view_key = view_key_map.get(view)
    else:
        view_key = None

    # Only remap predicted.winner for an explicit view / MLS Cup URL.
    # Default ``United States/MLS`` keeps Supporters Shield table odds and
    # exposes Cup odds under ``mls_winners_odds.mls_cup``.
    if view_key and view_key in mls_winners:
        view_payload = mls_winners[view_key]
        payload["predicted"].setdefault("winner", {})
        if view_payload.get("winner_probabilities") is not None:
            payload["predicted"]["winner"]["probabilities"] = view_payload["winner_probabilities"]
        if view_payload.get("winners_odds") is not None:
            payload["predicted"]["winners_odds"] = view_payload["winners_odds"]
        if view_payload.get("champion") is not None:
            payload["predicted"]["winner"]["champion"] = view_payload["champion"]
        if view_payload.get("simulations_run") is not None:
            payload["predicted"]["winner"]["simulations_run"] = view_payload["simulations_run"]

    bracket_section = payload.get("bracket") if isinstance(payload.get("bracket"), dict) else {}
    projected = bracket_section.get("projected") if isinstance(bracket_section.get("projected"), dict) else None
    bracket_file = _load_mls_projected_bracket()
    if _mls_bracket_has_playoff_structure(bracket_file):
        projected = dict(bracket_file)
        bracket_section["projected"] = projected
        payload["bracket"] = bracket_section

        cup_data = projected.get("mls_cup") or {}
        cup_probs = projected.get("mls_cup_winner_probabilities") or {}
        # Cup-style knockout maps (same shape as /api/cup-data brackets).
        cup_ko = _mls_bracket_to_cup_knockout(projected)
        if cup_ko:
            bracket_section["knockout"] = cup_ko.get("knockout")
            bracket_section["odds_knockout"] = cup_ko.get("odds_knockout")
            bracket_section["real_knockout"] = cup_ko.get("real_knockout")
            payload["bracket"] = bracket_section
            payload["knockout"] = cup_ko.get("knockout")
            payload["odds_knockout"] = cup_ko.get("odds_knockout")
            payload["real_knockout"] = cup_ko.get("real_knockout")
            predicted = payload.setdefault("predicted", {})
            predicted["knockout"] = cup_ko.get("knockout")
            predicted["odds_knockout"] = cup_ko.get("odds_knockout")
            predicted["real_knockout"] = cup_ko.get("real_knockout")
            if cup_ko.get("round_reach_probabilities"):
                payload["round_reach_probabilities"] = cup_ko["round_reach_probabilities"]
                predicted["round_reach_probabilities"] = cup_ko["round_reach_probabilities"]
            if cup_ko.get("elimination_round_probabilities"):
                payload["elimination_round_odds"] = cup_ko["elimination_round_probabilities"]
                predicted["elimination_round_odds"] = cup_ko["elimination_round_probabilities"]
        if cup_data.get("winner"):
            payload["mls_cup_winner"] = cup_data.get("winner")
        # Convenience mirrors for clients that expect Cup fields beside the bracket.
        payload["mls_cup"] = cup_data or None
        if cup_probs:
            payload["mls_cup_winner_probabilities"] = {
                k: round(float(v), 2) for k, v in cup_probs.items() if float(v or 0) > 0
            }
            # Refresh mls_cup odds from the live bracket file when the projected
            # table CSV lacks an ``United States/MLS - MLS Cup`` sheet.
            cup_view = mls_winners.get("mls_cup") or _empty_mls_cup_odds()
            if not cup_view.get("winner_probabilities"):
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
                cup_view = {
                    "competition": config.MLS_CUP_COMPETITION,
                    "winner_probabilities": {
                        k: round(float(v), 2) for k, v in cup_probs.items() if float(v or 0) > 0
                    },
                    "winners_odds": winners_odds,
                    "champion": (
                        winners_odds[0]["team"] if winners_odds else cup_data.get("winner")
                    ),
                    "simulations_run": projected.get("simulations_run"),
                }
                mls_winners["mls_cup"] = cup_view
                payload["mls_winners_odds"] = mls_winners
                payload["predicted"]["mls_winner_views"] = mls_winners

        if comp == config.MLS_CUP_COMPETITION or view_key == "mls_cup":
            payload["predicted"].setdefault("winner", {})
            if cup_probs:
                payload["predicted"]["winner"]["probabilities"] = {
                    k: round(float(v), 2) for k, v in cup_probs.items() if float(v or 0) > 0
                }
            if cup_data.get("winner"):
                payload["predicted"]["winner"]["champion"] = cup_data.get("winner")
            if projected.get("simulations_run"):
                payload["predicted"]["winner"]["simulations_run"] = projected.get("simulations_run")

    # Ensure Cup odds are also mirrored under predicted for the default MLS URL.
    cup_view = (payload.get("mls_winners_odds") or {}).get("mls_cup") or {}
    if cup_view:
        payload["predicted"]["mls_cup"] = {
            "champion": cup_view.get("champion"),
            "probabilities": cup_view.get("winner_probabilities") or {},
            "winners_odds": cup_view.get("winners_odds") or [],
            "simulations_run": cup_view.get("simulations_run"),
        }
        if cup_view.get("make_playoffs_probabilities"):
            payload["predicted"]["make_playoffs_probabilities"] = cup_view["make_playoffs_probabilities"]
            payload["make_playoffs_probabilities"] = cup_view["make_playoffs_probabilities"]
        if cup_view.get("round_reach_probabilities"):
            payload["predicted"]["round_reach_probabilities"] = cup_view["round_reach_probabilities"]
            payload["round_reach_probabilities"] = cup_view["round_reach_probabilities"]
        if cup_view.get("elimination_round_probabilities"):
            payload["predicted"]["elimination_round_odds"] = cup_view["elimination_round_probabilities"]
            payload["elimination_round_odds"] = cup_view["elimination_round_probabilities"]

    # Prefer live bracket-file playoff odds when winners bundle is sparse.
    projected = ((payload.get("bracket") or {}).get("projected") or {})
    if isinstance(projected, dict):
        if not payload.get("make_playoffs_probabilities") and projected.get("make_playoffs_probabilities"):
            payload["make_playoffs_probabilities"] = projected["make_playoffs_probabilities"]
            payload["predicted"]["make_playoffs_probabilities"] = projected["make_playoffs_probabilities"]
        if not payload.get("round_reach_probabilities") and projected.get("round_reach_probabilities"):
            payload["round_reach_probabilities"] = projected["round_reach_probabilities"]
            payload["predicted"]["round_reach_probabilities"] = projected["round_reach_probabilities"]
        if not payload.get("elimination_round_odds") and projected.get("elimination_round_probabilities"):
            payload["elimination_round_odds"] = projected["elimination_round_probabilities"]
            payload["predicted"]["elimination_round_odds"] = projected["elimination_round_probabilities"]

    if not payload.get("fixtures"):
        payload["fixtures"] = _load_fixtures(comp)
    return payload


def _current_season_roster_keys(comp_name: str) -> set[str] | None:
    """Lowercased canonical team keys from ``current_season_teams.json``, or None."""
    base_comp, _ = resolve_competition_query(comp_name)
    try:
        if not os.path.exists(config.CURRENT_SEASON_TEAMS_FILE):
            return None
        with open(config.CURRENT_SEASON_TEAMS_FILE, "r", encoding="utf-8") as fh:
            current = json.load(fh)
        if not isinstance(current, dict):
            return None
        roster = current.get(comp_name) or current.get(base_comp)
        if not isinstance(roster, list) or len(roster) < 8:
            return None
        keys: set[str] = set()
        for team in roster:
            canon = _normalize_team_name(str(team).strip(), base_comp)
            if canon:
                keys.add(canon.lower())
        return keys or None
    except Exception:
        return None


def _projected_roster_mismatches_current_season(comp_name: str, rows: list[dict]) -> bool:
    """True when projected teams look like a prior season vs current_season_teams.

    Catches stale Premier League CSVs that still list relegated clubs
    (Ipswich/Leicester/Southampton) after promotion/relegation updates.
    """
    expected = _current_season_roster_keys(comp_name)
    if not expected or not rows:
        return False
    projected: set[str] = set()
    base_comp, _ = resolve_competition_query(comp_name)
    for row in rows:
        team = str(row.get("team", "")).strip()
        if not team:
            continue
        canon = _normalize_team_name(team, base_comp)
        if canon:
            projected.add(canon.lower())
    if len(projected) < 8:
        return False
    overlap = len(projected & expected)
    # Require strong agreement with the curated upcoming roster.
    if overlap < max(8, int(0.7 * len(expected))):
        return True
    # Also flag when several expected clubs are missing (promoted sides).
    missing = expected - projected
    if len(missing) >= 2 and overlap < len(expected) - 1:
        return True
    return False


def _projected_table_looks_like_completed_prior_season(comp_name: str, rows: list[dict]) -> bool:
    """True when projected rows look like a finished prior season (preseason stale CSV).

    Fresh PATH B projections also have high total ``P`` (almost all games are
    *predicted*), so we key off ``PlayedReal`` instead. Prior-season leftovers
    typically have median PlayedReal ≥ 30; preseason PATH B has PlayedReal ≈ 0.
    """
    if not rows or len(rows) < 8:
        return False
    if _projected_roster_mismatches_current_season(comp_name, rows):
        return True
    played_real = []
    played_total = []
    for row in rows:
        try:
            played_real.append(int(float(row.get("PlayedReal") or 0)))
        except (TypeError, ValueError):
            played_real.append(0)
        try:
            played_total.append(int(float(row.get("P") or 0)))
        except (TypeError, ValueError):
            played_total.append(0)
    if not played_real:
        return False
    played_real_sorted = sorted(played_real)
    median_real = played_real_sorted[len(played_real_sorted) // 2]
    # Fresh PATH B / early season: almost no real results yet.
    if median_real < 8:
        return False
    # Prior-season leftover: most games were already played for real.
    if median_real < 30:
        return False
    try:
        import sys as _sys
        import os as _os
        _root = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
        if _root not in _sys.path:
            _sys.path.insert(0, _root)
        import season_calendar as sc
        base_comp, _view = resolve_competition_query(comp_name)
        if sc.competition_uses_calendar_year(base_comp):
            return False
        now = datetime.now(timezone.utc)
        if now.month == 7 or (now.month == 8 and now.day < 15):
            return True
        if sc.is_european_club_offseason():
            return True
    except Exception:
        now = datetime.now(timezone.utc)
        if now.month == 7 or (now.month == 8 and now.day < 15):
            return True
    return False


def _load_usable_projected_table(comp_name: str) -> list[dict]:
    rows = _load_projected_competition_table(comp_name) or []
    if rows and _projected_table_looks_like_completed_prior_season(comp_name, rows):
        return []
    # Cup table sims that never got pending fixtures used to land as
    # sim_runs=0/1 and were discarded, which hid the predicted table even
    # when the league phase was already complete. Keep a table that has
    # real results; only drop an empty placeholder.
    if rows:
        try:
            from competition_rules import is_cup_competition

            if is_cup_competition(comp_name) and all(
                float(r.get("sim_runs") or 0) <= 1 for r in rows
            ):
                played = any(float(r.get("PlayedReal") or r.get("P") or 0) > 0 for r in rows)
                if not played:
                    return []
        except Exception:
            pass
    return rows


def build_league_data_payload(comp_name: str) -> dict:
    """Build the canonical league-data API payload for one competition."""
    comp = str(comp_name or "").strip()
    if config.is_one_off_competition(comp):
        return _one_off_payload(comp)

    cached = _load_league_data_from_cache(comp)
    if cached is not None:
        return cached

    # Single-flight: concurrent cache misses for the same competition share one build.
    lock = _build_lock_for(comp)
    with lock:
        cached = _load_league_data_from_cache(comp)
        if cached is not None:
            return cached
        try:
            return _build_league_data_payload_uncached(comp)
        except Exception as exc:
            import traceback
            traceback.print_exc()
            fmt = competition_format_spec(comp)
            real_standings = None
            try:
                real_standings = _load_real_standings(comp)
            except Exception:
                pass
            fixtures = []
            try:
                fixtures = _load_fixtures(comp)
            except Exception:
                pass
            fallback = {
                "ok": True,
                "competition": comp,
                "format": fmt,
                "predicted": {
                    "table": [],
                    "groups": None,
                    "winner": {"champion": None, "probabilities": {}, "simulations_run": 0},
                    "winners_odds": [],
                    "winners_odds_simple": [],
                    "position_odds": {"simple": {}, "detailed": []},
                    "table_position_odds": {"simple": {}, "detailed": []},
                },
                "real": {"standings": real_standings},
                "bracket": {},
                "fixtures": fixtures,
                "predicted_table": [],
                "position_odds": {"simple": {}, "detailed": []},
                "winners_odds": [],
                "winners_odds_simple": [],
                "real_table": real_standings,
                "champion": None,
                "winner_probabilities": {},
                "simulations_run": 0,
                "fallback": True,
                "error": str(exc),
            }
            return _attach_league_teams_section(fallback, comp)


def _one_off_payload(comp: str) -> dict:
    """Friendlies: upcoming games only (no tables, simulations or snapshots)."""
    from routes.predictions import build_one_off_competition_payload

    return build_one_off_competition_payload(comp)


def _build_league_data_payload_uncached(comp: str) -> dict:
    if config.is_one_off_competition(comp):
        return _one_off_payload(comp)
    fmt = competition_format_spec(comp)
    layout = standings_layout_for(comp)
    # Pure knockout cups have no league/group table — keep bracket + finish odds only.
    omit_tables = layout == STANDINGS_LAYOUT_KNOCKOUT

    # Load independent data sources in parallel.
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        f_table = pool.submit(lambda: [] if omit_tables else _load_usable_projected_table(comp))
        f_standings = pool.submit(lambda: None if omit_tables else _load_real_standings(comp))
        f_bracket = pool.submit(_build_bracket_section, comp)
        f_fixtures = pool.submit(_load_fixtures, comp)

        comp_table = f_table.result()
        real_standings = f_standings.result()
        bracket = f_bracket.result()
        fixtures = f_fixtures.result()

    predicted_table = list(comp_table or [])
    fmt_spec = competition_format_spec(comp)
    is_knockout_cup = fmt_spec.get("format") in {
        "knockout",
        "domestic_knockout",
        "league_phase_then_knockout",
        "dual_league_phase_then_knockout",
        "group_stage_then_knockout",
    }
    winner_fields = (
        {}
        if is_knockout_cup
        else (_build_winner_probability_payload(comp_table, competition=comp) if comp_table else {})
    )

    if omit_tables:
        predicted_table = []
        winner_fields = {}
    elif not predicted_table:
        predicted_table, roster_winners = _roster_predicted_table(comp)
        if predicted_table:
            winner_fields = _build_winner_probability_payload(predicted_table, competition=comp)
        else:
            roster_winners = []

    # Dedupe predicted rows the same way as real tables
    if predicted_table:
        fake = {
            "groups": [{"name": "Overall", "entries": [
                {**row, "team": row.get("team"), "P": row.get("P") or row.get("played") or 0}
                for row in predicted_table
            ]}]
        }
        deduped = _dedupe_standings_groups(fake, comp)
        entries = (deduped.get("groups") or [{}])[0].get("entries") or []
        by_team = {str(r.get("team", "")).strip(): r for r in predicted_table}
        predicted_table = []
        for entry in entries:
            team = str(entry.get("team", "")).strip()
            base = dict(by_team.get(team) or entry)
            base["team"] = team
            predicted_table.append(base)
        winner_fields = _build_winner_probability_payload(predicted_table, competition=comp) if predicted_table else winner_fields

    if omit_tables:
        position_odds = {"simple": {}, "detailed": {}}
        predicted_groups = None
    else:
        position_odds = _build_position_odds(predicted_table)
        predicted_groups = _load_predicted_groups(comp, predicted_table, real_standings=real_standings)
        if not predicted_table and real_standings and standings_layout_for(comp) == "league_phase":
            predicted_groups = real_standings.get("groups") or predicted_groups

    winners_odds = winner_fields.get("winners_odds", [])
    predicted = {
        "table": predicted_table,
        "groups": predicted_groups,
        "winner": {
            "champion": winner_fields.get("champion"),
            "probabilities": winner_fields.get("winner_probabilities") or {},
            "simulations_run": winner_fields.get("simulations_run"),
        },
        "winners_odds": winners_odds,
        "position_odds": position_odds,
    }

    is_mls = str(comp or "").startswith("United States/MLS")
    payload: dict = {
        "ok": True,
        "competition": comp,
        "format": fmt,
        "predicted": predicted,
        "real": {"standings": real_standings},
        "bracket": bracket,
        "fixtures": fixtures,
    }

    if not is_mls:
        payload["predicted_table"] = predicted_table
        payload["position_odds"] = {
            "simple": position_odds["simple"],
            "detailed": position_odds["detailed"],
        }
        payload["winners_odds"] = winners_odds
        payload["real_table"] = real_standings
        for key in ("winner_probabilities", "champion", "simulations_run"):
            if winner_fields.get(key) is not None:
                payload[key] = winner_fields[key]

    payload = _enrich_league_data_cup_fields(comp, payload)
    if payload.get("knockout"):
        bracket["knockout"] = payload["knockout"]
    if payload.get("odds_knockout"):
        bracket["odds_knockout"] = payload["odds_knockout"]
    if payload.get("real_knockout"):
        bracket["real_knockout"] = payload["real_knockout"]
    if payload.get("winner_probabilities"):
        predicted["winner"]["probabilities"] = payload["winner_probabilities"]
    if payload.get("champion"):
        predicted["winner"]["champion"] = payload["champion"]
    if payload.get("elimination_round_odds"):
        predicted["elimination_round_odds"] = payload["elimination_round_odds"]
    if payload.get("round_reach_probabilities"):
        predicted["round_reach_probabilities"] = payload["round_reach_probabilities"]
    if payload.get("winners_odds"):
        predicted["winners_odds"] = payload["winners_odds"]
        payload["winners_odds"] = payload["winners_odds"]
    payload["bracket"] = bracket
    payload["predicted"] = predicted

    payload = _enrich_mls_payload(comp, payload)
    payload = _enrich_nwsl_payload(comp, payload)
    payload = _enrich_tiered_nations_league_payload(comp, payload)

    # Attach League Qualification & Relegation Zones
    zones = get_league_qualification_zones(comp)
    payload["qualification_zones"] = zones
    predicted["qualification_zones"] = zones
    if payload.get("real") and isinstance(payload["real"], dict):
        payload["real"]["qualification_zones"] = zones

    # Attach League Form Table (overall, home, away splits)
    try:
        form_table = compute_league_form_table(comp, window=5)
        payload["form_table"] = form_table
    except Exception:
        payload["form_table"] = {"competition": comp, "window": 5, "overall": [], "home": [], "away": []}

    # Attach weekly comparison and delta fields
    payload = _enrich_league_data_comparison(comp, payload)

    if payload.get("predicted_table"):
        decorate_standings_table(payload["predicted_table"], comp)
    if payload.get("real_table"):
        decorate_standings_table(payload["real_table"], comp)
    if payload.get("predicted", {}).get("table"):
        decorate_standings_table(payload["predicted"]["table"], comp)
    if payload.get("real", {}).get("standings"):
        decorate_standings_table(payload["real"]["standings"], comp)
    if payload.get("fixtures"):
        for fix_item in payload["fixtures"]:
            if isinstance(fix_item, dict):
                decorate_game_team_names(fix_item, comp)

    # One shared team-name registry for the whole payload (not repeated on every row).
    payload = _attach_league_teams_section(payload, comp)

    _write_league_data_cache(comp, payload)

    return payload


_STANDINGS_INLINE_NAME_KEYS = (
    "team_full",
    "team_full_name",
    "team_short",
    "team_short_name",
    "team_abbr",
    "team_abbreviation",
    "team_logo",
    "team_info",
)
_FIXTURE_INLINE_NAME_KEYS = (
    "home_team_full",
    "home_team_full_name",
    "home_team_short",
    "home_team_short_name",
    "home_team_abbr",
    "home_team_abbreviation",
    "home_team_logo",
    "home_team_info",
    "away_team_full",
    "away_team_full_name",
    "away_team_short",
    "away_team_short_name",
    "away_team_abbr",
    "away_team_abbreviation",
    "away_team_logo",
    "away_team_info",
)


def _team_registry_entry(info: dict, *, team_key: str = "") -> dict:
    """Compact 3-tier name record from ``resolve_team_info`` (same source as other APIs).

    Only the standardized schema keys are used: ``id``, ``full_name``, ``short_name``,
    ``abbreviation``, ``logo_file``. Row-local ``team_full_name`` / ``team_abbr`` fields
    are ignored so league-data never drifts from match/team/standings payloads.
    """
    team_id = str(info.get("id") or "").strip()
    full_name = str(info.get("full_name") or team_key or "").strip()
    short_name = str(info.get("short_name") or full_name).strip()
    abbreviation = str(info.get("abbreviation") or "").strip()
    logo = str(info.get("logo_file") or "").strip()
    entry = {
        "team_id": team_id,
        "full_name": full_name,
        "short_name": short_name,
        "abbreviation": abbreviation,
    }
    if logo:
        entry["team_logo"] = logo
    if team_key and team_key != full_name:
        entry["team"] = team_key
    return entry


def _register_team_name(registry: dict, competition: str, raw_name: str, existing_info: dict | None = None) -> str:
    """Resolve ``raw_name`` via ``resolve_team_info`` into the shared registry; return team_id.

    Names always come from ``standardized_teams`` / ``standardized_team_mappings.json`` —
    the same resolver used by ``/api/match``, ``/api/team``, standings, and live scores.
    Optional ``existing_info`` is only a lookup hint (id-first); it never supplies the
    authoritative full/short/abbreviation strings.
    """
    name = str(raw_name or "").strip()
    if not name and not (isinstance(existing_info, dict) and existing_info.get("id")):
        return ""
    # Prefer id-first lookup when a prior decorate left a team_info/id, then fall back
    # to the raw table spelling — still always through resolve_team_info.
    lookup: object = name
    if isinstance(existing_info, dict) and (existing_info.get("id") or name):
        hint = {
            "id": str(existing_info.get("id") or "").strip(),
            "full_name": name or str(existing_info.get("full_name") or "").strip(),
            "name": name or str(existing_info.get("name") or existing_info.get("full_name") or "").strip(),
        }
        lookup = hint if hint["id"] or hint["name"] else name
    info = resolve_team_info(lookup, competition)
    if not isinstance(info, dict):
        return ""
    team_id = str(info.get("id") or "").strip()
    if not team_id:
        return ""
    prior = registry.get(team_id)
    entry = _team_registry_entry(info, team_key=name)
    if prior:
        # Canonical names already come from resolve_team_info; only fill blanks and aliases.
        for key in ("full_name", "short_name", "abbreviation", "team_logo", "team"):
            if not prior.get(key) and entry.get(key):
                prior[key] = entry[key]
        aliases = list(prior.get("aliases") or [])
        for alias in (name, entry.get("full_name"), entry.get("short_name")):
            alias = str(alias or "").strip()
            if alias and alias not in aliases:
                aliases.append(alias)
        prior["aliases"] = aliases
    else:
        # Prefer the standardized mapping aliases when available.
        mapped_aliases = [
            str(a).strip()
            for a in (info.get("aliases") or [])
            if str(a or "").strip()
        ]
        aliases = {
            a
            for a in (name, entry.get("full_name"), entry.get("short_name"), *mapped_aliases)
            if str(a or "").strip()
        }
        entry["aliases"] = sorted(aliases)
        registry[team_id] = entry
    return team_id


def _collect_teams_from_standings_rows(registry: dict, competition: str, rows) -> None:
    if not isinstance(rows, list):
        return
    for row in rows:
        if not isinstance(row, dict):
            continue
        if isinstance(row.get("entries"), list):
            _collect_teams_from_standings_rows(registry, competition, row["entries"])
            continue
        raw = row.get("team") or row.get("team_name") or row.get("name") or ""
        # team_info is only an id hint; names are always re-resolved.
        info = row.get("team_info") if isinstance(row.get("team_info"), dict) else None
        team_id = _register_team_name(registry, competition, raw, info)
        if team_id:
            row["team_id"] = team_id


def _collect_teams_from_table_blob(registry: dict, competition: str, blob) -> None:
    if isinstance(blob, list):
        _collect_teams_from_standings_rows(registry, competition, blob)
        return
    if not isinstance(blob, dict):
        return
    if isinstance(blob.get("entries"), list):
        _collect_teams_from_standings_rows(registry, competition, blob["entries"])
    if isinstance(blob.get("groups"), list):
        for group in blob["groups"]:
            if isinstance(group, dict):
                _collect_teams_from_standings_rows(registry, competition, group.get("entries") or [])
    if isinstance(blob.get("standings"), (list, dict)):
        _collect_teams_from_table_blob(registry, competition, blob["standings"])
    if isinstance(blob.get("table"), (list, dict)):
        _collect_teams_from_table_blob(registry, competition, blob["table"])


def _collect_teams_from_odds_or_form(registry: dict, competition: str, rows) -> None:
    if not isinstance(rows, list):
        return
    for row in rows:
        if not isinstance(row, dict):
            continue
        raw = row.get("team") or row.get("team_name") or row.get("name") or ""
        info = row.get("team_info") if isinstance(row.get("team_info"), dict) else None
        team_id = _register_team_name(registry, competition, raw, info)
        if team_id:
            row["team_id"] = team_id


def _collect_teams_from_fixtures(registry: dict, competition: str, fixtures) -> None:
    if not isinstance(fixtures, list):
        return
    for game in fixtures:
        if not isinstance(game, dict):
            continue
        # Same decorator /api/match and upcoming feeds use (resolve_team_info under the hood).
        decorate_game_team_names(game, competition)
        for side in ("home", "away"):
            raw = game.get(f"{side}_team") or ""
            # Re-resolve for the registry; do not copy row-local name strings as authoritative.
            team_id = _register_team_name(registry, competition, raw)
            if team_id:
                game[f"{side}_team_id"] = team_id


def _strip_inline_team_name_fields(payload: dict) -> None:
    """Drop per-row full/short/abbr copies once ``payload['teams']`` holds them."""

    def _strip_standings(rows):
        if isinstance(rows, list):
            for row in rows:
                if not isinstance(row, dict):
                    continue
                if isinstance(row.get("entries"), list):
                    _strip_standings(row["entries"])
                    continue
                for key in _STANDINGS_INLINE_NAME_KEYS:
                    row.pop(key, None)
        elif isinstance(rows, dict):
            if isinstance(rows.get("entries"), list):
                _strip_standings(rows["entries"])
            if isinstance(rows.get("groups"), list):
                for group in rows["groups"]:
                    if isinstance(group, dict):
                        _strip_standings(group.get("entries") or [])
            if "standings" in rows:
                _strip_standings(rows["standings"])
            if "table" in rows:
                _strip_standings(rows["table"])

    for key in ("predicted_table", "real_table"):
        _strip_standings(payload.get(key))
    predicted = payload.get("predicted")
    if isinstance(predicted, dict):
        _strip_standings(predicted.get("table"))
        _strip_standings(predicted.get("groups"))
    real = payload.get("real")
    if isinstance(real, dict):
        _strip_standings(real.get("standings"))
        _strip_standings(real.get("groups"))

    form_table = payload.get("form_table")
    if isinstance(form_table, dict):
        for split in ("overall", "home", "away"):
            _strip_standings(form_table.get(split))

    for odds_key in (
        "winners_odds",
        "winners_odds_simple",
        "odds_comparison",
        "biggest_gainers",
        "biggest_fallers",
    ):
        rows = payload.get(odds_key)
        if isinstance(rows, list):
            for row in rows:
                if isinstance(row, dict):
                    for key in _STANDINGS_INLINE_NAME_KEYS:
                        row.pop(key, None)
    comparison = payload.get("comparison")
    if isinstance(comparison, dict):
        for odds_key in ("odds_comparison", "biggest_gainers", "biggest_fallers"):
            rows = comparison.get(odds_key)
            if isinstance(rows, list):
                for row in rows:
                    if isinstance(row, dict):
                        for key in _STANDINGS_INLINE_NAME_KEYS:
                            row.pop(key, None)

    fixtures = payload.get("fixtures")
    if isinstance(fixtures, list):
        for game in fixtures:
            if isinstance(game, dict):
                for key in _FIXTURE_INLINE_NAME_KEYS:
                    game.pop(key, None)


def build_league_teams_section(payload: dict, competition: str) -> dict:
    """Build the once-per-payload team name registry for ``/api/league-data``."""
    registry: dict[str, dict] = {}
    comp = str(competition or payload.get("competition") or "").strip()

    _collect_teams_from_table_blob(registry, comp, payload.get("predicted_table"))
    _collect_teams_from_table_blob(registry, comp, payload.get("real_table"))
    predicted = payload.get("predicted")
    if isinstance(predicted, dict):
        _collect_teams_from_table_blob(registry, comp, predicted.get("table"))
        _collect_teams_from_table_blob(registry, comp, predicted.get("groups"))
        _collect_teams_from_odds_or_form(registry, comp, predicted.get("winners_odds"))
        _collect_teams_from_odds_or_form(registry, comp, predicted.get("winners_odds_simple"))
    real = payload.get("real")
    if isinstance(real, dict):
        _collect_teams_from_table_blob(registry, comp, real.get("standings"))
        _collect_teams_from_table_blob(registry, comp, real.get("groups"))

    form_table = payload.get("form_table")
    if isinstance(form_table, dict):
        for split in ("overall", "home", "away"):
            _collect_teams_from_odds_or_form(registry, comp, form_table.get(split))

    for odds_key in ("winners_odds", "winners_odds_simple"):
        _collect_teams_from_odds_or_form(registry, comp, payload.get(odds_key))

    comparison = payload.get("comparison")
    if isinstance(comparison, dict):
        for odds_key in ("odds_comparison", "biggest_gainers", "biggest_fallers"):
            _collect_teams_from_odds_or_form(registry, comp, comparison.get(odds_key))

    _collect_teams_from_fixtures(registry, comp, payload.get("fixtures"))

    def _register_probability_map(blob) -> None:
        if isinstance(blob, dict):
            for team_name, value in blob.items():
                if not isinstance(team_name, str):
                    continue
                name = team_name.strip()
                if not name or name.startswith("_"):
                    continue
                # Nested maps (e.g. mls_winners_odds.mls_cup.winner_probabilities).
                if isinstance(value, dict):
                    numeric_vals = [v for v in value.values() if isinstance(v, (int, float))]
                    if numeric_vals and len(numeric_vals) >= max(1, len(value) // 2):
                        for nested_team in value.keys():
                            if isinstance(nested_team, str) and nested_team.strip():
                                _register_team_name(registry, comp, nested_team)
                    else:
                        _register_probability_map(value)
                elif isinstance(value, (int, float)):
                    _register_team_name(registry, comp, name)
        elif isinstance(blob, list):
            _collect_teams_from_odds_or_form(registry, comp, blob)

    for key in (
        "make_playoffs_probabilities",
        "round_reach_probabilities",
        "championship_winner_probabilities",
        "nwsl_winners_odds",
        "mls_winners_odds",
        "elimination_round_odds",
        "elimination_round_probabilities",
        "winner_probabilities",
    ):
        _register_probability_map(payload.get(key))

    teams_list = sorted(registry.values(), key=lambda row: str(row.get("full_name") or row.get("team_id") or "").lower())
    by_name = {}
    for entry in teams_list:
        team_id = entry.get("team_id")
        for alias in entry.get("aliases") or []:
            alias = str(alias or "").strip()
            if alias and alias not in by_name:
                by_name[alias] = team_id
        for key in ("team", "full_name", "short_name"):
            alias = str(entry.get(key) or "").strip()
            if alias and alias not in by_name:
                by_name[alias] = team_id

    return {
        "count": len(teams_list),
        "by_id": {entry["team_id"]: entry for entry in teams_list if entry.get("team_id")},
        "by_name": by_name,
        "list": teams_list,
    }


def _attach_league_teams_section(payload: dict, competition: str) -> dict:
    """Attach ``teams`` once and remove duplicated inline name fields from rows."""
    if not isinstance(payload, dict):
        return payload
    section = build_league_teams_section(payload, competition)
    payload["teams"] = section
    _strip_inline_team_name_fields(payload)
    return payload


def _enrich_league_data_comparison(comp: str, payload: dict) -> dict:
    """Attach weekly/refresh comparison (odds deltas, position changes, biggest movers)."""
    try:
        from shared.sqlite_store import load_previous_projection_snapshot
        prev = load_previous_projection_snapshot(comp)
    except Exception:
        prev = None

    comparison = {
        "has_previous": False,
        "previous_snapshot_date": None,
        "days_ago": None,
        "biggest_gainers": [],
        "biggest_fallers": [],
        "odds_comparison": [],
    }
    if not prev:
        payload["comparison"] = comparison
        if "predicted" in payload and isinstance(payload["predicted"], dict):
            payload["predicted"]["comparison"] = comparison
        return payload

    prev_date = prev.get("snapshot_date")
    days_ago = None
    if prev_date:
        try:
            d_prev = datetime.fromisoformat(str(prev_date)[:10]).date()
            days_ago = (date.today() - d_prev).days
        except Exception:
            pass

    prev_odds_map = {}
    for o in (prev.get("winner_odds") or []):
        t = str(o.get("team") or "").strip()
        if t:
            prev_odds_map[normalize_team_key(t)] = o

    prev_table_map = {}
    for r in (prev.get("table") or []):
        t = str(r.get("team") or "").strip()
        if t:
            prev_table_map[normalize_team_key(t)] = r

    winners_odds = payload.get("winners_odds") or payload.get("predicted", {}).get("winners_odds") or []
    predicted_table = payload.get("predicted_table") or payload.get("predicted", {}).get("table") or []

    cur_pos_map = {}
    for row in predicted_table:
        t = str(row.get("team") or "").strip()
        if t:
            cur_pos_map[normalize_team_key(t)] = row.get("position") or row.get("rank")

    movers = []
    odds_items = []
    for item in winners_odds:
        t = str(item.get("team") or "").strip()
        if not t:
            continue
        key = normalize_team_key(t)
        prev_o = prev_odds_map.get(key)
        cur_pct = float(item.get("win_league_pct") if item.get("win_league_pct") is not None else (item.get("probability") or 0.0))
        prev_pct = float(prev_o.get("win_league_pct") if (prev_o and prev_o.get("win_league_pct") is not None) else ((prev_o.get("probability") if prev_o else 0.0) or 0.0)) if prev_o else None

        pct_change = round(cur_pct - prev_pct, 2) if prev_pct is not None else 0.0
        item["win_pct_change"] = pct_change
        item["prev_win_pct"] = prev_pct

        prev_row = prev_table_map.get(key)
        cur_pos = cur_pos_map.get(key)
        prev_pos = prev_row.get("position") or prev_row.get("rank") if prev_row else None
        pos_change = (prev_pos - cur_pos) if (prev_pos is not None and cur_pos is not None) else 0

        comp_entry = {
            "team": t,
            "current_win_pct": cur_pct,
            "prev_win_pct": prev_pct,
            "win_pct_change": pct_change,
            "current_position": cur_pos,
            "prev_position": prev_pos,
            "pos_change": pos_change,
        }
        odds_items.append(comp_entry)
        movers.append(comp_entry)

    for row in predicted_table:
        t = str(row.get("team") or "").strip()
        if not t:
            continue
        key = normalize_team_key(t)
        prev_row = prev_table_map.get(key)
        cur_pos = row.get("position") or row.get("rank")
        prev_pos = prev_row.get("position") or prev_row.get("rank") if prev_row else None
        pos_change = (prev_pos - cur_pos) if (prev_pos is not None and cur_pos is not None) else 0
        row["pos_change"] = pos_change
        row["prev_position"] = prev_pos

    movers.sort(key=lambda m: (m["win_pct_change"], m["pos_change"]), reverse=True)
    gainers = [m for m in movers if m["win_pct_change"] > 0 or m["pos_change"] > 0][:5]
    fallers = sorted([m for m in movers if m["win_pct_change"] < 0 or m["pos_change"] < 0], key=lambda m: (m["win_pct_change"], m["pos_change"]))[:5]

    comparison = {
        "has_previous": True,
        "previous_snapshot_date": prev_date,
        "days_ago": days_ago,
        "biggest_gainers": gainers,
        "biggest_fallers": fallers,
        "odds_comparison": odds_items,
    }
    payload["comparison"] = comparison
    if "predicted" in payload and isinstance(payload["predicted"], dict):
        payload["predicted"]["comparison"] = comparison
    return payload


def clear_league_data_caches() -> int:
    """Drop in-memory and on-disk LeagueData caches (sticky empty payloads).

    Returns the number of disk cache files removed.
    """
    with _LEAGUE_DATA_MEM_LOCK:
        _LEAGUE_DATA_MEM.clear()
    with _LEAGUE_DATA_CSV_CACHE_LOCK:
        _LEAGUE_DATA_CSV_CACHE.clear()
    try:
        from predictions import clear_json_payload_cache

        clear_json_payload_cache()
    except Exception:
        pass

    removed = 0
    cache_dir = getattr(config, "LEAGUE_DATA_DIR", "") or ""
    if cache_dir and os.path.isdir(cache_dir):
        for name in os.listdir(cache_dir):
            if not name.endswith(".json"):
                continue
            path = os.path.join(cache_dir, name)
            try:
                os.remove(path)
                removed += 1
            except OSError:
                pass
    return removed


def league_data_rebuild_competitions() -> list[str]:
    """Competitions to eagerly rebuild after a pipeline publish."""
    comps: set[str] = set()
    comps.update(getattr(config, "LIVE_SCORE_COMPETITIONS", {}) or {})
    comps.update(getattr(config, "_CUP_FORMATS", {}) or {})
    comps.update(getattr(config, "MLS_TABLE_VIEW_ALIASES", set()) or set())
    comps.update(getattr(config, "RESULT_ONLY_COMPETITIONS", set()) or set())
    # Drop friendlies — they are not league-data table targets.
    comps.discard(getattr(config, "CLUB_FRIENDLIES_COMPETITION", ""))
    comps.discard("International/Friendly")
    return sorted(c for c in comps if c)


def rebuild_league_data_caches(
    competitions: list[str] | None = None,
    *,
    clear_first: bool = True,
    max_workers: int = 4,
) -> dict[str, bool]:
    """Clear (optional) and rebuild LeagueData caches after pipeline output lands.

    Forces a fresh competition-games index so standings pick up newly ingested
    season CSVs, then rebuilds each payload so clients do not wait on the
    ~10 minute sticky TTL for empty/stale caches (#14).
    """
    if clear_first:
        removed = clear_league_data_caches()
        print(f"[league-data] cleared caches ({removed} disk files)")

    try:
        from competition_rules import warm_competition_games_cache

        warm_competition_games_cache(force=True)
    except Exception as exc:
        print(f"[league-data] games-cache warm failed: {exc}")

    try:
        from standings import _clear_all_real_data_caches

        _clear_all_real_data_caches()
    except Exception:
        pass

    comps = list(competitions) if competitions is not None else league_data_rebuild_competitions()
    if not comps:
        return {}

    results: dict[str, bool] = {}
    workers = max(1, min(int(max_workers or 1), 8))

    def _one(comp: str) -> tuple[str, bool]:
        try:
            _build_league_data_payload_uncached(comp)
            return comp, True
        except Exception as exc:
            print(f"[league-data] rebuild failed for {comp}: {exc}")
            return comp, False

    print(f"[league-data] rebuilding {len(comps)} competition cache(s) (workers={workers})")
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        for comp, ok in pool.map(_one, comps):
            results[comp] = ok

    passed = sum(1 for ok in results.values() if ok)
    print(f"[league-data] rebuild done: {passed}/{len(results)} ok")
    return results
