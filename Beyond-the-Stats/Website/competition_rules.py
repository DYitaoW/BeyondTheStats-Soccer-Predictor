"""Competition-specific rules for real standings and cup tables."""
from __future__ import annotations

import json
import os
import re
import threading
import time
from collections import defaultdict, deque
from datetime import date, datetime
from typing import Any

import pandas as pd

import config

KNOCKOUT_ROUND_RE = re.compile(
    r"(round of \d+|last \d+|quarter.?final|semi.?final|third place|"
    r"knockout|play-?off|final(?!\s+group)|ro\d+)",
    re.IGNORECASE,
)
GROUP_ROUND_RE = re.compile(
    r"(group\s*stage|group-stage|group\s+[a-z0-9]+|league\s*phase)",
    re.IGNORECASE,
)
GROUP_LABEL_RE = re.compile(r"Group\s+([A-Z0-9]+)", re.IGNORECASE)

MLS_TABLE_VIEWS = {
    "United States/MLS - Eastern Conference": ("United States/MLS", "east"),
    "United States/MLS - Western Conference": ("United States/MLS", "west"),
    "United States/MLS - Supporters Shield Table": ("United States/MLS", "shield"),
}

MLS_EASTERN_CONFERENCE_TEAMS = frozenset({
    "Atlanta Utd", "CF Montreal", "Charlotte", "Chicago Fire", "Columbus Crew",
    "DC United", "FC Cincinnati", "Inter Miami", "Nashville SC", "New England Revolution",
    "New York City", "New York Red Bulls", "Orlando City", "Philadelphia Union", "Toronto FC",
})

MLS_WESTERN_CONFERENCE_TEAMS = frozenset({
    "Austin FC", "Colorado Rapids", "FC Dallas", "Houston Dynamo", "Los Angeles Galaxy",
    "Los Angeles FC", "Minnesota United", "Portland Timbers", "Real Salt Lake", "San Diego FC",
    "San Jose Earthquakes", "Seattle Sounders", "Sporting Kansas City", "St. Louis City",
    "Vancouver Whitecaps",
})

MLS_SEASON_FILE_RE = re.compile(r"^mlsstat(\d{4})\.csv$", re.IGNORECASE)
LIGA_MX_SEASON_FILE_RE = re.compile(r"^mexstat(\d{4})\.csv$", re.IGNORECASE)
# football-data Processed_Data season files: premstat2026-27.csv / norstat2026.csv
CLUB_SEASON_FILE_RE = re.compile(
    r"^(.+stat)(\d{4})(?:-(\d{2}))?\.csv$",
    re.IGNORECASE,
)
# Dedicated MLS / Liga MX loaders already cover these prefixes.
_DEDICATED_SEASON_PREFIXES = ("mlsstat", "mexstat")

# Non-regular-season markers that sometimes land in the MLS games bucket
# (US Open Cup, Leagues Cup, friendlies, MLS Cup playoffs, etc.).
_MLS_NON_REGULAR_COMP_RE = re.compile(
    r"(open\s*cup|leagues?\s*cup|friendly|friendlies|concacaf|"
    r"campeones|club\s*world|champions\s*cup)",
    re.IGNORECASE,
)
_MLS_NON_REGULAR_ROUND_RE = re.compile(
    r"(open\s*cup|leagues?\s*cup|friendly|friendlies|pre-?season|"
    r"play-?offs?|mls\s*cup|wildcard|knockout|concacaf|"
    r"campeones|club\s*world|champions\s*cup|audi\s*cup)",
    re.IGNORECASE,
)

_UEFA_COMPETITIONS = frozenset({
    "Europe/Champions League", "Europe/Europa League", "Europe/Conference League",
    "Europe/Champions League", "Europe/Europa League", "Europe/Conference League",
})

# International "majors" that legitimately run group/league-phase tables (World Cup,
# continental championships, majors with group stages). Other cups are stripped of
# standings tables entirely (non-whitelisted cups → no table layout).
_MAJOR_INTERNATIONAL_TABLES = frozenset({
    "International/World Cup",
    "International/European Championship",
    "Europe/European Championship", "Europe/Euros", "Europe/Euro",
    "South America/Copa America", "South America/Copa América",
    "Africa/Africa Cup of Nations", "Africa/AFCON",
    "North America/Gold Cup", "North America/CONCACAF Gold Cup",
})

NATIONAL_MATCHES_CSV = os.path.join(
    config.PROJECT_DIR, "Data", "National_Team_Data", "national_team_recent_matches_raw.csv"
)
WORLD_CUP_PROJECTION_FILE = config.WORLD_CUP_PROJECTION_FILE

_mls_name_cache: dict[str, str] | None = None
_wc_group_cache: dict[str, str] | None = None

_display_mapping_cache: dict | None = None
_display_mapping_mtime: float = -1.0
_display_mapping_check: float = 0.0

# Batch games cache: single-pass load avoids N× file I/O
_ALL_GAMES_BY_COMPETITION: dict[str, list[dict]] | None = None
_ALL_GAMES_CACHE_TIME: float = 0
_ALL_GAMES_CACHE_TTL: float = 300  # seconds



def _score_int(row: dict, primary: str, fallback: str) -> int:
    """Goals from ``row[primary]``, else ``row[fallback]``.

    Raises TypeError/ValueError when neither is a number. A score of 0 is a
    real value: the old ``row.get(primary) or row.get(fallback)`` turned 0 into
    the (usually missing) fallback and silently dropped every past game in
    which a side failed to score from league tables.
    """
    for key in (primary, fallback):
        value = row.get(key)
        if value is None or (isinstance(value, str) and not value.strip()):
            continue
        if isinstance(value, float) and value != value:  # NaN
            continue
        return int(float(value))
    raise ValueError(f"no score in {primary}/{fallback}")

def _batch_load_all_games() -> dict[str, list[dict]]:
    """Load all completed games from every source in a single pass.

    Returns a dict {competition_name: [game_dict, ...]} so callers never
    need to re-read files per competition.
    """
    by_comp: dict[str, list[dict]] = defaultdict(list)
    seen_by_comp: dict[str, set] = defaultdict(set)

    # ── 1. Live-score history (SQLite fast path with file fallback) ─────
    history = []
    try:
        from shared import sqlite_store
        history = sqlite_store.load_live_score_history()
    except Exception:
        history = []
    if not history and os.path.exists(config.LIVE_SCORE_HISTORY_FILE):
        try:
            with open(config.LIVE_SCORE_HISTORY_FILE, "r", encoding="utf-8") as handle:
                history = json.load(handle)
        except Exception:
            history = []
    for g in history:
        comp = canonical_standings_competition(g.get("competition", ""))
        if not comp or g.get("status") != "post":
            continue
        entry = dict(g)
        entry["competition"] = comp
        _append_game(by_comp[comp], seen_by_comp[comp], entry)

    # ── 2. Live poller in-memory scores ──────────────────────────
    try:
        from live_poller import _live_scores, _live_scores_lock

        with _live_scores_lock:
            for comp_data in _live_scores.values():
                for g in comp_data.get("games", []):
                    if g.get("status") != "post":
                        continue
                    entry = dict(g)
                    comp = canonical_standings_competition(entry.get("competition", ""))
                    if comp:
                        entry["competition"] = comp
                        _append_game(by_comp[comp], seen_by_comp[comp], entry)
    except Exception:
        pass

    # ── 3. past_games (SQLite fast path with file fallback) ────────
    past = []
    try:
        from shared import sqlite_store
        past = sqlite_store.load_past_games()
    except Exception:
        past = []
    if not past and os.path.exists(config.PAST_GAMES_FILE):
        try:
            with open(config.PAST_GAMES_FILE, "r", encoding="utf-8-sig") as handle:
                past = json.load(handle)
        except Exception:
            past = []
    if isinstance(past, list):
        for g in past:
            comp = canonical_standings_competition(str(g.get("competition", "")).strip())
            if not comp:
                continue
            try:
                hs = _score_int(g, "actual_home_goals", "home_score")
                aws = _score_int(g, "actual_away_goals", "away_score")
            except (TypeError, ValueError):
                continue
            _append_game(by_comp[comp], seen_by_comp[comp], {
                "competition": comp,
                "home_team": str(g.get("home_team", "")).strip(),
                "away_team": str(g.get("away_team", "")).strip(),
                "home_score": hs,
                "away_score": aws,
                    "status": "post",
                    "round": str(g.get("round", "") or g.get("stage", "")).strip(),
                    "stage": str(g.get("stage", "")).strip(),
                    "season_slug": str(g.get("season_slug", "")).strip(),
                    "group": str(g.get("group", "")).strip(),
                    "match_date": str(g.get("match_date", "")).strip()[:10],
                    "match_datetime_utc": str(g.get("match_datetime_utc", "")).strip(),
                    "match_id": str(g.get("match_id") or "").strip(),
                    "source": "past_games",
                })

    # ── 4. Settled CSVs — batch read every file once ─────────────
    csv_paths = [
        config.GLOBAL_UPCOMING_FILE,
        config.MLS_UPCOMING_FILE,
        config.EXTRA_UPCOMING_FILE,
        config.CUP_UPCOMING_FILE,
        config.NATIONAL_UPCOMING_FILE,
        config.CUP_COMPLETED_FILE,
        config.ALL_UPCOMING_FILE,
        os.path.join(config.PROJECT_DIR, "Output", "Upcoming", "all_upcoming.csv"),
    ]
    for path in csv_paths:
        if not path or not os.path.exists(path):
            continue
        try:
            frame = pd.read_csv(path, dtype=str)
        except Exception:
            continue
        if frame.empty or "competition" not in frame.columns:
            continue
        for comp_name, group in frame.groupby(
            frame["competition"].astype(str).str.strip()
        ):
            comp_bucket = canonical_standings_competition(comp_name)
            if not comp_bucket:
                continue
            for row in group.to_dict(orient="records"):
                actual = str(row.get("actual_result", "")).strip().upper()
                if actual not in {"H", "D", "A"}:
                    continue
                try:
                    hs = int(float(row.get("actual_home_goals")))
                    aws = int(float(row.get("actual_away_goals")))
                except (TypeError, ValueError):
                    continue
                _append_game(by_comp[comp_bucket], seen_by_comp[comp_bucket], {
                    "competition": comp_bucket,
                    "home_team": str(row.get("home_team", "")).strip(),
                    "away_team": str(row.get("away_team", "")).strip(),
                    "home_score": hs,
                    "away_score": aws,
                    "status": "post",
                    "round": str(row.get("round", "") or row.get("stage", "")).strip(),
                    "stage": str(row.get("stage", "")).strip(),
                    "group": str(row.get("group", "")).strip(),
                    "match_date": str(row.get("match_date", "")).strip()[:10],
                    "match_datetime_utc": str(row.get("match_datetime_utc", "")).strip(),
                    "match_id": str(row.get("match_id") or "").strip(),
                    "source": "csv",
                })

    # ── 5. National-team CSV ─────────────────────────────────────
    if os.path.exists(NATIONAL_MATCHES_CSV):
        try:
            nat_frame = pd.read_csv(NATIONAL_MATCHES_CSV, dtype=str)
        except Exception:
            nat_frame = None
        if nat_frame is not None and not nat_frame.empty and "competition" in nat_frame.columns:
            for comp_name, group in nat_frame.groupby(
                nat_frame["competition"].astype(str).str.strip()
            ):
                if not comp_name:
                    continue
                for row in group.to_dict(orient="records"):
                    status = str(row.get("status", "")).upper()
                    if "FULL_TIME" not in status and "FINAL" not in status:
                        continue
                    try:
                        hs = int(float(row.get("FTHG")))
                        aws = int(float(row.get("FTAG")))
                    except (TypeError, ValueError):
                        continue
                    stage = str(row.get("stage", "")).strip()
                    _append_game(by_comp[comp_name], seen_by_comp[comp_name], {
                        "competition": comp_name,
                        "home_team": str(row.get("home_team", "")).strip(),
                        "away_team": str(row.get("away_team", "")).strip(),
                        "home_score": hs,
                        "away_score": aws,
                        "status": "post",
                        "round": stage,
                        "stage": stage,
                        "match_date": str(row.get("match_date", "")).strip()[:10],
                        "match_datetime_utc": str(row.get("match_datetime_utc", "")).strip(),
                        "match_id": str(row.get("match_id") or "").strip(),
                        "source": "national_csv",
                    })

    # ── 6. World Cup projection JSON ─────────────────────────────
    wc_comp = "International/World Cup"
    if os.path.exists(WORLD_CUP_PROJECTION_FILE):
        try:
            with open(WORLD_CUP_PROJECTION_FILE, "r", encoding="utf-8") as handle:
                wc_payload = json.load(handle)
        except Exception:
            wc_payload = None
        if isinstance(wc_payload, dict):
            fixtures = wc_payload.get("group_fixtures") or []
            if isinstance(fixtures, list):
                for fixture in fixtures:
                    if not isinstance(fixture, dict):
                        continue
                    actual = str(fixture.get("actual_result", "")).strip().upper()
                    if actual not in {"H", "D", "A"}:
                        continue
                    try:
                        hs_wc = int(float(fixture.get("home_goals", fixture.get("actual_home_goals"))))
                        aws_wc = int(float(fixture.get("away_goals", fixture.get("actual_away_goals"))))
                    except (TypeError, ValueError):
                        continue
                    group = str(fixture.get("group", "")).strip()
                    _append_game(by_comp[wc_comp], seen_by_comp[wc_comp], {
                        "competition": wc_comp,
                        "home_team": str(fixture.get("home_team", "")).strip(),
                        "away_team": str(fixture.get("away_team", "")).strip(),
                        "home_score": hs_wc,
                        "away_score": aws_wc,
                        "status": "post",
                        "round": f"Group Stage - Group {group}" if group else "Group Stage",
                        "stage": "group-stage",
                        "group": group,
                        "match_date": str(fixture.get("match_date", "")).strip()[:10],
                        "match_datetime_utc": str(fixture.get("match_datetime_utc", "")).strip(),
                        "source": "wc_projection",
                    })

    # ── 7. MLS season CSV ────────────────────────────────────────
    _batch_mls_or_liga_mx(by_comp, seen_by_comp, "United States/MLS",
                          _find_latest_mls_season_file(), resolve_mls_team_name)

    # ── 8. Liga MX season CSV (map every name like MLS) ───────────
    _batch_mls_or_liga_mx(by_comp, seen_by_comp, config.LIGA_MX_COMPETITION,
                          _find_latest_liga_mx_season_file(), resolve_liga_mx_team_name)

    # ── 9. European / Extra club season CSVs (current season only) ─
    # Live history + settled CSVs above win on duplicates via _append_game.
    # Only the in-progress season file is loaded; standings also apply
    # filter_games_to_active_season so prior-season rows cannot leak in.
    for comp_name, season_path in _iter_current_club_season_csv_files():
        if comp_name in {"United States/MLS", config.LIGA_MX_COMPETITION}:
            continue
        _batch_mls_or_liga_mx(by_comp, seen_by_comp, comp_name, season_path)

    # ── 10. MLS / Liga MX name resolution (all sources, not just CSV) ──
    for g in by_comp.get("United States/MLS", []):
        g["home_team"] = resolve_mls_team_name(g.get("home_team", ""))
        g["away_team"] = resolve_mls_team_name(g.get("away_team", ""))
    for g in by_comp.get(config.LIGA_MX_COMPETITION, []):
        g["home_team"] = resolve_liga_mx_team_name(g.get("home_team", ""))
        g["away_team"] = resolve_liga_mx_team_name(g.get("away_team", ""))

    # Drop Open Cup / Leagues Cup / friendly / playoff contamination from the
    # MLS bucket so Shield + conference tables only count regular-season MLS.
    if "United States/MLS" in by_comp:
        by_comp["United States/MLS"] = filter_mls_regular_season_games(
            by_comp["United States/MLS"]
        )

    merged_by_canon: dict[str, list[dict]] = defaultdict(list)
    for comp, games in by_comp.items():
        canon = canonical_standings_competition(comp) or comp
        merged_by_canon[canon].extend(games or [])

    by_comp = {
        canon: _collapse_games_by_match_id(games)
        for canon, games in merged_by_canon.items()
    }
    return dict(by_comp)


def _parse_season_csv_date(raw: str, dayfirst: bool = False) -> str:
    """Parse a season-CSV date to YYYY-MM-DD without pandas/pytz overhead."""
    text = str(raw or "").strip()
    if not text:
        return ""
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return text
    m = re.fullmatch(r"(\d{1,2})[/-](\d{1,2})[/-](\d{4})", text)
    if m:
        a, b, year = m.group(1), m.group(2), m.group(3)
        month, day = (b, a) if dayfirst else (a, b)
        if 1 <= int(month) <= 12 and 1 <= int(day) <= 31:
            return f"{year}-{int(month):02d}-{int(day):02d}"
    try:
        from datetime import datetime

        return datetime.strptime(text, "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        return ""


def _batch_mls_or_liga_mx(
    by_comp: dict,
    seen_by_comp: dict,
    comp_name: str,
    path: str | None,
    team_resolver=None,
) -> None:
    """Reusable helper for MLS / Liga MX season CSV loading."""
    if not path:
        return
    try:
        frame = pd.read_csv(path, dtype=str)
    except Exception:
        return
    if frame.empty:
        return

    processed = "HomeTeam" in frame.columns and "FTHG" in frame.columns
    for row in frame.to_dict(orient="records"):
        if processed:
            home_raw = row.get("HomeTeam")
            away_raw = row.get("AwayTeam")
            result = str(row.get("FTR", "")).strip().upper()
            home_goals = row.get("FTHG")
            away_goals = row.get("FTAG")
        else:
            home_raw = row.get("Home")
            away_raw = row.get("Away")
            result = str(row.get("Res", "")).strip().upper()
            home_goals = row.get("HG")
            away_goals = row.get("AG")

        if result not in {"H", "D", "A"}:
            continue
        try:
            hs = int(float(home_goals))
            aws = int(float(away_goals))
        except (TypeError, ValueError):
            continue

        if team_resolver:
            home = team_resolver(home_raw)
            away = team_resolver(away_raw)
        else:
            home = str(home_raw or "").strip()
            away = str(away_raw or "").strip()
        if not home or not away:
            continue

        date_raw = str(row.get("Date", "")).strip()
        match_date = ""
        if date_raw:
            # Processed football-data files are usually ISO after Process_Data, but
            # European raw leftovers are DD/MM/YYYY. Try the primary convention
            # first, then the other, so standings never drop finished games for
            # a date-format miss.
            match_date = _parse_season_csv_date(date_raw, dayfirst=(not processed))
            if not match_date:
                match_date = _parse_season_csv_date(date_raw, dayfirst=processed)
            if not match_date and " " in date_raw:
                match_date = _parse_season_csv_date(date_raw.split(" ")[0], dayfirst=True)

        _append_game(by_comp[comp_name], seen_by_comp[comp_name], {
            "competition": comp_name,
            "home_team": home,
            "away_team": away,
            "home_score": hs,
            "away_score": aws,
            "status": "post",
            "match_date": match_date,
            "source": f"season_csv:{os.path.basename(path)}",
        })


def canonical_standings_competition(comp_name: str) -> str:
    """Single competition key for standings buckets and strict game filters."""
    text = str(comp_name or "").strip()
    if not text:
        return ""
    try:
        from shared import competition_ids

        text = competition_ids.canonical_competition_id(text)
    except Exception:
        pass
    base, _view = resolve_competition_query(text)
    return base or text


def resolve_competition_query(comp_name: str) -> tuple[str, str | None]:
    """Map API competition aliases to base competition + optional view."""
    comp_name = str(comp_name or "").strip()
    if comp_name in MLS_TABLE_VIEWS:
        base, view = MLS_TABLE_VIEWS[comp_name]
        return base, view
    _WOMENS_ALIASES = {
        "North America/NWSL": "United States/NWSL",
        "NWSL": "United States/NWSL",
        "USA/NWSL": "United States/NWSL",
        "England/WSL": "England/Women's Super League",
        "WSL": "England/Women's Super League",
        "Women's Super League": "England/Women's Super League",
    }
    if comp_name in _WOMENS_ALIASES:
        return _WOMENS_ALIASES[comp_name], None
    return comp_name, None


def normalize_team_key(name: str) -> str:
    text = str(name or "").strip().lower()
    text = re.sub(r"[^a-z0-9]+", "", text)
    for token in ("afc", "cfc", "fc", "cf", "sc", "club"):
        if text.endswith(token) and len(text) > len(token) + 2:
            text = text[:-len(token)]
            break
        if text.startswith(token) and len(text) > len(token) + 2:
            text = text[len(token):]
            break
    return text


def _load_mls_canonical_names() -> dict[str, str]:
    global _mls_name_cache
    if _mls_name_cache is not None:
        return _mls_name_cache
    mapping: dict[str, str] = {}
    # Prefer names that match the live MLS conference rosters so slug aliases
    # (cfmontreal → Montreal) cannot overwrite CF Montreal / NY Red Bulls.
    preferred = {
        normalize_team_key(t): t
        for t in list(MLS_EASTERN_CONFERENCE_TEAMS) + list(MLS_WESTERN_CONFERENCE_TEAMS)
    }
    path = config.TEAM_NAME_DISPLAY_MAPPING_FILE
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
            comp_map = payload.get("United States/MLS", {}) if isinstance(payload, dict) else {}
            if isinstance(comp_map, dict):
                for raw_name, canonical in comp_map.items():
                    raw = str(raw_name or "").strip()
                    canon = str(canonical or "").strip() or raw
                    if not raw:
                        continue
                    key = normalize_team_key(raw)
                    if not key:
                        continue
                    # Identity / roster canons win over abbreviated leftovers.
                    if key in preferred:
                        mapping[key] = preferred[key]
                        continue
                    canon_key = normalize_team_key(canon)
                    if canon_key in preferred:
                        mapping[key] = preferred[canon_key]
                        continue
                    if key not in mapping:
                        mapping[key] = canon
        except Exception:
            pass
    for key, team in preferred.items():
        mapping.setdefault(key, team)
    _mls_name_cache = mapping
    return mapping


def _load_display_mapping() -> dict:
    """Parse TEAM_NAME_DISPLAY_MAPPING_FILE once, re-reading only on mtime change.

    ``canonical_team_name`` is called ~10k times per standings build; without this
    memo each call re-opens + re-parses the JSON file. The mtime syscall itself is
    guarded so it runs at most once per second.
    """
    import time as _time

    global _display_mapping_cache, _display_mapping_mtime, _display_mapping_check
    if _display_mapping_cache is not None:
        now = _time.monotonic()
        if now - _display_mapping_check < 1.0:
            return _display_mapping_cache
        try:
            mtime = os.path.getmtime(config.TEAM_NAME_DISPLAY_MAPPING_FILE)
        except OSError:
            _display_mapping_check = now
            return _display_mapping_cache
        _display_mapping_check = now
        if mtime == _display_mapping_mtime:
            return _display_mapping_cache
        _display_mapping_mtime = mtime
        _display_mapping_cache = _load_display_mapping_file()
        return _display_mapping_cache
    _display_mapping_mtime = -1.0
    try:
        _display_mapping_mtime = os.path.getmtime(config.TEAM_NAME_DISPLAY_MAPPING_FILE)
    except OSError:
        pass
    _display_mapping_cache = _load_display_mapping_file()
    return _display_mapping_cache


def _load_display_mapping_file() -> dict:
    try:
        import sys as _sys
        import os as _os
        _root = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
        if _root not in _sys.path:
            _sys.path.insert(0, _root)
        import team_mapping_groups as _tmg
        payload = _tmg.load_team_mapping(config.TEAM_NAME_DISPLAY_MAPPING_FILE)
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    return payload


_canonical_cache: dict = {}
_canonical_cache_version: tuple | None = None
_canonical_cache_lock = threading.Lock()
_CANONICAL_CACHE_MAX = 250_000


def canonical_team_name(name: str, competition: str = "") -> str:
    """Canonical club name for ``name`` in ``competition`` (memoized).

    The resolution scans every alias of the competition and its sibling
    leagues; it ran ~200k times per cold ``/api/team`` / ``/api/upcoming``
    request (12.6M ``normalize_team_key`` calls, the bulk of their 5-8 s).
    Results are cached per (name, competition) and the cache is dropped
    whenever the mapping file is reloaded (``_load_display_mapping`` returns a
    new object) or the MLS roster cache changes.
    """
    global _canonical_cache_version
    payload = _load_display_mapping()
    version = (id(payload), id(_mls_name_cache))
    key = ("" if name is None else str(name), "" if competition is None else str(competition))
    with _canonical_cache_lock:
        if version != _canonical_cache_version:
            _canonical_cache.clear()
            _canonical_cache_version = version
        hit = _canonical_cache.get(key)
    if hit is not None:
        return hit
    value = _canonical_team_name_uncached(name, competition or "")
    with _canonical_cache_lock:
        if _canonical_cache_version == version and len(_canonical_cache) < _CANONICAL_CACHE_MAX:
            _canonical_cache[key] = value
    return value


def clear_canonical_team_name_cache() -> None:
    """Drop memoized canonical names (tests / mapping edits within a second)."""
    with _canonical_cache_lock:
        _canonical_cache.clear()


def _canonical_team_name_uncached(name: str, competition: str = "") -> str:
    text = str(name or "").strip()
    if not text:
        return ""
    base_comp, _view = resolve_competition_query(competition)
    if base_comp and config.is_national_team_competition(base_comp):
        try:
            from shared.national_team_names import canonical_national_team
            text = canonical_national_team(text)
        except Exception:
            pass
    # Leagues Cup / MLS: never let Serie A "Inter" win over Inter Miami.
    if base_comp in {"North America/Leagues Cup", "United States/MLS"} or str(base_comp).startswith("United States/MLS"):
        lower = text.lower()
        if lower in {"inter", "miami", "inter miami", "inter miami cf", "intermiamicf", "intermiami"}:
            return "Inter Miami"
        mapped = _load_mls_canonical_names().get(normalize_team_key(text))
        if mapped:
            return mapped
    if competition == "United States/MLS" or competition.startswith("United States/MLS"):
        mapped = _load_mls_canonical_names().get(normalize_team_key(text))
        if mapped:
            return mapped

    # Disambiguate Real Sociedad (senior, La Liga/Copa/UEFA) vs Real Sociedad B (La Liga 2)
    lower = text.lower()
    raw_parts = set(re.findall(r"\b\w+\b", lower))
    if "sociedad" in raw_parts:
        is_reserve = bool(raw_parts & {"b", "ii", "2"}) or lower.endswith(" b") or lower.endswith(" ii")
        if base_comp == "Spain/La Liga 2" or competition == "Spain/La Liga 2":
            return "Sociedad B"
        elif not is_reserve or base_comp in {"Spain/La Liga", "Spain/Copa del Rey"} or str(base_comp).startswith("Europe/"):
            return "Sociedad"
    # Competition mapping: exact alias match first; key match only when unique
    # (aggressive token stripping can collide, e.g. Man United vs Man City).
    payload = _load_display_mapping()
    if payload:
        # Prefer the competition map, then sibling MLS/Liga MX maps for Leagues Cup.
        maps_to_try: list[dict] = []
        for key in (base_comp, competition):
            comp_map = payload.get(key) if key else None
            if isinstance(comp_map, dict) and comp_map not in maps_to_try:
                maps_to_try.append(comp_map)
        if base_comp == "North America/Leagues Cup":
            for sibling in ("United States/MLS", config.LIGA_MX_COMPETITION):
                sibling_map = payload.get(sibling)
                if isinstance(sibling_map, dict) and sibling_map not in maps_to_try:
                    maps_to_try.append(sibling_map)

        # Sibling-league fallback strictly by country (no global fallback to prevent cross-country collisions)
        country = None
        for c in (base_comp, competition):
            if c and "/" in c:
                prefix = c.split("/", 1)[0].strip()
                if prefix not in {"Europe", "International", "North America"}:
                    country = prefix
                    break
        if not country and (base_comp or competition):
            comp_candidate = (base_comp or competition).strip().lower()
            for known_comp in payload.keys():
                if "/" in known_comp:
                    known_prefix, known_name = known_comp.split("/", 1)
                    if known_prefix not in {"Europe", "International", "North America"} and known_name.strip().lower() == comp_candidate:
                        country = known_prefix
                        break
        if country:
            # Same-country siblings on the same side only: a women's table must
            # never rename a men's club (or the other way round).
            from shared.gender import is_womens_competition

            womens = is_womens_competition(base_comp or competition)
            for comp_key, comp_dict in payload.items():
                if isinstance(comp_dict, dict) and comp_dict not in maps_to_try:
                    if (
                        "/" in comp_key
                        and comp_key.split("/", 1)[0].strip() == country
                        and is_womens_competition(comp_key) == womens
                    ):
                        maps_to_try.append(comp_dict)
        lower = text.lower()
        lower_and = lower.replace(" & ", " and ").replace("&", " and ")
        key = normalize_team_key(text)
        for comp_map in maps_to_try:
            key_to_canons: dict[str, set[str]] = {}
            for raw_name, canonical in comp_map.items():
                raw = str(raw_name or "").strip()
                canon = str(canonical or "").strip()
                if not canon:
                    continue
                raw_l = raw.lower()
                canon_l = canon.lower()
                raw_and = raw_l.replace(" & ", " and ").replace("&", " and ")
                canon_and = canon_l.replace(" & ", " and ").replace("&", " and ")
                if lower in {raw_l, canon_l} or lower_and in {raw_and, canon_and}:
                    return canon
                for candidate in (raw, canon):
                    ck = normalize_team_key(candidate)
                    if ck:
                        key_to_canons.setdefault(ck, set()).add(canon)
            hits = key_to_canons.get(key) or set()
            if len(hits) == 1:
                return next(iter(hits))
    return text


def mls_conference(team_name: str) -> str | None:
    canon = canonical_team_name(team_name, "United States/MLS")
    key = normalize_team_key(canon or team_name)
    for team in MLS_EASTERN_CONFERENCE_TEAMS:
        if normalize_team_key(team) in key or key in normalize_team_key(team):
            return "east"
    for team in MLS_WESTERN_CONFERENCE_TEAMS:
        if normalize_team_key(team) in key or key in normalize_team_key(team):
            return "west"
    return None


def cup_format(comp_name: str) -> dict | None:
    fmt = config._CUP_FORMATS.get(comp_name)
    if fmt:
        return fmt
    if comp_name.startswith("Europe/"):
        uefa_key = "Europe/" + comp_name.split("/", 1)[1]
        return config._CUP_FORMATS.get(uefa_key)
    return None


def _clean_team_slug(name: str) -> str:
    text = re.sub(r"[^a-z0-9]+", "", str(name or "").lower())
    for suffix in ("afc", "cfc", "fc", "cf", "sc"):
        if text.endswith(suffix) and len(text) > len(suffix) + 2:
            text = text[:-len(suffix)]
            break
        if text.startswith(suffix) and len(text) > len(suffix) + 2:
            text = text[len(suffix):]
            break
    return text


def make_match_sync_key(
    date_val: Any,
    comp_name: str,
    home_team: str,
    away_team: str,
) -> str:
    """Generate a deterministic, collision-free canonical match sync key.

    Format: YYYY-MM-DD|home_slug|away_slug

    Team sides are canonicalized first via ``canonical_team_name`` so aliases like
    'Man United' and 'Manchester United', 'Inter Milan' and 'Internazionale',
    or 'Wolves' and 'Wolverhampton Wanderers' yield the exact same key.
    Dates are normalized to YYYY-MM-DD in America/New_York (ET calendar date).
    """
    raw_date = str(date_val or "").strip()
    date_str = ""
    if isinstance(date_val, (datetime, pd.Timestamp)):
        try:
            from zoneinfo import ZoneInfo
            if getattr(date_val, "tzinfo", None) is None:
                dt = date_val.replace(tzinfo=ZoneInfo("UTC"))
            else:
                dt = date_val
            date_str = dt.astimezone(ZoneInfo("America/New_York")).strftime("%Y-%m-%d")
        except Exception:
            pass
    elif isinstance(date_val, date) and not isinstance(date_val, datetime):
        date_str = date_val.isoformat()
    elif len(raw_date) == 10 and raw_date.count("-") == 2:
        date_str = raw_date
    elif len(raw_date) == 8 and raw_date.isdigit():
        date_str = f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:8]}"
    elif raw_date:
        try:
            from shared.fast_dates import et_date_str
            date_str = et_date_str(raw_date)
        except Exception:
            pass
        if not date_str and len(raw_date) >= 10:
            date_str = raw_date[:10]

    base_comp, _ = resolve_competition_query(comp_name)
    c_home = canonical_team_name(home_team, base_comp) or str(home_team or "")
    c_away = canonical_team_name(away_team, base_comp) or str(away_team or "")

    h_slug = _clean_team_slug(c_home)
    a_slug = _clean_team_slug(c_away)

    return f"{date_str}|{h_slug}|{a_slug}"


def _game_et_calendar_date_for_key(game: dict) -> str:
    """ET calendar YYYY-MM-DD for dedupe keys (aligns CSV, SQLite, ESPN rows)."""
    from zoneinfo import ZoneInfo

    comp = str(game.get("competition", "")).strip()
    for field in ("match_date", "match_datetime_et", "kickoff_utc", "match_datetime_utc"):
        val = game.get(field)
        if val is None or str(val).strip() == "":
            continue
        text = str(val).strip()
        if len(text) == 10 and text.count("-") == 2:
            return text
        try:
            dt = pd.to_datetime(text, utc=True, errors="coerce")
            if pd.notna(dt):
                return dt.tz_convert(ZoneInfo("America/New_York")).strftime("%Y-%m-%d")
        except Exception:
            if len(text) >= 10 and text[4] == "-":
                return text[:10]
    return str(game.get("match_date", "")).strip()[:10]


def _game_match_key(game: dict) -> tuple:
    """Identity for completed-game dedupe.

    Team sides are mapped through ``canonical_team_name`` first so ESPN
    ``Manchester City`` and football-data ``Man City`` collapse to one match.
    ``normalize_team_key`` alone is unsafe (strips ``city``/``united`` and can
    collide Man City vs Man United, while failing to equate Man City vs Manchester City).
    """
    comp = str(game.get("competition", "")).strip()
    home = canonical_team_name(game.get("home_team"), comp) or str(game.get("home_team") or "")
    away = canonical_team_name(game.get("away_team"), comp) or str(game.get("away_team") or "")
    return (
        comp.lower(),
        _game_et_calendar_date_for_key(game),
        home.strip().lower(),
        away.strip().lower(),
    )


def _pick_preferred_game_row(primary: dict, secondary: dict) -> dict:
    """Merge two rows for the same ESPN ``match_id`` (prefer authoritative source)."""
    source_rank = {
        "past_games": 5,
        "live": 4,
        "sqlite": 4,
        "season_csv": 3,
        "national_csv": 3,
        "csv": 1,
    }

    def _rank(row: dict) -> int:
        src = str(row.get("source") or "").strip().lower()
        base = src.split(":")[0]
        return source_rank.get(base, 2)

    pick = primary if _rank(primary) >= _rank(secondary) else secondary
    other = secondary if pick is primary else primary
    merged = dict(pick)
    et_date = _game_et_calendar_date_for_key(merged) or _game_et_calendar_date_for_key(other)
    if et_date:
        merged["match_date"] = et_date
    for field in ("match_datetime_utc", "match_datetime_et", "kickoff_utc", "round", "stage"):
        if not str(merged.get(field) or "").strip():
            val = other.get(field)
            if val:
                merged[field] = val
    mid = str(merged.get("match_id") or other.get("match_id") or "").strip()
    if mid:
        merged["match_id"] = mid
    return merged


def _collapse_games_by_match_id(games: list[dict]) -> list[dict]:
    """One finished fixture per ``match_id`` and per canonical ET date tuple."""
    if not games:
        return games
    by_id: dict[str, dict] = {}
    without_id: list[dict] = []
    for game in games:
        mid = str(game.get("match_id") or "").strip()
        if not mid or mid.lower() in {"nan", "none"}:
            without_id.append(game)
            continue
        prev = by_id.get(mid)
        by_id[mid] = _pick_preferred_game_row(prev, game) if prev else dict(game)
    combined = list(by_id.values()) + without_id
    seen: set[tuple] = set()
    out: list[dict] = []
    for game in combined:
        key = _game_match_key(game)
        if key in seen:
            continue
        seen.add(key)
        out.append(game)
    return out


def _append_game(games: list[dict], seen: set, game: dict) -> None:
    if not game:
        return
    comp = str(game.get("competition", "")).strip()
    home = str(game.get("home_team", "")).strip()
    away = str(game.get("away_team", "")).strip()
    if not home or not away:
        return
    # Store canonical football-data names so real tables match predicted.
    home = canonical_team_name(home, comp) or home
    away = canonical_team_name(away, comp) or away
    hs = game.get("home_score")
    aws = game.get("away_score")
    if hs is None or aws is None:
        return
    try:
        hs_i = int(float(hs))
        aws_i = int(float(aws))
    except (TypeError, ValueError):
        return
    key = _game_match_key({
        "competition": comp,
        "match_date": game.get("match_date"),
        "home_team": home,
        "away_team": away,
    })
    if key in seen:
        return
    # The same ESPN game can reach us from several sources with different
    # dates or name spellings (pipeline CSV, past_games, live history); one
    # match id is one game.
    match_id = str(game.get("match_id") or "").strip()
    id_key = f"id:{comp}:{match_id}" if match_id and match_id.lower() not in ("nan", "none") else ""
    if id_key and id_key in seen:
        return
    seen.add(key)
    if id_key:
        seen.add(id_key)
    entry = dict(game)
    entry["home_team"] = home
    entry["away_team"] = away
    entry["home_score"] = hs_i
    entry["away_score"] = aws_i
    entry.setdefault("status", "post")
    games.append(entry)


def resolve_mls_team_name(raw_name: str) -> str:
    raw = str(raw_name or "").strip()
    if not raw:
        return ""
    mapped = canonical_team_name(raw, "United States/MLS")
    if mapped:
        return mapped
    key = normalize_team_key(raw)
    for team in list(MLS_EASTERN_CONFERENCE_TEAMS) + list(MLS_WESTERN_CONFERENCE_TEAMS):
        team_key = normalize_team_key(team)
        if key == team_key or key in team_key or team_key in key:
            return team
    return raw


def resolve_liga_mx_team_name(raw_name: str) -> str:
    """Map ESPN/display Liga MX names onto football-data CSV canons."""
    raw = str(raw_name or "").strip()
    if not raw:
        return ""
    mapped = canonical_team_name(raw, config.LIGA_MX_COMPETITION)
    if mapped and mapped != raw:
        return mapped
    if mapped:
        return mapped
    return raw


_find_latest_mls_season_cache: str | None = None
_find_latest_liga_mx_cache: str | None = None


def _club_season_processed_roots() -> list[str]:
    """Processed_Data trees that hold European / Extra club season CSVs."""
    return [
        config.EUROPE_PROCESSED_DIR,
        config.EXTRA_PROCESSED_DIR,
    ]


def _competition_from_processed_season_path(path: str, root: str) -> str | None:
    """Map ``.../Processed_Data/England/Premier League/premstat2026-27.csv`` → competition."""
    try:
        rel = os.path.relpath(path, root)
    except ValueError:
        return None
    parts = [p for p in rel.replace("\\", "/").split("/") if p]
    if len(parts) < 2:
        return None
    # Country/League/file.csv
    if len(parts) >= 3:
        return f"{parts[0]}/{parts[1]}"
    return None


def _iter_current_club_season_csv_files() -> list[tuple[str, str]]:
    """Return ``(competition, path)`` for in-progress club season CSVs only.

    Accuracy rules:
    - Skip ``mlsstat`` / ``mexstat`` (dedicated loaders already ingest those).
    - Only load the *current* season file per ``season_calendar.is_in_progress_season``.
    - One file per competition (prefer the newest matching path if duplicates).
    """
    try:
        import sys as _sys

        _root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        if _root not in _sys.path:
            _sys.path.insert(0, _root)
        import season_calendar as sc
    except Exception:
        return []

    found: dict[str, tuple[int, str]] = {}
    for root in _club_season_processed_roots():
        if not os.path.isdir(root):
            continue
        for dirpath, _, files in os.walk(root):
            for name in files:
                match = CLUB_SEASON_FILE_RE.match(name)
                if not match:
                    continue
                lower = name.lower()
                if lower.startswith(_DEDICATED_SEASON_PREFIXES):
                    continue
                try:
                    start_year = int(match.group(2))
                except (TypeError, ValueError):
                    continue
                if not sc.is_in_progress_season(start_year, name):
                    continue
                path = os.path.join(dirpath, name)
                comp = _competition_from_processed_season_path(path, root)
                if not comp:
                    continue
                # Prefer newer mtime when the same competition appears in multiple trees.
                try:
                    mtime = int(os.path.getmtime(path))
                except OSError:
                    mtime = 0
                prev = found.get(comp)
                if prev is None or mtime >= prev[0]:
                    found[comp] = (mtime, path)
    return [(comp, path) for comp, (_mtime, path) in sorted(found.items())]


def _find_latest_mls_season_file() -> str | None:
    global _find_latest_mls_season_cache
    if _find_latest_mls_season_cache is not None and os.path.exists(_find_latest_mls_season_cache):
        return _find_latest_mls_season_cache
    candidates: list[tuple[int, str]] = []
    for base in (
        config.MLS_PROCESSED_DIR,
        os.path.join(config.MLS_DATA_DIR, "Raw_Data"),
    ):
        if not os.path.isdir(base):
            continue
        for root, _, files in os.walk(base):
            for name in files:
                match = MLS_SEASON_FILE_RE.match(name)
                if not match:
                    continue
                candidates.append((int(match.group(1)), os.path.join(root, name)))
    if not candidates:
        return None
    result = max(candidates, key=lambda item: item[0])[1]
    _find_latest_mls_season_cache = result
    return result


def _find_latest_liga_mx_season_file() -> str | None:
    global _find_latest_liga_mx_cache
    base = os.path.join(config.MLS_DATA_DIR, "Raw_Data", "Mexico", "Liga MX")
    if not os.path.isdir(base):
        return None
    if _find_latest_liga_mx_cache is not None and os.path.exists(_find_latest_liga_mx_cache):
        return _find_latest_liga_mx_cache
    candidates: list[tuple[int, str]] = []
    for name in os.listdir(base):
        match = LIGA_MX_SEASON_FILE_RE.match(name)
        if match:
            candidates.append((int(match.group(1)), os.path.join(base, name)))
    if not candidates:
        return None
    result = max(candidates, key=lambda item: item[0])[1]
    _find_latest_liga_mx_cache = result
    return result


def _mls_season_csv_games(comp_name: str) -> list[dict]:
    """Load completed MLS results from the latest mlsstatYYYY.csv season file."""
    if comp_name != "United States/MLS":
        return []
    path = _find_latest_mls_season_file()
    if not path:
        return []
    try:
        frame = pd.read_csv(path, dtype=str)
    except Exception:
        return []
    if frame.empty:
        return []

    rows: list[dict] = []
    processed = "HomeTeam" in frame.columns and "FTHG" in frame.columns
    for row in frame.to_dict(orient="records"):
        if processed:
            home_raw = row.get("HomeTeam")
            away_raw = row.get("AwayTeam")
            result = str(row.get("FTR", "")).strip().upper()
            home_goals = row.get("FTHG")
            away_goals = row.get("FTAG")
        else:
            home_raw = row.get("Home")
            away_raw = row.get("Away")
            result = str(row.get("Res", "")).strip().upper()
            home_goals = row.get("HG")
            away_goals = row.get("AG")

        if result not in {"H", "D", "A"}:
            continue
        try:
            hs = int(float(home_goals))
            aws = int(float(away_goals))
        except (TypeError, ValueError):
            continue

        home = resolve_mls_team_name(home_raw)
        away = resolve_mls_team_name(away_raw)
        if not home or not away:
            continue

        date_raw = str(row.get("Date", "")).strip()
        match_date = ""
        if date_raw:
            parsed = pd.to_datetime(date_raw, errors="coerce", dayfirst=False)
            if pd.notna(parsed):
                match_date = parsed.strftime("%Y-%m-%d")

        rows.append({
            "competition": comp_name,
            "home_team": home,
            "away_team": away,
            "home_score": hs,
            "away_score": aws,
            "status": "post",
            "match_date": match_date,
            "source": f"mls_season_csv:{os.path.basename(path)}",
        })
    return rows


def _liga_mx_season_csv_games(comp_name: str) -> list[dict]:
    """Load completed Liga MX results from the latest mexstatYYYY.csv season file."""
    if comp_name != config.LIGA_MX_COMPETITION:
        return []
    path = _find_latest_liga_mx_season_file()
    if not path:
        return []
    try:
        frame = pd.read_csv(path, dtype=str)
    except Exception:
        return []
    if frame.empty:
        return []

    rows: list[dict] = []
    processed = "HomeTeam" in frame.columns and "FTHG" in frame.columns
    for row in frame.to_dict(orient="records"):
        if processed:
            home_raw = row.get("HomeTeam")
            away_raw = row.get("AwayTeam")
            result = str(row.get("FTR", "")).strip().upper()
            home_goals = row.get("FTHG")
            away_goals = row.get("FTAG")
        else:
            home_raw = row.get("Home")
            away_raw = row.get("Away")
            result = str(row.get("Res", "")).strip().upper()
            home_goals = row.get("HG")
            away_goals = row.get("AG")

        if result not in {"H", "D", "A"}:
            continue
        try:
            hs = int(float(home_goals))
            aws = int(float(away_goals))
        except (TypeError, ValueError):
            continue

        home = str(home_raw or "").strip()
        away = str(away_raw or "").strip()
        if not home or not away:
            continue

        date_raw = str(row.get("Date", "")).strip()
        match_date = ""
        if date_raw:
            parsed = pd.to_datetime(date_raw, errors="coerce", dayfirst=True)
            if pd.notna(parsed):
                match_date = parsed.strftime("%Y-%m-%d")

        rows.append({
            "competition": comp_name,
            "home_team": home,
            "away_team": away,
            "home_score": hs,
            "away_score": aws,
            "status": "post",
            "match_date": match_date,
            "source": f"liga_mx_season_csv:{os.path.basename(path)}",
        })
    return rows


def _csv_settled_games(comp_name: str) -> list[dict]:
    rows = []
    csv_paths = [
        config.GLOBAL_UPCOMING_FILE,
        config.MLS_UPCOMING_FILE,
        config.EXTRA_UPCOMING_FILE,
        config.CUP_UPCOMING_FILE,
        config.NATIONAL_UPCOMING_FILE,
        config.CUP_COMPLETED_FILE,
        config.ALL_UPCOMING_FILE,
        os.path.join(config.PROJECT_DIR, "Output", "Upcoming", "all_upcoming.csv"),
    ]
    for path in csv_paths:
        if not path or not os.path.exists(path):
            continue
        try:
            frame = pd.read_csv(path, dtype=str)
        except Exception:
            continue
        if frame.empty or "competition" not in frame.columns:
            continue
        mask = frame["competition"].astype(str).str.strip() == comp_name
        sub = frame[mask]
        for row in sub.to_dict(orient="records"):
            actual = str(row.get("actual_result", "")).strip().upper()
            if actual not in {"H", "D", "A"}:
                continue
            try:
                hs = int(float(row.get("actual_home_goals")))
                aws = int(float(row.get("actual_away_goals")))
            except (TypeError, ValueError):
                continue
            rows.append({
                "competition": comp_name,
                "home_team": str(row.get("home_team", "")).strip(),
                "away_team": str(row.get("away_team", "")).strip(),
                "home_score": hs,
                "away_score": aws,
                "status": "post",
                "round": str(row.get("round", "") or row.get("stage", "")).strip(),
                "stage": str(row.get("stage", "")).strip(),
                "group": str(row.get("group", "")).strip(),
                "match_date": str(row.get("match_date", "")).strip()[:10],
                "match_datetime_utc": str(row.get("match_datetime_utc", "")).strip(),
                "match_id": str(row.get("match_id") or "").strip(),
                "source": "csv",
            })
    return rows


def _past_games(comp_name: str) -> list[dict]:
    rows = []
    try:
        from shared import sqlite_store
        db_rows = sqlite_store.load_past_games(competition=comp_name)
        if db_rows:
            for g in db_rows:
                try:
                    hs = _score_int(g, "actual_home_goals", "home_score")
                    aws = _score_int(g, "actual_away_goals", "away_score")
                except (TypeError, ValueError):
                    continue
                rows.append({
                    "competition": comp_name,
                    "home_team": str(g.get("home_team", "")).strip(),
                    "away_team": str(g.get("away_team", "")).strip(),
                    "home_score": hs,
                    "away_score": aws,
                    "status": "post",
                    "round": str(g.get("round", "") or g.get("stage", "")).strip(),
                    "stage": str(g.get("stage", "")).strip(),
                    "group": str(g.get("group", "")).strip(),
                    "match_date": str(g.get("match_date", "")).strip()[:10],
                    "match_datetime_utc": str(g.get("match_datetime_utc", "")).strip(),
                    "match_id": str(g.get("match_id") or "").strip(),
                    "source": "past_games",
                })
            return rows
    except Exception:
        pass

    if not os.path.exists(config.PAST_GAMES_FILE):
        return rows
    try:
        with open(config.PAST_GAMES_FILE, "r", encoding="utf-8-sig") as handle:
            payload = json.load(handle)
    except Exception:
        return rows
    if not isinstance(payload, list):
        return rows
    for g in payload:
        if str(g.get("competition", "")).strip() != comp_name:
            continue
        try:
            hs = _score_int(g, "actual_home_goals", "home_score")
            aws = _score_int(g, "actual_away_goals", "away_score")
        except (TypeError, ValueError):
            continue
        rows.append({
            "competition": comp_name,
            "home_team": str(g.get("home_team", "")).strip(),
            "away_team": str(g.get("away_team", "")).strip(),
            "home_score": hs,
            "away_score": aws,
            "status": "post",
            "round": str(g.get("round", "") or g.get("stage", "")).strip(),
            "stage": str(g.get("stage", "")).strip(),
            "group": str(g.get("group", "")).strip(),
            "match_date": str(g.get("match_date", "")).strip()[:10],
            "match_datetime_utc": str(g.get("match_datetime_utc", "")).strip(),
            "match_id": str(g.get("match_id") or "").strip(),
            "source": "past_games",
        })
    return rows


def _national_csv_games(comp_name: str) -> list[dict]:
    rows = []
    if not os.path.exists(NATIONAL_MATCHES_CSV):
        return rows
    try:
        frame = pd.read_csv(NATIONAL_MATCHES_CSV, dtype=str)
    except Exception:
        return rows
    if frame.empty or "competition" not in frame.columns:
        return rows
    mask = frame["competition"].astype(str).str.strip() == comp_name
    sub = frame[mask]
    for row in sub.to_dict(orient="records"):
        status = str(row.get("status", "")).upper()
        if "FULL_TIME" not in status and "FINAL" not in status:
            continue
        try:
            hs = int(float(row.get("FTHG")))
            aws = int(float(row.get("FTAG")))
        except (TypeError, ValueError):
            continue
        stage = str(row.get("stage", "")).strip()
        rows.append({
            "competition": comp_name,
            "home_team": str(row.get("home_team", "")).strip(),
            "away_team": str(row.get("away_team", "")).strip(),
            "home_score": hs,
            "away_score": aws,
            "status": "post",
            "round": stage,
            "stage": stage,
            "match_date": str(row.get("match_date", "")).strip()[:10],
            "match_datetime_utc": str(row.get("match_datetime_utc", "")).strip(),
            "match_id": str(row.get("match_id") or "").strip(),
            "source": "national_csv",
        })
    return rows


def _world_cup_projection_games(comp_name: str) -> list[dict]:
    if comp_name != "International/World Cup" or not os.path.exists(WORLD_CUP_PROJECTION_FILE):
        return []
    rows = []
    try:
        with open(WORLD_CUP_PROJECTION_FILE, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except Exception:
        return rows
    fixtures = payload.get("group_fixtures") or []
    if not isinstance(fixtures, list):
        return rows
    for fixture in fixtures:
        if not isinstance(fixture, dict):
            continue
        actual = str(fixture.get("actual_result", "")).strip().upper()
        if actual not in {"H", "D", "A"}:
            continue
        try:
            hs = int(float(fixture.get("home_goals", fixture.get("actual_home_goals"))))
            aws = int(float(fixture.get("away_goals", fixture.get("actual_away_goals"))))
        except (TypeError, ValueError):
            continue
        group = str(fixture.get("group", "")).strip()
        rows.append({
            "competition": comp_name,
            "home_team": str(fixture.get("home_team", "")).strip(),
            "away_team": str(fixture.get("away_team", "")).strip(),
            "home_score": hs,
            "away_score": aws,
            "status": "post",
            "round": f"Group Stage - Group {group}" if group else "Group Stage",
            "stage": "group-stage",
            "group": group,
            "match_date": str(fixture.get("match_date", "")).strip()[:10],
            "match_datetime_utc": str(fixture.get("match_datetime_utc", "")).strip(),
            "source": "wc_projection",
        })
    return rows


def infer_groups_from_games(games: list[dict]) -> dict[str, str]:
    """Infer team -> group labels from completed fixtures (4-team components)."""
    graph = defaultdict(set)
    for game in games:
        home = str(game.get("home_team", "")).strip()
        away = str(game.get("away_team", "")).strip()
        if not home or not away:
            continue
        graph[home].add(away)
        graph[away].add(home)

    components = []
    seen = set()
    for team in sorted(graph):
        if team in seen:
            continue
        queue = deque([team])
        seen.add(team)
        component = []
        while queue:
            current = queue.popleft()
            component.append(current)
            for other in graph[current]:
                if other not in seen:
                    seen.add(other)
                    queue.append(other)
        components.append(sorted(component))

    labels = list("ABCDEFGHIJKL")
    team_to_group: dict[str, str] = {}
    group_idx = 0
    for component in sorted(components, key=lambda c: (len(c), c[0] if c else "")):
        if len(component) < 3:
            continue
        if group_idx >= len(labels):
            break
        label = labels[group_idx]
        group_idx += 1
        for team in component:
            team_to_group[team] = label
    return team_to_group


def load_wc_team_groups(games: list[dict] | None = None) -> dict[str, str]:
    """Return canonical team name -> group label (A-L)."""
    global _wc_group_cache
    if _wc_group_cache is not None:
        return _wc_group_cache

    team_to_group: dict[str, str] = {}
    if os.path.exists(WORLD_CUP_PROJECTION_FILE):
        try:
            with open(WORLD_CUP_PROJECTION_FILE, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
            for group_entry in payload.get("group_tables", []) or []:
                label = str(group_entry.get("group", "")).strip().upper()
                if not label:
                    continue
                for team_row in group_entry.get("teams", []) or []:
                    team = str(team_row.get("team", "")).strip()
                    if team:
                        team_to_group[team] = label
            fixtures = payload.get("group_fixtures") or []
            graph = defaultdict(set)
            for fixture in fixtures:
                if not isinstance(fixture, dict):
                    continue
                home = str(fixture.get("home_team", "")).strip()
                away = str(fixture.get("away_team", "")).strip()
                group = str(fixture.get("group", "")).strip().upper()
                if home and group:
                    team_to_group.setdefault(home, group)
                if away and group:
                    team_to_group.setdefault(away, group)
                if home and away:
                    graph[home].add(away)
                    graph[away].add(home)
            if not team_to_group and graph:
                labels = list("ABCDEFGHIJKL")
                components = []
                seen = set()
                for team in sorted(graph):
                    if team in seen:
                        continue
                    queue = deque([team])
                    seen.add(team)
                    component = []
                    while queue:
                        current = queue.popleft()
                        component.append(current)
                        for other in graph[current]:
                            if other not in seen:
                                seen.add(other)
                                queue.append(other)
                    components.append(sorted(component))
                for idx, teams in enumerate(components[: len(labels)]):
                    for team in teams:
                        team_to_group[team] = labels[idx]
        except Exception:
            pass

    if games:
        inferred = infer_groups_from_games(games)
        for team, group in inferred.items():
            team_to_group.setdefault(team, group)

    _wc_group_cache = team_to_group
    return team_to_group


def team_group_label(team_name: str, team_to_group: dict[str, str] | None = None) -> str:
    if not team_name:
        return ""
    lookup = team_to_group if team_to_group is not None else load_wc_team_groups()
    if team_name in lookup:
        return lookup[team_name]
    key = normalize_team_key(team_name)
    for name, group in lookup.items():
        if normalize_team_key(name) == key:
            return group
    return ""


def classify_match_stage(game: dict, comp_name: str, team_to_group: dict[str, str] | None = None) -> str:
    """Classify a completed match as group, knockout, or league."""
    round_name = str(game.get("round") or game.get("stage") or "").strip()
    round_lower = round_name.lower()
    group_field = str(game.get("group") or "").strip()

    if group_field:
        return "group"
    if GROUP_ROUND_RE.search(round_lower):
        return "group"

    fmt = cup_format(comp_name)

    # Leagues Cup Phase One labels often contain bare "Round N". Handle the
    # dual-league format BEFORE the generic knockout regex so Phase One stays
    # a group/table stage.
    if fmt and fmt.get("format") == "dual_league_phase_then_knockout":
        if (
            "quarter" in round_lower
            or "semi" in round_lower
            or "final" in round_lower
            or "third place" in round_lower
            or "knockout" in round_lower
        ):
            return "knockout"
        if "phase one" in round_lower or "phase 1" in round_lower:
            return "group"
        return "group"

    if KNOCKOUT_ROUND_RE.search(round_lower):
        return "knockout"

    if comp_name == "International/World Cup":
        lookup = team_to_group if team_to_group is not None else {}
        home = canonical_team_name(game.get("home_team", ""), comp_name)
        away = canonical_team_name(game.get("away_team", ""), comp_name)
        gh = team_group_label(home, lookup)
        ga = team_group_label(away, lookup)
        if gh and ga:
            return "group" if gh == ga else "knockout"
        if gh or ga:
            return "knockout"
        stage_field = str(game.get("stage") or "").lower()
        if "group" in stage_field:
            return "group"
        return "knockout"

    if fmt and fmt.get("format") == "knockout":
        return "knockout"

    if fmt and fmt.get("format") == "group_stage_then_knockout":
        lookup = team_to_group or {}
        home = str(game.get("home_team", "")).strip()
        away = str(game.get("away_team", "")).strip()
        gh = team_group_label(home, lookup) or str(game.get("home_group", "")).strip()
        ga = team_group_label(away, lookup) or str(game.get("away_group", "")).strip()
        if gh and ga:
            return "group" if gh == ga else "knockout"

    if fmt and fmt.get("format") == "league_phase_then_knockout":
        phase_blob = " ".join(
            str(game.get(key) or "")
            for key in ("round", "stage", "season_slug", "group")
        ).lower()
        if "league phase" in phase_blob or "league-phase" in phase_blob or "league_phase" in phase_blob:
            return "group"
        if KNOCKOUT_ROUND_RE.search(phase_blob) or any(
            tok in phase_blob for tok in ("qualifying", "qualification", "playoff", "play-off")
        ):
            return "knockout"
        # Live-poller rows historically stored a blank round. Those games are
        # still league-phase results unless a knockout marker is present.
        return "group"

    return "league"


def extract_group_label(game: dict, team_to_group: dict[str, str] | None = None) -> str:
    group_field = str(game.get("group") or "").strip().upper()
    if group_field:
        return group_field[:3]
    round_name = str(game.get("round") or "")
    match = GROUP_LABEL_RE.search(round_name)
    if match:
        return match.group(1).upper()
    lookup = team_to_group if team_to_group is not None else load_wc_team_groups()
    home = str(game.get("home_team", "")).strip()
    away = str(game.get("away_team", "")).strip()
    gh = team_group_label(home, lookup)
    ga = team_group_label(away, lookup)
    if gh and gh == ga:
        return gh
    return ""


def match_winner_team(game: dict) -> str | None:
    explicit = str(game.get("winner") or "").strip()
    if explicit:
        return explicit
    if str(game.get("status", "")).lower() != "post":
        return None
    try:
        hs = int(float(game.get("home_score")))
        aws = int(float(game.get("away_score")))
    except (TypeError, ValueError):
        return None
    if hs > aws:
        return str(game.get("home_team", "")).strip() or None
    if aws > hs:
        return str(game.get("away_team", "")).strip() or None
    period = str(game.get("period") or "").lower()
    if "pen" in period:
        return explicit or None
    return None


def is_domestic_league_standings_comp(comp_name: str) -> bool:
    """True for standard domestic league tables (single table, not cups/UEFA/international)."""
    base_comp, mls_view = resolve_competition_query(comp_name)
    if config.is_one_off_competition(base_comp):
        return False
    if base_comp in _UEFA_COMPETITIONS:
        return False
    if mls_view:
        return False
    if config.is_national_team_competition(base_comp):
        return False
    if cup_format(base_comp):
        return False
    if standings_layout_for(comp_name) != STANDINGS_LAYOUT_SINGLE:
        return False
    if base_comp in {
        "United States/MLS",
        "United States/NWSL",
        config.LIGA_MX_COMPETITION,
        LEAGUES_CUP_COMPETITION,
    }:
        return False
    return True


def filter_games_for_standings_competition(
    games: list[dict], comp_name: str
) -> list[dict]:
    """Drop rows whose ``competition`` does not match the standings target.

    Prevents cup/continental results mis-tagged in SQLite/CSV from changing a
    domestic league table. When ``competition`` is missing, the row is kept
    (it was already bucketed under this competition during batch load).
    """
    base_comp, _view = resolve_competition_query(comp_name)
    target = canonical_standings_competition(base_comp)
    if not target:
        return list(games or [])
    out: list[dict] = []
    for game in games or []:
        raw = str(game.get("competition") or "").strip()
        if raw:
            if canonical_standings_competition(raw) != target:
                continue
        out.append(game)
    return out


def collect_competition_games(comp_name: str) -> list[dict]:
    """Gather completed results for a competition from all historical sources.

    Uses a process-lifetime batch cache (TTL-sec) so that all source files
    are read **once** instead of once per competition — critical when the
    caller iterates over dozens of leagues.
    """
    warm_competition_games_cache()
    base_comp, _view = resolve_competition_query(comp_name)
    target = canonical_standings_competition(base_comp)
    cache = _ALL_GAMES_BY_COMPETITION or {}
    games = cache.get(target, [])
    if not games and base_comp != target:
        games = cache.get(base_comp, [])
    return filter_games_for_standings_competition(games, base_comp)


def warm_competition_games_cache(force: bool = False) -> None:
    """Ensure the batch games index is loaded (call from gunicorn worker init)."""
    global _ALL_GAMES_BY_COMPETITION, _ALL_GAMES_CACHE_TIME
    now = time.time()
    if (
        not force
        and _ALL_GAMES_BY_COMPETITION is not None
        and (now - _ALL_GAMES_CACHE_TIME) <= _ALL_GAMES_CACHE_TTL
    ):
        return
    _ALL_GAMES_BY_COMPETITION = _batch_load_all_games()
    _ALL_GAMES_CACHE_TIME = now


def filter_games_by_stage(games: list[dict], comp_name: str, stage: str) -> list[dict]:
    base_comp, _view = resolve_competition_query(comp_name)
    team_to_group = load_wc_team_groups() if base_comp == "International/World Cup" else {}
    return [g for g in games if classify_match_stage(g, base_comp, team_to_group) == stage]


def current_competition_phase(games: list[dict], comp_name: str) -> str:
    base_comp, _view = resolve_competition_query(comp_name)
    team_to_group = load_wc_team_groups() if base_comp == "International/World Cup" else {}
    stages = {classify_match_stage(g, base_comp, team_to_group) for g in games}
    if "knockout" in stages:
        return "knockout"
    if "group" in stages:
        return "group"
    return "league"


def infer_knockout_round_label(game: dict, knockout_games: list[dict], comp_name: str) -> str:
    existing = str(game.get("round") or "").strip()
    if existing and existing.lower() not in {"match", ""}:
        return existing
    count = len(knockout_games)
    if comp_name == "International/World Cup":
        if count == 1:
            return "Final"
        if count == 2:
            return "Semi-finals"
        if count <= 4:
            return "Quarter-finals"
        if count <= 8:
            return "Round of 16"
        return "Round of 32"
    if count == 1:
        return "Final"
    if count == 2:
        return "Semi-finals"
    if count <= 4:
        return "Quarter-finals"
    if count <= 8:
        return "Round of 16"
    return existing or "Knockout Round"


def annotate_knockout_rounds(matches: list[dict], comp_name: str) -> list[dict]:
    team_to_group = load_wc_team_groups(matches) if comp_name == "International/World Cup" else {}
    knockout_games = [
        g for g in matches
        if classify_match_stage(g, comp_name, team_to_group) == "knockout"
    ]
    for game in matches:
        if classify_match_stage(game, comp_name, team_to_group) != "knockout":
            continue
        round_label = infer_knockout_round_label(game, knockout_games, comp_name)
        game["round"] = round_label
    return matches


# ── Real standings layout & tiebreaker rules (canonical) ─────────────
# Built into standings_cache.json at pipeline write time. API readers always
# re-sanitize (dedupe + roster align) before serving so alias duplicates cannot ship.

STANDINGS_LAYOUT_SINGLE = "single_table"
STANDINGS_LAYOUT_MLS = "mls_conferences"
STANDINGS_LAYOUT_BELGIAN = "belgian_two_phase"
STANDINGS_LAYOUT_SCOTTISH = "scottish_split"
STANDINGS_LAYOUT_LEAGUE_PHASE = "league_phase"
STANDINGS_LAYOUT_CUP_GROUPS = "cup_groups"
STANDINGS_LAYOUT_LIGA_MX = "liga_mx_tournament"
STANDINGS_LAYOUT_LEAGUES_CUP = "leagues_cup_dual"
# Pure knockout cups (FA Cup, domestic cups, etc.) — no league/group table.
STANDINGS_LAYOUT_KNOCKOUT = "knockout_bracket"

# Cup API format styles for /api/cup-data (three main product shapes).
CUP_FORMAT_STYLE_KNOCKOUT = "knockout"
CUP_FORMAT_STYLE_TABLE_KNOCKOUT = "table_knockout"
CUP_FORMAT_STYLE_GROUP_KNOCKOUT = "group_knockout"

# Stable position-odds stage keys for cup finish depth (league-data analog).
CUP_POSITION_STAGE_WINNER = "Winner"
CUP_POSITION_STAGE_FINAL = "Final"
CUP_POSITION_STAGE_SF = "SF"
CUP_POSITION_STAGE_QF = "QF"
CUP_POSITION_STAGE_RO16 = "RO16"
CUP_POSITION_STAGE_RO32 = "RO32"
CUP_POSITION_STAGE_RO64 = "RO64"
CUP_POSITION_STAGE_PLAYOFF = "Playoff"

LEAGUES_CUP_COMPETITION = "North America/Leagues Cup"
LEAGUES_CUP_TABLE_MLS = "MLS"
LEAGUES_CUP_TABLE_LIGA_MX = "Liga MX"

# Leagues that rank tied teams by head-to-head record before goal difference.
H2H_TIEBREAKER_COMPETITIONS = frozenset({
    "Spain/La Liga",
    "Spain/La Liga 2",
    "Italy/Serie A",
    "Italy/Serie B",
    "Portugal/Liga Portugal",
    "Belgium/First Division A",
    "Turkey/Super Lig",
    config.LIGA_MX_COMPETITION,
})


def standings_layout_for(comp_name: str) -> str:
    """Return the structural layout id for real standings JSON."""
    base_comp, mls_view = resolve_competition_query(comp_name)
    if base_comp == config.LIGA_MX_COMPETITION:
        return STANDINGS_LAYOUT_LIGA_MX
    if base_comp == "United States/MLS" or mls_view:
        return STANDINGS_LAYOUT_MLS
    if base_comp == LEAGUES_CUP_COMPETITION:
        return STANDINGS_LAYOUT_LEAGUES_CUP
    if "belgium" in base_comp.lower():
        return STANDINGS_LAYOUT_BELGIAN
    if "scotland" in base_comp.lower() or "scottish" in base_comp.lower():
        return STANDINGS_LAYOUT_SCOTTISH
    if base_comp in _UEFA_COMPETITIONS:
        return STANDINGS_LAYOUT_LEAGUE_PHASE
    # Club UEFA already handled. National-team majors with groups/league-phase
    # keep tables; pure knockout cups return knockout_bracket (no table).
    fmt = cup_format(base_comp)
    if base_comp in _MAJOR_INTERNATIONAL_TABLES:
        if fmt and fmt.get("format") == "dual_league_phase_then_knockout":
            return STANDINGS_LAYOUT_LEAGUES_CUP
        if fmt and fmt.get("format") == "league_phase_then_knockout":
            return STANDINGS_LAYOUT_LEAGUE_PHASE
        if fmt and fmt.get("format") == "group_stage_then_knockout":
            return STANDINGS_LAYOUT_CUP_GROUPS
    if fmt:
        if fmt.get("format") == "dual_league_phase_then_knockout":
            return STANDINGS_LAYOUT_LEAGUES_CUP
        if fmt.get("format") == "league_phase_then_knockout":
            return STANDINGS_LAYOUT_LEAGUE_PHASE
        if fmt.get("format") == "group_stage_then_knockout":
            return STANDINGS_LAYOUT_CUP_GROUPS
        # Domestic FA Cup / Copa / Pokal / Open Cup / etc.
        return STANDINGS_LAYOUT_KNOCKOUT
    return STANDINGS_LAYOUT_SINGLE


def cup_format_style_for(comp_name: str) -> str | None:
    """Return one of the three cup-data format styles, or None if not a cup.

    Styles:
      - ``knockout`` — pure bracket (FA Cup, Copa, …)
      - ``table_knockout`` — league/dual phase table then knockout (UEFA, Leagues Cup)
      - ``group_knockout`` — group stage then knockout (WC, continental majors)
    """
    base_comp, _view = resolve_competition_query(comp_name)
    # MLS Cup is a pure knockout playoff attached to the MLS regular season.
    if base_comp == getattr(config, "MLS_CUP_COMPETITION", "United States/MLS - MLS Cup") or (
        str(comp_name or "").strip() == getattr(config, "MLS_CUP_COMPETITION", "")
    ):
        return CUP_FORMAT_STYLE_KNOCKOUT
    fmt = cup_format(base_comp)
    if not fmt and base_comp not in getattr(config, "CUP_COMPETITIONS", set()):
        if base_comp not in _MAJOR_INTERNATIONAL_TABLES and base_comp not in _UEFA_COMPETITIONS:
            return None
    raw = str((fmt or {}).get("format") or "").strip().lower()
    if raw in {"group_stage_then_knockout"}:
        return CUP_FORMAT_STYLE_GROUP_KNOCKOUT
    if raw in {
        "league_phase_then_knockout",
        "dual_league_phase_then_knockout",
    } or base_comp in _UEFA_COMPETITIONS or base_comp == LEAGUES_CUP_COMPETITION:
        return CUP_FORMAT_STYLE_TABLE_KNOCKOUT
    if raw in {"knockout", "domestic_knockout"} or fmt or base_comp in getattr(config, "CUP_COMPETITIONS", set()):
        return CUP_FORMAT_STYLE_KNOCKOUT
    if base_comp in _MAJOR_INTERNATIONAL_TABLES:
        return CUP_FORMAT_STYLE_GROUP_KNOCKOUT
    return None


def _normalize_cup_stage_key(round_name: str) -> str | None:
    """Map free-text round labels onto stable cup position-odds keys."""
    text = str(round_name or "").strip().lower()
    if not text:
        return None
    if text in {"champion", "winner", "win"}:
        return CUP_POSITION_STAGE_WINNER
    if "playoff" in text or "play-off" in text:
        return CUP_POSITION_STAGE_PLAYOFF
    if "final" in text and "semi" not in text and "quarter" not in text and "third" not in text:
        return CUP_POSITION_STAGE_FINAL
    if "semi" in text:
        return CUP_POSITION_STAGE_SF
    if "quarter" in text:
        return CUP_POSITION_STAGE_QF
    if "round of 16" in text or text in {"r16", "ro16", "last 16"}:
        return CUP_POSITION_STAGE_RO16
    if "round of 32" in text or text in {"r32", "ro32", "last 32"}:
        return CUP_POSITION_STAGE_RO32
    if "round of 64" in text or text in {"r64", "ro64", "last 64"}:
        return CUP_POSITION_STAGE_RO64
    return None


def cup_position_stages_for(comp_name: str) -> list[str]:
    """Ordered finish-depth stages for cup position_odds (Winner → deepest listed)."""
    base_comp, _view = resolve_competition_query(comp_name)
    fmt = cup_format(base_comp) or {}
    stages = list(fmt.get("knockout_rounds") or fmt.get("stages") or [])
    keys: list[str] = [CUP_POSITION_STAGE_WINNER]
    seen = {CUP_POSITION_STAGE_WINNER}
    # Always expose Final after Winner when any KO stages exist.
    ordered_defaults = [
        CUP_POSITION_STAGE_FINAL,
        CUP_POSITION_STAGE_SF,
        CUP_POSITION_STAGE_QF,
        CUP_POSITION_STAGE_RO16,
        CUP_POSITION_STAGE_RO32,
        CUP_POSITION_STAGE_RO64,
        CUP_POSITION_STAGE_PLAYOFF,
    ]
    found: set[str] = set()
    for stage in stages:
        key = _normalize_cup_stage_key(stage)
        if key and key != CUP_POSITION_STAGE_WINNER:
            found.add(key)
    # If format metadata is thin, still advertise the standard late KO ladder.
    if not found:
        found.update({
            CUP_POSITION_STAGE_FINAL,
            CUP_POSITION_STAGE_SF,
            CUP_POSITION_STAGE_QF,
            CUP_POSITION_STAGE_RO16,
        })
    for key in ordered_defaults:
        if key in found and key not in seen:
            keys.append(key)
            seen.add(key)
    return keys


def is_cup_competition(comp_name: str) -> bool:
    """True when competition should be served by /api/cup-data."""
    return cup_format_style_for(comp_name) is not None


def _liga_mx_roster_keys() -> set[str]:
    """Normalized keys for Liga MX clubs (league_teams + mapping canons)."""
    keys: set[str] = set()
    try:
        path = config.LEAGUE_TEAMS_FILE
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            for team in data.get(config.LIGA_MX_COMPETITION) or []:
                k = normalize_team_key(team)
                if k:
                    keys.add(k)
    except Exception:
        pass
    try:
        path = config.TEAM_NAME_DISPLAY_MAPPING_FILE
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as fh:
                payload = json.load(fh)
            for raw, canon in (payload.get(config.LIGA_MX_COMPETITION) or {}).items():
                for candidate in (raw, canon):
                    k = normalize_team_key(candidate)
                    if k:
                        keys.add(k)
    except Exception:
        pass
    return keys


def leagues_cup_table_side(team_name: str) -> str | None:
    """Return ``MLS`` or ``Liga MX`` for a Leagues Cup club, else None."""
    text = str(team_name or "").strip()
    if not text:
        return None
    # Explicit Inter Miami short-name guard before Serie A "Inter" collisions.
    lower = text.lower()
    if lower in {"inter", "miami", "inter miami", "inter miami cf"}:
        return LEAGUES_CUP_TABLE_MLS
    if mls_conference(text):
        return LEAGUES_CUP_TABLE_MLS
    mls_canon = canonical_team_name(text, "United States/MLS") or text
    key = normalize_team_key(mls_canon)
    for team in list(MLS_EASTERN_CONFERENCE_TEAMS) + list(MLS_WESTERN_CONFERENCE_TEAMS):
        tk = normalize_team_key(team)
        if not tk or not key:
            continue
        if key == tk or (len(key) >= 6 and (key in tk or tk in key)):
            return LEAGUES_CUP_TABLE_MLS
    liga_canon = canonical_team_name(text, config.LIGA_MX_COMPETITION) or text
    liga_key = normalize_team_key(liga_canon)
    liga_keys = _liga_mx_roster_keys()
    if liga_key and liga_key in liga_keys:
        return LEAGUES_CUP_TABLE_LIGA_MX
    # Fallback: mapped Liga MX display names often omit accents.
    if liga_key and any(liga_key == k or liga_key in k or k in liga_key for k in liga_keys if len(k) >= 4):
        return LEAGUES_CUP_TABLE_LIGA_MX
    return None


def uses_h2h_tiebreaker(comp_name: str) -> bool:
    """True when tied teams are separated by head-to-head before goal difference."""
    base_comp, _view = resolve_competition_query(comp_name)
    return base_comp in H2H_TIEBREAKER_COMPETITIONS


def active_liga_mx_tournament_label(reference_date=None) -> str:
    """Return the active short-tournament label, e.g. ``Clausura 2026``."""
    from datetime import date

    ref = reference_date or date.today()
    if ref.month >= 7:
        return f"Apertura {ref.year}"
    return f"Clausura {ref.year}"


def _liga_mx_game_tournament(game: dict) -> str | None:
    raw = str(game.get("match_date") or game.get("match_datetime_utc") or "")[:10]
    if len(raw) < 7:
        return None
    try:
        year = int(raw[:4])
        month = int(raw[5:7])
    except ValueError:
        return None
    if month >= 7:
        return f"Apertura {year}"
    return f"Clausura {year}"


def filter_games_to_liga_mx_tournament(
    games: list[dict],
    tournament_label: str | None = None,
) -> list[dict]:
    """Keep only matches belonging to the requested Liga MX short tournament."""
    label = tournament_label or active_liga_mx_tournament_label()
    return [g for g in games if _liga_mx_game_tournament(g) == label]


def competition_format_spec(comp_name: str) -> dict:
    """Machine-readable competition rules for clients (layout, tiebreakers, extras)."""
    base_comp, mls_view = resolve_competition_query(comp_name)
    layout = standings_layout_for(comp_name)
    tiebreaker = "h2h" if uses_h2h_tiebreaker(comp_name) else "gd"
    cup_fmt = cup_format(base_comp)

    spec: dict = {
        "competition": comp_name,
        "base_competition": base_comp,
        "competition_type": "cup" if cup_fmt else "league",
        "standings_layout": layout,
        "tiebreaker": tiebreaker,
        "notes": [],
        "extensions": {},
    }
    if mls_view:
        spec["mls_view"] = mls_view

    if layout == STANDINGS_LAYOUT_SINGLE:
        spec["notes"].append("Single round-robin table ranked by points, then tiebreakers.")
        spec["extensions"]["regular_season_meetings_per_pair"] = 2
        spec["notes"].append(
            "Regular season: each club plays every other club home and away "
            "((n-1)*2 games; e.g. 38 for a 20-team league)."
        )
    elif layout == STANDINGS_LAYOUT_MLS:
        spec["notes"].append(
            "Supporters Shield overall table plus separate Eastern and Western conference tables."
        )
        spec["extensions"]["playoff_format"] = "mls_cup"
        spec["extensions"]["conferences"] = ["Eastern Conference", "Western Conference"]
        spec["extensions"]["regular_season_matches"] = 34
        spec["notes"].append(
            "MLS regular season is conference-aware (~34 games), not a full league double round-robin."
        )
    elif layout == STANDINGS_LAYOUT_LIGA_MX:
        active = active_liga_mx_tournament_label()
        spec["extensions"]["active_tournament"] = active
        spec["extensions"]["tournaments_per_season"] = ["Apertura", "Clausura"]
        spec["extensions"]["regular_season_matches"] = 17
        spec["extensions"]["playoff_format"] = "liguilla"
        if active.startswith("Clausura 2026"):
            spec["extensions"]["liguilla"] = {"direct_qualifiers": 8, "play_in": None}
            spec["notes"].append(
                "Clausura 2026: top 8 qualify directly for the Liguilla (play-in removed for World Cup)."
            )
        else:
            spec["extensions"]["liguilla"] = {"direct_qualifiers": 6, "play_in": [7, 10]}
            spec["notes"].append(
                "Top 6 reach Liguilla quarter-finals; places 7–10 contest a play-in for the last two spots."
            )
        spec["notes"].append(
            "Mexico plays two independent short tournaments per year; tables show the active tournament only."
        )
    elif layout == STANDINGS_LAYOUT_BELGIAN:
        spec["notes"].append(
            "Regular season then championship / Europe / relegation playoff groups after 30 matches."
        )
        spec["extensions"]["regular_season_meetings_per_pair"] = 2
    elif layout == STANDINGS_LAYOUT_SCOTTISH:
        spec["notes"].append("Single table until 33 matches, then top-six / bottom-six split groups.")
        spec["extensions"]["regular_season_meetings_per_pair"] = 3
        spec["extensions"]["regular_season_matches_before_split"] = 33
        spec["notes"].append(
            "First phase: each club meets every other club three times (33 games for 12 clubs)."
        )
    elif layout == STANDINGS_LAYOUT_LEAGUE_PHASE:
        spec["notes"].append("Single league-phase table; top sides advance to two-legged knockout rounds.")
        spec["extensions"]["knockout"] = True
    elif layout == STANDINGS_LAYOUT_CUP_GROUPS:
        spec["notes"].append("Group-stage tables with knockout rounds for advancing teams.")
        spec["extensions"]["knockout"] = True
    elif layout == STANDINGS_LAYOUT_LEAGUES_CUP:
        spec["notes"].append(
            "Separate MLS and Liga MX Phase One tables. Every Phase One match is "
            "MLS vs Liga MX — clubs do not play within their own table."
        )
        spec["notes"].append(
            "No-draw points: 3 for a regulation win, 2 for a shootout win, 1 for a shootout loss."
        )
        spec["extensions"]["league_tables"] = [LEAGUES_CUP_TABLE_MLS, LEAGUES_CUP_TABLE_LIGA_MX]
        spec["extensions"]["advance_per_table"] = 4
        spec["extensions"]["phase_one_matches"] = 3
        spec["extensions"]["knockout"] = True
        spec["extensions"]["no_draws"] = True
    elif layout == STANDINGS_LAYOUT_KNOCKOUT:
        spec["notes"].append(
            "Knockout bracket only — this cup has no league or group table. "
            "Use projected winner / round-reach odds instead of table position odds."
        )
        spec["extensions"]["knockout"] = True
        spec["extensions"]["has_table"] = False

    if cup_fmt:
        spec["format"] = cup_fmt.get("format")
        spec["cup_format"] = cup_fmt
        style = cup_format_style_for(base_comp)
        if style:
            spec["format_style"] = style
            spec["has_table"] = style in {
                CUP_FORMAT_STYLE_TABLE_KNOCKOUT,
                CUP_FORMAT_STYLE_GROUP_KNOCKOUT,
            }
            spec["has_groups"] = style == CUP_FORMAT_STYLE_GROUP_KNOCKOUT or (
                style == CUP_FORMAT_STYLE_TABLE_KNOCKOUT
                and layout == STANDINGS_LAYOUT_LEAGUES_CUP
            )
            spec["position_stages"] = cup_position_stages_for(base_comp)

    if base_comp == "United States/NWSL":
        spec["playoff_format"] = "nwsl_playoffs"
        spec["playoff_qualifiers"] = 8
        spec["regular_season_matches"] = 26
        spec["extensions"]["playoff_format"] = "nwsl_playoffs"
        spec["extensions"]["playoff_qualifiers"] = 8
        spec["extensions"]["regular_season_matches"] = 26
        spec["notes"].append("NWSL: Top 8 clubs qualify for single-elimination playoffs. 1st place wins the NWSL Shield.")
    elif base_comp == "England/Women's Super League":
        spec["relegation_spots"] = 1
        spec["regular_season_matches"] = 22
        spec["extensions"]["relegation_spots"] = 1
        spec["extensions"]["regular_season_matches"] = 22
        spec["notes"].append("WSL: Top 3 clubs qualify for UEFA Women's Champions League; bottom club is relegated.")

    if tiebreaker == "h2h":
        spec["notes"].append("Among tied teams: head-to-head points before overall goal difference.")
    else:
        spec["notes"].append("Among tied teams: goal difference before head-to-head.")

    return spec


def expected_standings_group_names(comp_name: str) -> list[str] | None:
    """Required group names for a valid persisted table (None = flexible)."""
    base_comp, mls_view = resolve_competition_query(comp_name)
    layout = standings_layout_for(comp_name)
    if layout == STANDINGS_LAYOUT_MLS:
        if mls_view == "east":
            return ["Eastern Conference"]
        if mls_view == "west":
            return ["Western Conference"]
        if mls_view == "shield":
            return ["Supporters Shield"]
        return ["Supporters Shield", "Eastern Conference", "Western Conference"]
    if layout == STANDINGS_LAYOUT_LEAGUE_PHASE:
        return ["League Phase"]
    if layout == STANDINGS_LAYOUT_LEAGUES_CUP:
        return [LEAGUES_CUP_TABLE_MLS, LEAGUES_CUP_TABLE_LIGA_MX]
    if layout == STANDINGS_LAYOUT_BELGIAN:
        return None
    if layout == STANDINGS_LAYOUT_SCOTTISH:
        return None
    if layout == STANDINGS_LAYOUT_CUP_GROUPS:
        return None
    if layout == STANDINGS_LAYOUT_LIGA_MX:
        return None
    return ["Overall"]


def standings_shape_is_valid(cached: dict, comp_name: str) -> bool:
    """True when persisted JSON already matches the competition's required layout."""
    if not isinstance(cached, dict):
        return False
    groups = cached.get("groups") or []
    if not groups:
        return False
    names = {str(g.get("name", "")).strip() for g in groups if isinstance(g, dict)}
    if not names:
        return False
    # Reject caches that still carry duplicate team rows (ESPN + football-data
    # aliases for the same club). Force a recompute / sanitize path instead.
    for group in groups:
        if not isinstance(group, dict):
            continue
        seen_keys: set[str] = set()
        for entry in group.get("entries") or []:
            if not isinstance(entry, dict):
                continue
            team = str(entry.get("team", "")).strip()
            if not team:
                continue
            canon = canonical_team_name(team, comp_name) or team
            key = canon.lower()
            if key in seen_keys:
                return False
            seen_keys.add(key)
    layout = standings_layout_for(comp_name)
    expected = expected_standings_group_names(comp_name)
    if expected is not None:
        return set(expected).issubset(names)
    if layout == STANDINGS_LAYOUT_BELGIAN:
        return "Overall" not in names
    if layout == STANDINGS_LAYOUT_CUP_GROUPS:
        return not (len(groups) == 1 and names == {"Overall"})
    if layout == STANDINGS_LAYOUT_LIGA_MX:
        active = active_liga_mx_tournament_label()
        if "Overall" in names:
            return False
        return active in names
    return True


def package_real_standings(
    comp_name: str,
    groups: list[dict],
    source: str,
    *,
    current_phase: str | None = None,
) -> dict:
    """Assemble the canonical real-standings JSON object for persistence."""
    from datetime import datetime, timezone

    base_comp, mls_view = resolve_competition_query(comp_name)
    layout = standings_layout_for(comp_name)
    payload: dict = {
        "competition": comp_name,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "groups": groups,
        "source": source,
        "standings_layout": layout,
        "tiebreaker": "h2h" if uses_h2h_tiebreaker(comp_name) else "gd",
    }
    if mls_view:
        payload["mls_view"] = mls_view
    cup_fmt = cup_format(base_comp)
    if cup_fmt:
        payload["format"] = cup_fmt.get("format")
    if current_phase:
        payload["current_phase"] = current_phase
    if layout == STANDINGS_LAYOUT_MLS and not mls_view:
        payload["playoff_format"] = "mls_cup"
    if layout in {STANDINGS_LAYOUT_LEAGUE_PHASE, STANDINGS_LAYOUT_CUP_GROUPS} or cup_fmt:
        try:
            from knockout import _build_knockout_framework

            ko = _build_knockout_framework(base_comp)
            if ko:
                payload["knockout_rounds"] = ko
        except Exception:
            pass
    return payload


def _zero_standing_entry(team: str, rank: int) -> dict:
    return {
        "team": team,
        "rank": rank,
        "position": rank,
        "P": 0,
        "W": 0,
        "D": 0,
        "L": 0,
        "GF": 0,
        "GA": 0,
        "GD": 0,
        "Pts": 0,
    }


def _entries_from_teams(teams: list[str]) -> list[dict]:
    ordered = sorted({str(t).strip() for t in teams if str(t).strip()})
    return [_zero_standing_entry(team, idx + 1) for idx, team in enumerate(ordered)]


def build_structured_standings_groups(comp_name: str, teams: list[str]) -> list[dict]:
    """Build competition-appropriate group shells (zero points) for *teams*."""
    base_comp, mls_view = resolve_competition_query(comp_name)
    team_list = sorted({str(t).strip() for t in teams if str(t).strip()})
    if not team_list:
        return []

    layout = standings_layout_for(comp_name)

    if layout == STANDINGS_LAYOUT_MLS:
        east = [t for t in team_list if mls_conference(t) == "east"]
        west = [t for t in team_list if mls_conference(t) == "west"]
        if mls_view == "east":
            return [{"name": "Eastern Conference", "entries": _entries_from_teams(east)}]
        if mls_view == "west":
            return [{"name": "Western Conference", "entries": _entries_from_teams(west)}]
        if mls_view == "shield":
            return [{"name": "Supporters Shield", "entries": _entries_from_teams(team_list)}]
        return [
            {"name": "Supporters Shield", "entries": _entries_from_teams(team_list)},
            {"name": "Eastern Conference", "entries": _entries_from_teams(east)},
            {"name": "Western Conference", "entries": _entries_from_teams(west)},
        ]

    if layout == STANDINGS_LAYOUT_LIGA_MX:
        return [{"name": active_liga_mx_tournament_label(), "entries": _entries_from_teams(team_list)}]

    if layout == STANDINGS_LAYOUT_BELGIAN:
        return [{"name": "Regular Season", "entries": _entries_from_teams(team_list)}]

    if layout == STANDINGS_LAYOUT_SCOTTISH:
        return [{"name": "Overall", "entries": _entries_from_teams(team_list)}]

    if layout == STANDINGS_LAYOUT_LEAGUE_PHASE:
        return [{"name": "League Phase", "entries": _entries_from_teams(team_list)}]

    if layout == STANDINGS_LAYOUT_LEAGUES_CUP:
        mls_teams = [t for t in team_list if leagues_cup_table_side(t) == LEAGUES_CUP_TABLE_MLS]
        liga_teams = [t for t in team_list if leagues_cup_table_side(t) == LEAGUES_CUP_TABLE_LIGA_MX]
        return [
            {"name": LEAGUES_CUP_TABLE_MLS, "entries": _entries_from_teams(mls_teams)},
            {"name": LEAGUES_CUP_TABLE_LIGA_MX, "entries": _entries_from_teams(liga_teams)},
        ]

    if base_comp == "International/World Cup":
        fmt = cup_format(base_comp)
        team_to_group = load_wc_team_groups()
        groups_map: dict[str, list[str]] = defaultdict(list)
        unassigned: list[str] = []
        for team in team_list:
            label = team_group_label(team, team_to_group)
            if label:
                groups_map[label].append(team)
            else:
                unassigned.append(team)
        labels = list(fmt.get("group_labels") or "ABCDEFGHIJKL") if fmt else list("ABCDEFGHIJKL")
        label_idx = 0
        for team in sorted(unassigned):
            while label_idx < len(labels) and len(groups_map.get(labels[label_idx], [])) >= 4:
                label_idx += 1
            if label_idx >= len(labels):
                break
            groups_map[labels[label_idx]].append(team)
        return [
            {"name": f"Group {label}", "entries": _entries_from_teams(groups_map[label])}
            for label in sorted(groups_map)
            if groups_map[label]
        ]

    cup_fmt = cup_format(base_comp)
    if layout == STANDINGS_LAYOUT_CUP_GROUPS or (
        cup_fmt and cup_fmt.get("format") == "group_stage_then_knockout"
    ):
        group_count = int((cup_fmt or {}).get("group_count") or 0)
        if group_count > 1:
            buckets: list[list[str]] = [[] for _ in range(group_count)]
            for idx, team in enumerate(team_list):
                buckets[idx % group_count].append(team)
            labels = list("ABCDEFGHIJKL")[:group_count]
            return [
                {"name": f"Group {labels[idx]}", "entries": _entries_from_teams(buckets[idx])}
                for idx in range(group_count)
                if buckets[idx]
            ]
        # Generic group-stage cups: chunk teams into groups of four when possible.
        if len(team_list) >= 8:
            labels = list("ABCDEFGHIJKL")
            buckets = [[] for _ in range(min(len(labels), max(1, len(team_list) // 4)))]
            for idx, team in enumerate(team_list):
                buckets[idx % len(buckets)].append(team)
            return [
                {"name": f"Group {labels[idx]}", "entries": _entries_from_teams(buckets[idx])}
                for idx in range(len(buckets))
                if buckets[idx]
            ]

    return [{"name": "Overall", "entries": _entries_from_teams(team_list)}]


def _mls_roster_team_set() -> set[str]:
    """Canonical MLS club names for the current East/West conference rosters."""
    return set(MLS_EASTERN_CONFERENCE_TEAMS) | set(MLS_WESTERN_CONFERENCE_TEAMS)


def is_mls_regular_season_game(game: dict | None) -> bool:
    """True when a completed result should count toward MLS league tables.

    Excludes US Open Cup, Leagues Cup, friendlies, playoffs / MLS Cup, and any
    match involving a non-MLS club (common Open Cup contamination).
    """
    if not isinstance(game, dict):
        return False
    comp = str(game.get("competition") or "").strip()
    if comp and _MLS_NON_REGULAR_COMP_RE.search(comp):
        return False
    if comp and comp != "United States/MLS" and not comp.startswith("United States/MLS"):
        # Games explicitly tagged to another competition never count for MLS.
        if "/" in comp:
            return False

    round_blob = " ".join(
        str(game.get(key) or "")
        for key in ("round", "stage", "group", "detail", "status_detail", "league_name", "notes")
    )
    if _MLS_NON_REGULAR_ROUND_RE.search(round_blob):
        return False

    home = resolve_mls_team_name(game.get("home_team", ""))
    away = resolve_mls_team_name(game.get("away_team", ""))
    if not home or not away or home == away:
        return False
    roster = _mls_roster_team_set()
    if home not in roster or away not in roster:
        return False
    return True


def filter_mls_regular_season_games(games: list[dict] | None) -> list[dict]:
    """Drop cup / friendly / playoff / non-MLS results from an MLS game list."""
    if not games:
        return []
    return [g for g in games if is_mls_regular_season_game(g)]


def filter_games_to_active_season(
    games: list[dict],
    competition: str,
    reference_date=None,
) -> list[dict]:
    """Keep only completed games that belong to the active season window.

    European fall–spring leagues: Jul 1 of the active start year → May 31 end year
    (active start year flips on Jul 15 via ``season_calendar``).
    Calendar-year leagues: Jan 1–Dec 31 of the current calendar year.

    In Jul–Aug before the new season CSV exists, this correctly drops the prior
    season's May finales so real tables start empty (preseason).
    """
    if not games:
        return []
    try:
        import sys as _sys
        import os as _os
        _root = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
        if _root not in _sys.path:
            _sys.path.insert(0, _root)
        import season_calendar as sc
    except Exception:
        return list(games)

    base_comp, _view = resolve_competition_query(competition)
    try:
        if base_comp in _UEFA_COMPETITIONS:
            # League-phase tables start in September. July/August rows are
            # qualifying ties and must not enter the 36-team table.
            start, end = sc.european_cup_table_season_bounds(reference_date)
        else:
            start, end = sc.fixture_search_bounds(base_comp, reference_date=reference_date)
    except Exception:
        return list(games)

    start_s = start.strftime("%Y-%m-%d")
    end_s = end.strftime("%Y-%m-%d")
    out = []
    for game in games:
        md = str(game.get("match_date") or game.get("match_datetime_utc") or "")[:10]
        if len(md) < 10:
            continue
        if start_s <= md <= end_s:
            out.append(game)
    return out


def should_use_persisted_table(cached: dict | None, force_refresh: bool = False) -> bool:
    if force_refresh or not cached or not isinstance(cached, dict):
        return False
    source = str(cached.get("source", "")).lower()
    if source in {"roster", "placeholder"}:
        return False
    comp_name = str(cached.get("competition", "")).strip()
    if not comp_name:
        return False
    return standings_shape_is_valid(cached, comp_name)


# ---------------------------------------------------------------------------
# League Qualification & Relegation Zones Specification
# ---------------------------------------------------------------------------

LEAGUE_QUALIFICATION_ZONES: dict[str, list[dict]] = {
    "England/Premier League": [
        {"name": "Champions League", "short_name": "UCL", "positions": [1, 2, 3, 4], "color": "#1976D2", "type": "champions_league"},
        {"name": "Europa League", "short_name": "UEL", "positions": [5], "color": "#F57C00", "type": "europa_league"},
        {"name": "Conference League Play-offs", "short_name": "UECL", "positions": [6], "color": "#388E3C", "type": "conference_league"},
        {"name": "Relegation", "short_name": "Rel", "positions": [18, 19, 20], "color": "#D32F2F", "type": "relegation"},
    ],
    "Spain/La Liga": [
        {"name": "Champions League", "short_name": "UCL", "positions": [1, 2, 3, 4], "color": "#1976D2", "type": "champions_league"},
        {"name": "Europa League", "short_name": "UEL", "positions": [5], "color": "#F57C00", "type": "europa_league"},
        {"name": "Conference League Play-offs", "short_name": "UECL", "positions": [6], "color": "#388E3C", "type": "conference_league"},
        {"name": "Relegation", "short_name": "Rel", "positions": [18, 19, 20], "color": "#D32F2F", "type": "relegation"},
    ],
    "Italy/Serie A": [
        {"name": "Champions League", "short_name": "UCL", "positions": [1, 2, 3, 4], "color": "#1976D2", "type": "champions_league"},
        {"name": "Europa League", "short_name": "UEL", "positions": [5], "color": "#F57C00", "type": "europa_league"},
        {"name": "Conference League Play-offs", "short_name": "UECL", "positions": [6], "color": "#388E3C", "type": "conference_league"},
        {"name": "Relegation", "short_name": "Rel", "positions": [18, 19, 20], "color": "#D32F2F", "type": "relegation"},
    ],
    "Germany/Bundesliga": [
        {"name": "Champions League", "short_name": "UCL", "positions": [1, 2, 3, 4], "color": "#1976D2", "type": "champions_league"},
        {"name": "Europa League", "short_name": "UEL", "positions": [5], "color": "#F57C00", "type": "europa_league"},
        {"name": "Conference League Play-offs", "short_name": "UECL", "positions": [6], "color": "#388E3C", "type": "conference_league"},
        {"name": "Relegation Play-offs", "short_name": "Rel PO", "positions": [16], "color": "#E64A19", "type": "relegation_playoffs"},
        {"name": "Relegation", "short_name": "Rel", "positions": [17, 18], "color": "#D32F2F", "type": "relegation"},
    ],
    "France/Ligue 1": [
        {"name": "Champions League", "short_name": "UCL", "positions": [1, 2, 3], "color": "#1976D2", "type": "champions_league"},
        {"name": "Champions League Qualifiers", "short_name": "UCL Q", "positions": [4], "color": "#42A5F5", "type": "champions_league_qual"},
        {"name": "Europa League", "short_name": "UEL", "positions": [5], "color": "#F57C00", "type": "europa_league"},
        {"name": "Conference League Play-offs", "short_name": "UECL", "positions": [6], "color": "#388E3C", "type": "conference_league"},
        {"name": "Relegation Play-offs", "short_name": "Rel PO", "positions": [16], "color": "#E64A19", "type": "relegation_playoffs"},
        {"name": "Relegation", "short_name": "Rel", "positions": [17, 18], "color": "#D32F2F", "type": "relegation"},
    ],
    "Netherlands/Eredivisie": [
        {"name": "Champions League", "short_name": "UCL", "positions": [1, 2], "color": "#1976D2", "type": "champions_league"},
        {"name": "Champions League Qualifiers", "short_name": "UCL Q", "positions": [3], "color": "#42A5F5", "type": "champions_league_qual"},
        {"name": "Europa League Qualifiers", "short_name": "UEL Q", "positions": [4], "color": "#F57C00", "type": "europa_league"},
        {"name": "European Competition Play-offs", "short_name": "EC PO", "positions": [5, 6, 7, 8], "color": "#388E3C", "type": "conference_league"},
        {"name": "Relegation Play-offs", "short_name": "Rel PO", "positions": [16], "color": "#E64A19", "type": "relegation_playoffs"},
        {"name": "Relegation", "short_name": "Rel", "positions": [17, 18], "color": "#D32F2F", "type": "relegation"},
    ],
    "Portugal/Liga Portugal": [
        {"name": "Champions League", "short_name": "UCL", "positions": [1, 2], "color": "#1976D2", "type": "champions_league"},
        {"name": "Champions League Qualifiers", "short_name": "UCL Q", "positions": [3], "color": "#42A5F5", "type": "champions_league_qual"},
        {"name": "Europa League Qualifiers", "short_name": "UEL Q", "positions": [4], "color": "#F57C00", "type": "europa_league"},
        {"name": "Conference League Qualifiers", "short_name": "UECL Q", "positions": [5], "color": "#388E3C", "type": "conference_league"},
        {"name": "Relegation Play-offs", "short_name": "Rel PO", "positions": [16], "color": "#E64A19", "type": "relegation_playoffs"},
        {"name": "Relegation", "short_name": "Rel", "positions": [17, 18], "color": "#D32F2F", "type": "relegation"},
    ],
    "England/Championship": [
        {"name": "Promotion to Premier League", "short_name": "Prom", "positions": [1, 2], "color": "#2E7D32", "type": "promotion"},
        {"name": "Promotion Play-offs", "short_name": "Prom PO", "positions": [3, 4, 5, 6], "color": "#26A69A", "type": "promotion_playoffs"},
        {"name": "Relegation", "short_name": "Rel", "positions": [22, 23, 24], "color": "#D32F2F", "type": "relegation"},
    ],
    "Spain/La Liga 2": [
        {"name": "Promotion", "short_name": "Prom", "positions": [1, 2], "color": "#2E7D32", "type": "promotion"},
        {"name": "Promotion Play-offs", "short_name": "Prom PO", "positions": [3, 4, 5, 6], "color": "#26A69A", "type": "promotion_playoffs"},
        {"name": "Relegation", "short_name": "Rel", "positions": [19, 20, 21, 22], "color": "#D32F2F", "type": "relegation"},
    ],
    "Germany/Bundesliga 2": [
        {"name": "Promotion", "short_name": "Prom", "positions": [1, 2], "color": "#2E7D32", "type": "promotion"},
        {"name": "Promotion Play-offs", "short_name": "Prom PO", "positions": [3], "color": "#26A69A", "type": "promotion_playoffs"},
        {"name": "Relegation Play-offs", "short_name": "Rel PO", "positions": [16], "color": "#E64A19", "type": "relegation_playoffs"},
        {"name": "Relegation", "short_name": "Rel", "positions": [17, 18], "color": "#D32F2F", "type": "relegation"},
    ],
    "Italy/Serie B": [
        {"name": "Promotion", "short_name": "Prom", "positions": [1, 2], "color": "#2E7D32", "type": "promotion"},
        {"name": "Promotion Play-offs", "short_name": "Prom PO", "positions": [3, 4, 5, 6, 7, 8], "color": "#26A69A", "type": "promotion_playoffs"},
        {"name": "Relegation Play-outs", "short_name": "Rel PO", "positions": [16, 17], "color": "#E64A19", "type": "relegation_playoffs"},
        {"name": "Relegation", "short_name": "Rel", "positions": [18, 19, 20], "color": "#D32F2F", "type": "relegation"},
    ],
    "France/Ligue 2": [
        {"name": "Promotion", "short_name": "Prom", "positions": [1, 2], "color": "#2E7D32", "type": "promotion"},
        {"name": "Promotion Play-offs", "short_name": "Prom PO", "positions": [3, 4, 5], "color": "#26A69A", "type": "promotion_playoffs"},
        {"name": "Relegation Play-offs", "short_name": "Rel PO", "positions": [16], "color": "#E64A19", "type": "relegation_playoffs"},
        {"name": "Relegation", "short_name": "Rel", "positions": [17, 18], "color": "#D32F2F", "type": "relegation"},
    ],
    "United States/MLS": [
        {"name": "MLS Cup Playoffs (Round One)", "short_name": "Playoffs", "positions": [1, 2, 3, 4, 5, 6, 7], "color": "#1976D2", "type": "playoffs"},
        {"name": "MLS Cup Playoffs (Wildcard)", "short_name": "Wildcard", "positions": [8, 9], "color": "#0097A7", "type": "wildcard"},
    ],
    "United States/MLS - Supporters Shield Table": [
        {"name": "Supporters' Shield / CCC", "short_name": "Shield", "positions": [1], "color": "#FFA000", "type": "champions_league"},
        {"name": "Concacaf Champions Cup", "short_name": "CCC", "positions": [2, 3, 4], "color": "#1976D2", "type": "champions_league"},
    ],
    "United States/NWSL": [
        {"name": "NWSL Shield / Playoffs", "short_name": "Shield", "positions": [1], "color": "#FFA000", "type": "playoffs"},
        {"name": "NWSL Playoffs", "short_name": "Playoffs", "positions": [2, 3, 4, 5, 6, 7, 8], "color": "#1976D2", "type": "playoffs"},
    ],
    "England/Women's Super League": [
        {"name": "Champions League (Group Stage)", "short_name": "UWCL", "positions": [1], "color": "#1976D2", "type": "champions_league"},
        {"name": "Champions League (Qualifiers)", "short_name": "UWCL Q", "positions": [2, 3], "color": "#42A5F5", "type": "champions_league_qual"},
        # 14 clubs from 2026-27 (was 12): bottom club relegated.
        {"name": "Relegation", "short_name": "Rel", "positions": [14], "color": "#D32F2F", "type": "relegation"},
    ],
    "Mexico/Liga MX": [
        {"name": "Liguilla (Quarterfinals)", "short_name": "Liguilla", "positions": [1, 2, 3, 4, 5, 6], "color": "#1976D2", "type": "playoffs"},
        {"name": "Play-in", "short_name": "Play-in", "positions": [7, 8, 9, 10], "color": "#0097A7", "type": "wildcard"},
    ],
    "Europe/Champions League": [
        {"name": "Round of 16 (Direct)", "short_name": "R16", "positions": list(range(1, 9)), "color": "#1976D2", "type": "round_of_16"},
        {"name": "Knockout Phase Play-offs", "short_name": "Play-offs", "positions": list(range(9, 25)), "color": "#F57C00", "type": "playoffs"},
        {"name": "Eliminated", "short_name": "Elim", "positions": list(range(25, 37)), "color": "#757575", "type": "elimination"},
    ],
    "Europe/Europa League": [
        {"name": "Round of 16 (Direct)", "short_name": "R16", "positions": list(range(1, 9)), "color": "#F57C00", "type": "round_of_16"},
        {"name": "Knockout Phase Play-offs", "short_name": "Play-offs", "positions": list(range(9, 25)), "color": "#FFA000", "type": "playoffs"},
        {"name": "Eliminated", "short_name": "Elim", "positions": list(range(25, 37)), "color": "#757575", "type": "elimination"},
    ],
    "Europe/Conference League": [
        {"name": "Round of 16 (Direct)", "short_name": "R16", "positions": list(range(1, 9)), "color": "#388E3C", "type": "round_of_16"},
        {"name": "Knockout Phase Play-offs", "short_name": "Play-offs", "positions": list(range(9, 25)), "color": "#26A69A", "type": "playoffs"},
        {"name": "Eliminated", "short_name": "Elim", "positions": list(range(25, 37)), "color": "#757575", "type": "elimination"},
    ],
    "Brazil/Brasileirão": [
        {"name": "Copa Libertadores", "short_name": "Libertadores", "positions": [1, 2, 3, 4], "color": "#FFA000", "type": "libertadores"},
        {"name": "Copa Libertadores Qualifiers", "short_name": "Libertadores Q", "positions": [5, 6], "color": "#FFD54F", "type": "libertadores_qual"},
        {"name": "Copa Sudamericana", "short_name": "Sudamericana", "positions": [7, 8, 9, 10, 11, 12], "color": "#1976D2", "type": "sudamericana"},
        {"name": "Relegation", "short_name": "Rel", "positions": [17, 18, 19, 20], "color": "#D32F2F", "type": "relegation"},
    ],
    "Japan/J1 League": [
        {"name": "AFC Champions League Elite", "short_name": "ACLE", "positions": [1, 2], "color": "#1976D2", "type": "afc_champions_league"},
        {"name": "AFC Champions League 2", "short_name": "ACL2", "positions": [3], "color": "#42A5F5", "type": "afc_champions_league"},
        {"name": "Relegation", "short_name": "Rel", "positions": [18, 19, 20], "color": "#D32F2F", "type": "relegation"},
    ],
    "Scotland/Premiership": [
        {"name": "Championship Group", "short_name": "Champ", "positions": [1, 2, 3, 4, 5, 6], "color": "#1976D2", "type": "championship_group"},
        {"name": "Relegation Group", "short_name": "Rel Grp", "positions": [7, 8, 9, 10, 11, 12], "color": "#E64A19", "type": "relegation_group"},
    ],
    "Turkey/Super Lig": [
        {"name": "Champions League Qualifiers", "short_name": "UCL Q", "positions": [1, 2], "color": "#1976D2", "type": "champions_league_qual"},
        {"name": "Europa League Qualifiers", "short_name": "UEL Q", "positions": [3], "color": "#F57C00", "type": "europa_league"},
        {"name": "Conference League Qualifiers", "short_name": "UECL Q", "positions": [4], "color": "#388E3C", "type": "conference_league"},
        {"name": "Relegation", "short_name": "Rel", "positions": [16, 17, 18, 19], "color": "#D32F2F", "type": "relegation"},
    ],
    "Belgium/First Division A": [
        {"name": "Champions' Play-offs", "short_name": "Champ PO", "positions": [1, 2, 3, 4, 5, 6], "color": "#1976D2", "type": "championship_group"},
        {"name": "Europe Play-offs", "short_name": "Europe PO", "positions": [7, 8, 9, 10, 11, 12], "color": "#388E3C", "type": "conference_league"},
        {"name": "Relegation Play-offs", "short_name": "Rel PO", "positions": [13, 14, 15, 16], "color": "#D32F2F", "type": "relegation_playoffs"},
    ],
    "Austria/Bundesliga": [
        {"name": "Championship Round", "short_name": "Champ", "positions": [1, 2, 3, 4, 5, 6], "color": "#1976D2", "type": "championship_group"},
        {"name": "Relegation Round", "short_name": "Rel Grp", "positions": [7, 8, 9, 10, 11, 12], "color": "#E64A19", "type": "relegation_group"},
    ],
    "Greece/Super League": [
        {"name": "Championship Round", "short_name": "Champ", "positions": [1, 2, 3, 4, 5, 6], "color": "#1976D2", "type": "championship_group"},
        {"name": "Relegation Round", "short_name": "Rel Grp", "positions": [7, 8, 9, 10, 11, 12, 13, 14], "color": "#E64A19", "type": "relegation_group"},
    ],
    "Norway/Eliteserien": [
        {"name": "Champions League Qualifiers", "short_name": "UCL Q", "positions": [1], "color": "#1976D2", "type": "champions_league_qual"},
        {"name": "Conference League Qualifiers", "short_name": "UECL Q", "positions": [2, 3], "color": "#388E3C", "type": "conference_league"},
        {"name": "Relegation Play-offs", "short_name": "Rel PO", "positions": [14], "color": "#E64A19", "type": "relegation_playoffs"},
        {"name": "Relegation", "short_name": "Rel", "positions": [15, 16], "color": "#D32F2F", "type": "relegation"},
    ],
    "Sweden/Allsvenskan": [
        {"name": "Champions League Qualifiers", "short_name": "UCL Q", "positions": [1], "color": "#1976D2", "type": "champions_league_qual"},
        {"name": "Conference League Qualifiers", "short_name": "UECL Q", "positions": [2, 3], "color": "#388E3C", "type": "conference_league"},
        {"name": "Relegation Play-offs", "short_name": "Rel PO", "positions": [14], "color": "#E64A19", "type": "relegation_playoffs"},
        {"name": "Relegation", "short_name": "Rel", "positions": [15, 16], "color": "#D32F2F", "type": "relegation"},
    ],
    "Poland/Ekstraklasa": [
        {"name": "Champions League Qualifiers", "short_name": "UCL Q", "positions": [1], "color": "#1976D2", "type": "champions_league_qual"},
        {"name": "Conference League Qualifiers", "short_name": "UECL Q", "positions": [2, 3], "color": "#388E3C", "type": "conference_league"},
        {"name": "Relegation", "short_name": "Rel", "positions": [16, 17, 18], "color": "#D32F2F", "type": "relegation"},
    ],
}


def get_league_qualification_zones(comp_name: str) -> list[dict]:
    """Return qualification and relegation zones for a competition."""
    if not comp_name:
        return []
    base_comp, view = resolve_competition_query(comp_name)

    # Handle MLS view variations
    if base_comp == "United States/MLS":
        if view == "shield" or "Supporters Shield" in comp_name:
            zones = LEAGUE_QUALIFICATION_ZONES.get("United States/MLS - Supporters Shield Table")
        else:
            zones = LEAGUE_QUALIFICATION_ZONES.get("United States/MLS")
        if zones:
            import copy
            return copy.deepcopy(zones)

    zones = LEAGUE_QUALIFICATION_ZONES.get(comp_name) or LEAGUE_QUALIFICATION_ZONES.get(base_comp)
    if not zones:
        comp_clean = (
            comp_name.replace("ü", "u")
            .replace("ã", "a")
            .replace("é", "e")
            .replace("í", "i")
        )
        base_clean = (
            base_comp.replace("ü", "u")
            .replace("ã", "a")
            .replace("é", "e")
            .replace("í", "i")
        )
        zones = LEAGUE_QUALIFICATION_ZONES.get(comp_clean) or LEAGUE_QUALIFICATION_ZONES.get(base_clean)

    if zones:
        import copy
        return copy.deepcopy(zones)
    return []


def get_qualification_for_position(
    comp_name: str,
    position: int | None,
    group_name: str | None = None,
) -> dict | None:
    """Return qualification badge metadata for a team's position in a competition/group."""
    if position is None:
        return None
    try:
        pos = int(position)
    except (ValueError, TypeError):
        return None

    query = comp_name
    if group_name and "Supporters Shield" in group_name:
        query = "United States/MLS - Supporters Shield Table"
    elif group_name and ("Eastern Conference" in group_name or "Western Conference" in group_name):
        query = "United States/MLS"

    zones = get_league_qualification_zones(query)
    for zone in zones:
        if pos in zone.get("positions", []):
            return {
                "name": zone["name"],
                "short_name": zone.get("short_name", zone["name"]),
                "color": zone.get("color", "#1976D2"),
                "type": zone.get("type", "qualification"),
            }
    return None
