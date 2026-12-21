"""Attach ESPN match ids to upcoming fixtures for the insights window.

``/api/upcoming`` previously received an ESPN ``match_id`` only when the live
poller already had that game in memory — effectively today's slate (plus
tomorrow after noon). Predicted fixtures from today through seven days ahead
now carry the same match-overview fields as ``/api/match``; clients also need
the ESPN id on those rows so the match screen can open by ``match_id``.

football-data fixtures sometimes land with a midnight-UTC placeholder kickoff.
That stores the UTC calendar date, while ``sync_key`` uses the Eastern date
(7:00 PM ET the previous evening). Those rows miss the real kickoff, sit on
the wrong day, and never match the live board. When ESPN has the same clubs
nearby, the row is moved onto ESPN's Eastern date and kickoff.
"""

from __future__ import annotations

import os
import sys
import threading
import time
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import config
from competition_rules import canonical_team_name, make_match_sync_key, _clean_team_slug

# Same span as match insights: today (ET) through seven days ahead.
MATCH_KEY_WINDOW_DAYS = 7
# Placeholder rows can be stored a day or two off the real Eastern date.
_PLACEHOLDER_SLACK_DAYS = 3
_CACHE_TTL_SECONDS = 300

_cache_lock = threading.Lock()
_event_cache: dict[tuple[str, str, str], tuple[float, list[dict]]] = {}


def _today_et() -> date:
    try:
        return datetime.now(ZoneInfo("America/New_York")).date()
    except Exception:
        return datetime.now().date()


def _under_test_runner() -> bool:
    if "pytest" in sys.modules or "_pytest" in sys.modules:
        return True
    main = sys.modules.get("__main__")
    main_file = str(getattr(main, "__file__", "") or "")
    return main_file.endswith("unittest/__main__.py") or os.path.basename(main_file).startswith("test_")


def _row_date(row: dict) -> date | None:
    raw = str(row.get("match_date_iso") or row.get("match_date") or "").strip()
    if len(raw) >= 10 and raw[4:5] == "-" and raw[7:8] == "-":
        try:
            return datetime.strptime(raw[:10], "%Y-%m-%d").date()
        except ValueError:
            return None
    return None


def _espn_id_for_competition(competition: str) -> str:
    comp = str(competition or "").strip()
    if not comp:
        return ""
    live = config.resolve_live_competition(comp) or comp
    return str(config.LIVE_SCORE_COMPETITIONS.get(live) or config.LIVE_SCORE_COMPETITIONS.get(comp) or "").strip()


def _team_slug(name: str, competition: str) -> str:
    canon = canonical_team_name(name, competition) or str(name or "")
    return _clean_team_slug(canon)


def _slugs_match(left: str, right: str) -> bool:
    if not left or not right:
        return False
    if left == right:
        return True
    # Cup names often differ by a suffix ("nancy" vs "nancylorraine").
    if len(left) >= 4 and len(right) >= 4 and (left in right or right in left):
        return True
    return False


def is_placeholder_kickoff(row: dict) -> bool:
    """True when the stored kickoff is a date-only midnight UTC placeholder."""
    utc = str(row.get("match_datetime_utc") or row.get("kickoff_utc") or "").strip()
    utc_norm = utc.replace("Z", "+00:00")
    if "T00:00:00" in utc_norm:
        return True
    match_day = str(row.get("match_date_iso") or row.get("match_date") or "")[:10]
    sync = str(row.get("sync_key") or "").strip()
    if match_day and sync and sync[:10] != match_day and sync[4:5] == "-":
        return True
    if not utc and not str(row.get("match_datetime_et") or "").strip():
        return True
    return False


def _parse_espn_events(raw_events: list) -> list[dict]:
    from espn_parser import _parse_espn_live_event

    parsed = []
    for event in raw_events or []:
        if not isinstance(event, dict):
            continue
        # Already-parsed fixtures (tests) carry match_id + home_team.
        if event.get("match_id") and event.get("home_team") and "competitions" not in event:
            parsed.append(dict(event))
            continue
        game = _parse_espn_live_event(event)
        if game:
            parsed.append(game)
    return parsed


def _fetch_events(espn_id: str, start: date, end: date) -> list[dict]:
    key = (espn_id, start.isoformat(), end.isoformat())
    now = time.time()
    with _cache_lock:
        hit = _event_cache.get(key)
        if hit and now - hit[0] < _CACHE_TTL_SECONDS:
            return [dict(g) for g in hit[1]]
    try:
        from shared import espn_api_cache

        raw = espn_api_cache.fetch_scoreboard_range(
            espn_id,
            start,
            end,
            include_default=True,
            force_all_days=True,
        ) or []
    except Exception:
        raw = []
    parsed = _parse_espn_events(raw)
    with _cache_lock:
        _event_cache[key] = (now, parsed)
    return [dict(g) for g in parsed]


def _game_et_date(game: dict) -> date | None:
    raw = str(game.get("match_date") or "").strip()
    if len(raw) >= 10 and raw[4:5] == "-":
        try:
            return datetime.strptime(raw[:10], "%Y-%m-%d").date()
        except ValueError:
            pass
    kickoff = str(game.get("kickoff_utc") or game.get("match_datetime_utc") or "").strip()
    if not kickoff:
        return None
    try:
        dt = datetime.fromisoformat(kickoff.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ZoneInfo("UTC"))
        return dt.astimezone(ZoneInfo("America/New_York")).date()
    except ValueError:
        return None


def _index_games(games: list[dict], competition: str) -> dict[str, list[dict]]:
    by_id: dict[str, list[dict]] = {}
    for game in games:
        mid = str(game.get("match_id") or "").strip()
        if mid:
            by_id.setdefault(mid, []).append(game)
        game["_home_slug"] = _team_slug(game.get("home_team"), competition)
        game["_away_slug"] = _team_slug(game.get("away_team"), competition)
    return by_id


def _pair_candidates(row: dict, games: list[dict], competition: str) -> list[dict]:
    home = _team_slug(row.get("canonical_home_team") or row.get("home_team"), competition)
    away = _team_slug(row.get("canonical_away_team") or row.get("away_team"), competition)
    if not home or not away:
        return []
    hits = []
    for game in games:
        gh = game.get("_home_slug") or ""
        ga = game.get("_away_slug") or ""
        if _slugs_match(home, gh) and _slugs_match(away, ga):
            hits.append(game)
    return hits


def _pick_game(row: dict, games: list[dict], competition: str, by_id: dict[str, list[dict]]) -> dict | None:
    mid = str(row.get("match_id") or "").strip()
    if mid and mid in by_id:
        return by_id[mid][0]
    candidates = _pair_candidates(row, games, competition)
    if not candidates:
        return None
    row_day = _row_date(row)
    same_day = [g for g in candidates if row_day and _game_et_date(g) == row_day]
    if len(same_day) == 1:
        return same_day[0]
    if len(same_day) > 1:
        return same_day[0]
    placeholder = is_placeholder_kickoff(row)
    if not placeholder and row_day:
        near = []
        for game in candidates:
            gd = _game_et_date(game)
            if gd and abs((gd - row_day).days) <= 1:
                near.append(game)
        if len(near) == 1:
            return near[0]
        return None
    if not row_day:
        return candidates[0] if len(candidates) == 1 else None
    ranked = []
    for game in candidates:
        gd = _game_et_date(game)
        if gd is None:
            continue
        delta = abs((gd - row_day).days)
        if delta <= _PLACEHOLDER_SLACK_DAYS:
            ranked.append((delta, game))
    if not ranked:
        return None
    ranked.sort(key=lambda item: item[0])
    best = ranked[0][0]
    closest = [game for delta, game in ranked if delta == best]
    if len(closest) == 1:
        return closest[0]
    return None


def _apply_schedule(row: dict, game: dict, competition: str) -> None:
    kickoff = str(game.get("kickoff_utc") or "").strip()
    et_stamp = str(game.get("match_datetime_et") or "").strip()
    et_day = _game_et_date(game)
    if et_day:
        iso = et_day.isoformat()
        row["match_date"] = iso
        row["match_date_iso"] = iso
        try:
            row["weekday"] = et_day.strftime("%A")
            row["date_label"] = et_day.strftime("%B %d, %Y")
        except Exception:
            row["date_label"] = iso
    if kickoff:
        row["match_datetime_utc"] = kickoff
        row["kickoff_utc"] = kickoff
    if et_stamp:
        row["match_datetime_et"] = et_stamp
        try:
            et_dt = datetime.fromisoformat(et_stamp)
            row["time_label"] = et_dt.strftime("%I:%M %p ET").lstrip("0")
        except ValueError:
            pass
    home = row.get("canonical_home_team") or row.get("home_team")
    away = row.get("canonical_away_team") or row.get("away_team")
    row["sync_key"] = make_match_sync_key(
        row.get("match_date_iso") or row.get("match_datetime_et"),
        competition,
        home,
        away,
    )


def _apply_espn_game(row: dict, game: dict, competition: str) -> None:
    mid = str(game.get("match_id") or "").strip()
    existing_id = str(row.get("match_id") or "").strip()
    if mid and not existing_id:
        row["match_id"] = mid
    row_day = _row_date(row)
    game_day = _game_et_date(game)
    date_mismatch = bool(row_day and game_day and row_day != game_day)
    if is_placeholder_kickoff(row) or date_mismatch or not str(row.get("match_datetime_utc") or "").strip():
        _apply_schedule(row, game, competition)
    elif not str(row.get("match_datetime_et") or "").strip() and game.get("match_datetime_et"):
        row["match_datetime_et"] = game.get("match_datetime_et")

    status = str(game.get("status") or "").strip().lower()
    if status in {"in", "post", "pre"} and row.get("live_status") in (None, "", "scheduled"):
        try:
            from predictions import _apply_live_scores_to_row, _live_updates_eligible

            eligible = bool(row.get("live_updates_eligible"))
            if "live_updates_eligible" not in row:
                eligible = _live_updates_eligible(competition, schedule_only=bool(row.get("schedule_only")))
            _apply_live_scores_to_row(row, game, eligible, competition)
            # Live overlay copies the ESPN id; keep a previously stored id.
            if existing_id:
                row["match_id"] = existing_id
        except Exception:
            if status == "post":
                row["live_status"] = "final"
            elif status:
                row["live_status"] = status


def attach_upcoming_espn_match_keys(
    rows: list[dict],
    *,
    window_days: int = MATCH_KEY_WINDOW_DAYS,
    events_by_espn_id: dict[str, list[dict]] | None = None,
) -> list[dict]:
    """Attach ESPN ``match_id`` values for fixtures in the seven-day ET window.

    ``events_by_espn_id`` injects already-fetched scoreboard events (tests).
    Under the unit-test runner the network fetch is skipped unless events are
    injected, so existing API tests stay offline.
    """
    if not rows:
        return rows
    today = _today_et()
    window_end = today + timedelta(days=int(window_days))
    fetch_start = today - timedelta(days=_PLACEHOLDER_SLACK_DAYS)
    fetch_end = window_end + timedelta(days=_PLACEHOLDER_SLACK_DAYS)

    targets: list[dict] = []
    espn_ids: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        row_day = _row_date(row)
        if row_day is None:
            continue
        in_window = today <= row_day <= window_end
        near_placeholder = is_placeholder_kickoff(row) and fetch_start <= row_day <= fetch_end
        if not in_window and not near_placeholder:
            continue
        espn_id = _espn_id_for_competition(row.get("competition"))
        if not espn_id:
            continue
        targets.append(row)
        espn_ids.add(espn_id)

    if not targets:
        return rows

    fetched: dict[str, list[dict]] = {}
    if events_by_espn_id is not None:
        for espn_id in espn_ids:
            fetched[espn_id] = _parse_espn_events(events_by_espn_id.get(espn_id) or [])
    elif _under_test_runner() and os.environ.get("BTS_ENABLE_ESPN_MATCH_KEYS") != "1":
        return rows
    else:
        for espn_id in sorted(espn_ids):
            fetched[espn_id] = _fetch_events(espn_id, fetch_start, fetch_end)

    games_by_comp: dict[str, list[dict]] = {}
    index_by_comp: dict[str, dict[str, list[dict]]] = {}
    for row in targets:
        competition = str(row.get("competition") or "").strip()
        espn_id = _espn_id_for_competition(competition)
        if competition not in games_by_comp:
            games = [dict(g) for g in fetched.get(espn_id) or []]
            games_by_comp[competition] = games
            index_by_comp[competition] = _index_games(games, competition)
        game = _pick_game(row, games_by_comp[competition], competition, index_by_comp[competition])
        if game:
            _apply_espn_game(row, game, competition)
    return rows
