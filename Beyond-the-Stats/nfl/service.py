"""On-demand NFL refresh, training, matchup odds, and season tables."""
from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Optional

from nfl import ingest, model, store
from nfl.odds import odds_from_probability
from nfl.paths import nfl_model_file, nfl_store_file
from nfl.season import build_tables
from nfl.teams import resolve_team

_LOCK = threading.Lock()
_TABLE_CACHE: dict = {}
_SUMMARY_CACHE: dict = {}
_LEADER_CACHE: dict = {}
_TOTALS_CACHE: dict = {}


def clear_table_cache() -> None:
    _TABLE_CACHE.clear()
    _SUMMARY_CACHE.clear()
    _LEADER_CACHE.clear()
    _TOTALS_CACHE.clear()
    from nfl.history import clear_history_cache

    clear_history_cache()


def train_on_demand(*, force: bool = True, refresh: bool = True) -> dict:
    """Refresh nflverse files when needed, then train the NFL model."""
    with _LOCK:
        ingest_result = None
        if refresh:
            ingest_result = ingest.ensure_historical_data()
        trained = model.train_model(force=force)
        clear_table_cache()
        return {
            "ok": True,
            "ingest": None
            if ingest_result is None
            else {
                "downloaded": ingest_result.get("downloaded"),
                "skipped": ingest_result.get("skipped"),
                "counts": ingest_result.get("counts"),
            },
            "train": trained,
        }


def nfl_status() -> dict:
    store_path = nfl_store_file()
    model_path = nfl_model_file()
    payload = {
        "ok": True,
        "store": str(store_path),
        "model": str(model_path),
        "model_ready": model_path.is_file(),
        "counts": {},
        "last_ingest_utc": None,
        "metrics": None,
        "trained_at_utc": None,
    }
    if store_path.is_file():
        conn = store.connect(store_path)
        try:
            payload["counts"] = store.table_counts(conn)
            payload["last_ingest_utc"] = store.get_meta(conn, "last_ingest_utc")
            payload["season"] = ingest.current_nfl_season()
        finally:
            conn.close()
    if model_path.is_file():
        import joblib

        bundle = joblib.load(model_path)
        payload["metrics"] = bundle.get("metrics")
        payload["trained_at_utc"] = bundle.get("trained_at_utc")
    return payload


def matchup_odds(team_a: str, team_b: str, *, home: Optional[str] = None) -> dict:
    first = resolve_team(team_a)
    second = resolve_team(team_b)
    if first == second:
        raise ValueError("Choose two different teams")
    home_team, away_team, scheduled = _resolve_home_away(first, second, home)
    prediction = model.predict_home_win(home_team, away_team, scheduled=scheduled)
    return {
        "ok": True,
        "home_team": home_team,
        "away_team": away_team,
        "scheduled": scheduled,
        "home": odds_from_probability(prediction["prob_home_win"]),
        "away": odds_from_probability(prediction["prob_away_win"]),
        "features": prediction["features"],
        "home_qb": prediction.get("home_qb"),
        "away_qb": prediction.get("away_qb"),
        "home_profile": prediction.get("home_profile"),
        "away_profile": prediction.get("away_profile"),
        "season_decay": prediction.get("season_decay"),
    }


def team_report(team: str) -> dict:
    abbr = resolve_team(team)
    season = ingest.current_nfl_season()
    conn = store.connect()
    try:
        games = store.load_games(conn)
        team_weeks = store.load_team_week_index(conn)
        qb_weeks = store.load_qb_week_index(conn)
        injuries = store.load_injury_index(conn)
        latest = conn.execute(
            """
            SELECT season, week, home_team, away_team, home_qb_id, away_qb_id,
                   home_qb_name, away_qb_name, home_score, away_score
            FROM nfl_games
            WHERE season = ? AND (home_team = ? OR away_team = ?)
            ORDER BY
                CASE WHEN home_score IS NULL OR away_score IS NULL THEN 0 ELSE 1 END,
                CASE WHEN COALESCE(home_qb_id, '') != '' AND COALESCE(away_qb_id, '') != '' THEN 0 ELSE 1 END,
                CASE WHEN home_score IS NULL OR away_score IS NULL THEN week ELSE -week END
            LIMIT 1
            """,
            (season, abbr, abbr),
        ).fetchone()
    finally:
        conn.close()
    game = dict(latest) if latest is not None else {}
    side = "home" if game.get("home_team") == abbr else "away"
    opponent = game.get("away_team") if side == "home" else game.get("home_team")
    snapshot = features_for_team(
        games,
        team_weeks,
        qb_weeks,
        injuries,
        team=abbr,
        opponent=opponent or abbr,
        game=game,
        side=side,
    )
    return team_page(team)


def nfl_team_abbr(team: str) -> str | None:
    """Return the NFL abbreviation when the name is an NFL club."""
    try:
        return resolve_team(team)
    except ValueError:
        return None


def team_page(team: str) -> dict:
    """Display payload for an NFL team page: standing, stats, players, games, and odds."""
    from nfl.season import build_real_tables
    from nfl.teams import team_info

    abbr = resolve_team(team)
    info = team_info(abbr)
    season = ingest.current_nfl_season()
    summary = team_summaries(season).get(abbr) or {}
    standing = {}
    division_table = []
    real = build_real_tables()
    for row in real.get("overall") or []:
        if row.get("team") == abbr:
            standing = row
            break
    conference = ((real.get("conferences") or {}).get(info["conference"]) or {})
    division_table = ((conference.get("divisions") or {}).get(info["division"]) or [])
    recent, upcoming = _team_schedule(abbr, season)
    next_game = upcoming[0] if upcoming else None
    if next_game and next_game.get("opponent"):
        try:
            next_game = dict(next_game)
            next_game["matchup"] = matchup_odds(abbr, next_game["opponent"])
        except Exception:
            pass
    odds = None
    projected = None
    try:
        tables = season_tables(runs=None)
        odds = next((row for row in tables.get("playoff_odds") or [] if row.get("team") == abbr), None)
        projected_row = next(
            (row for row in ((tables.get("projected") or {}).get("overall") or []) if row.get("team") == abbr),
            None,
        )
        if projected_row:
            projected = {
                "projected_wins": projected_row.get("projected_wins", projected_row.get("expected_wins")),
                "projected_losses": projected_row.get("projected_losses", projected_row.get("expected_losses")),
                "projected_ties": projected_row.get("projected_ties", projected_row.get("expected_ties")),
                "projected_record": projected_row.get("projected_record"),
                "bye_pct": projected_row.get("bye_pct"),
                "division_table": _division_rows(tables.get("projected"), info["conference"], info["division"]),
            }
    except Exception:
        odds = None
    return {
        "ok": True,
        "sport": "nfl",
        "season": season,
        "team": abbr,
        "name": info["name"],
        "conference": info["conference"],
        "division": info["division"],
        "standing": standing,
        "division_table": division_table,
        "profile": summary.get("profile") or {},
        "qb": summary.get("qb") or {},
        "players": summary.get("players") or {},
        "recent_games": recent,
        "upcoming_games": upcoming,
        "next_game": next_game,
        "odds": odds,
        "projected": projected,
    }


def _team_schedule(team: str, season: int) -> tuple[list[dict], list[dict]]:
    conn = store.connect()
    try:
        rows = conn.execute(
            """
            SELECT game_id, season, week, gameday, home_team, away_team, home_score, away_score,
                   home_qb_name, away_qb_name
            FROM nfl_games
            WHERE season = ? AND game_type = 'REG' AND (home_team = ? OR away_team = ?)
            ORDER BY gameday, week, game_id
            """,
            (int(season), team, team),
        ).fetchall()
    finally:
        conn.close()
    recent = []
    upcoming = []
    for row in rows:
        game = dict(row)
        home = game["home_team"] == team
        opponent = game["away_team"] if home else game["home_team"]
        scored = game["home_score"] is not None and game["away_score"] is not None
        item = {
            "game_id": game["game_id"],
            "week": game["week"],
            "gameday": game["gameday"],
            "opponent": opponent,
            "home": home,
            "home_team": game["home_team"],
            "away_team": game["away_team"],
            "team_score": game["home_score"] if home else game["away_score"],
            "opponent_score": game["away_score"] if home else game["home_score"],
            "qb": game["home_qb_name"] if home else game["away_qb_name"],
        }
        if scored:
            if item["team_score"] > item["opponent_score"]:
                item["result"] = "W"
            elif item["team_score"] < item["opponent_score"]:
                item["result"] = "L"
            else:
                item["result"] = "T"
            recent.append(item)
        else:
            upcoming.append(item)
    return recent[-8:], upcoming


def features_for_team(games, team_weeks, qb_weeks, injuries, *, team, opponent, game, side) -> dict:
    from nfl.features import features_for_matchup

    home = team if side == "home" else opponent
    away = opponent if side == "home" else team
    row = features_for_matchup(
        games,
        team_weeks,
        home_team=home,
        away_team=away,
        qb_weeks=qb_weeks,
        injuries=injuries,
        home_qb_id=str(game.get("home_qb_id") or ""),
        away_qb_id=str(game.get("away_qb_id") or ""),
        home_qb_name=str(game.get("home_qb_name") or ""),
        away_qb_name=str(game.get("away_qb_name") or ""),
        season=game.get("season") or None,
        week=game.get("week"),
    )
    profile = row["home_profile"] if side == "home" else row["away_profile"]
    qb = row["home_qb"] if side == "home" else row["away_qb"]
    return {"team": team, "profile": profile, "qb": qb, "next_game": game or None}


def real_standings() -> dict:
    """Live real tables plus team profiles, quarterbacks, and player leaders."""
    from nfl.season import build_real_tables

    payload = build_real_tables()
    season = int(payload["season"])
    payload["teams"] = team_summaries(season)
    payload["player_leaders"] = player_leaders(season)
    return payload


def projected_tables(*, runs: int | None = None) -> dict:
    tables = _with_division_tables(season_tables(runs=runs))
    projected = tables.get("projected") or {}
    return {
        "ok": True,
        "season": tables.get("season"),
        "simulation_runs": tables.get("simulation_runs"),
        "remaining_games": tables.get("remaining_games"),
        "real": tables.get("real"),
        "projected": projected,
        "conferences": projected.get("conferences"),
        "overall": projected.get("overall"),
        "divisions": projected.get("divisions"),
        "odds": tables.get("odds"),
        "bye_odds": ((tables.get("playoffs") or {}).get("bye_odds") or []),
        "note": tables.get("note"),
    }


def playoff_board(*, runs: int | None = None) -> dict:
    tables = _with_division_tables(season_tables(runs=runs))
    projected = tables.get("projected") or {}
    real = tables.get("real") or {}
    return {
        "ok": True,
        "season": tables.get("season"),
        "simulation_runs": tables.get("simulation_runs"),
        "remaining_games": tables.get("remaining_games"),
        "real": real,
        "projected": projected,
        "conferences": real.get("conferences"),
        "divisions": real.get("divisions") or _division_index(real),
        "playoffs": tables.get("playoffs"),
        "playoff_odds": tables.get("playoff_odds"),
        "playoff_picture": tables.get("playoff_picture"),
        "bye_odds": ((tables.get("playoffs") or {}).get("bye_odds") or []),
        "bracket": ((tables.get("playoffs") or {}).get("bracket") or {}),
    }


def team_summaries(season: int) -> dict:
    from nfl import features
    from nfl.history import load_history

    fingerprint = _fingerprint()
    cache_key = (str(nfl_store_file()), int(season), fingerprint)
    cached = _SUMMARY_CACHE.get(cache_key)
    if cached is not None:
        return cached

    history = load_history(load_model=False)
    games = history["games"]
    team_weeks = history["team_weeks"]
    qb_weeks = history["qb_weeks"]
    injuries = history["injuries"]
    conn = store.connect()
    try:
        leaders = _team_player_leaders(conn, season)
    finally:
        conn.close()
    state = features._new_state()
    latest = {}
    for game in games:
        if int(game.get("season") or 0) != int(season):
            continue
        home = game.get("home_team")
        away = game.get("away_team")
        if game.get("home_score") is None or game.get("away_score") is None:
            latest.setdefault(home, game)
            latest.setdefault(away, game)
            continue
        features._record_game(state, game, team_weeks, qb_weeks)
        latest[home] = game
        latest[away] = game
    summaries = {}
    for team in TEAMS_ORDER():
        game = dict(latest.get(team) or {"season": season, "week": 0, "home_team": team, "away_team": team})
        side = "home" if game.get("home_team") == team else "away"
        summaries[team] = {
            "profile": features._team_profile(team, {"season": season}, state),
            "qb": features._qb_snapshot(game, state, injuries, side=side),
            "players": leaders.get(team) or {"passer": None, "rusher": None, "receiver": None},
        }
    _SUMMARY_CACHE.clear()
    _SUMMARY_CACHE[cache_key] = summaries
    return summaries


def TEAMS_ORDER():
    from nfl.teams import TEAMS

    return list(TEAMS)


def player_leaders(season: int, *, limit: int = 10) -> dict:
    fingerprint = _fingerprint()
    cache_key = (str(nfl_store_file()), int(season), int(limit), fingerprint)
    cached = _LEADER_CACHE.get(cache_key)
    if cached is not None:
        return cached
    conn = store.connect()
    try:
        totals = _player_totals(conn, season)
    finally:
        conn.close()
    payload = {
        "passing_yards": _top_players(totals, "passing_yards", limit),
        "rushing_yards": _top_players(totals, "rushing_yards", limit),
        "receiving_yards": _top_players(totals, "receiving_yards", limit),
    }
    _LEADER_CACHE.clear()
    _LEADER_CACHE[cache_key] = payload
    return payload


def _team_player_leaders(conn, season: int) -> dict:
    totals = _player_totals(conn, season)
    by_team: dict[str, list[dict]] = {}
    for row in totals:
        by_team.setdefault(row["team"], []).append(row)
    leaders = {}
    for team, rows in by_team.items():
        leaders[team] = {
            "passer": _best_player(rows, "passing_yards"),
            "rusher": _best_player(rows, "rushing_yards"),
            "receiver": _best_player(rows, "receiving_yards"),
        }
    return leaders


def _player_totals(conn, season: int) -> list[dict]:
    cache_key = (str(nfl_store_file()), int(season), _fingerprint())
    cached = _TOTALS_CACHE.get(cache_key)
    if cached is not None:
        return cached
    totals: dict[tuple[str, str], dict] = {}
    rows = conn.execute(
        """
        SELECT player_id, player_name, team, position, payload_json
        FROM nfl_player_week
        WHERE season = ? AND season_type = 'REG'
        """,
        (int(season),),
    )
    for row in rows:
        try:
            payload = json.loads(row["payload_json"])
        except json.JSONDecodeError:
            payload = {}
        key = (str(row["player_id"]), str(row["team"] or ""))
        current = totals.setdefault(
            key,
            {
                "player_id": row["player_id"],
                "name": row["player_name"],
                "team": row["team"],
                "position": row["position"],
                "passing_yards": 0,
                "passing_tds": 0,
                "rushing_yards": 0,
                "rushing_tds": 0,
                "receiving_yards": 0,
                "receiving_tds": 0,
                "receptions": 0,
            },
        )
        for field in ("passing_yards", "passing_tds", "rushing_yards", "rushing_tds", "receiving_yards", "receiving_tds", "receptions"):
            current[field] += _stat_number(payload.get(field))
    rows = list(totals.values())
    _TOTALS_CACHE.clear()
    _TOTALS_CACHE[cache_key] = rows
    return rows


def _top_players(rows: list[dict], field: str, limit: int) -> list[dict]:
    ranked = sorted(rows, key=lambda row: (-row[field], row["name"] or "", row["player_id"]))
    return [row for row in ranked if row[field] > 0][:limit]


def _best_player(rows: list[dict], field: str) -> dict | None:
    ranked = _top_players(rows, field, 1)
    return ranked[0] if ranked else None


def _stat_number(value) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def season_tables(*, runs: int | None = 1500, force: bool = False) -> dict:
    fingerprint = _fingerprint()
    season = ingest.current_nfl_season()
    requested_runs = None if runs is None else int(runs)
    key = (str(nfl_store_file()), str(nfl_model_file()), requested_runs or 0, fingerprint)
    if not force and key in _TABLE_CACHE:
        return _TABLE_CACHE[key]
    if not force:
        conn = store.connect()
        try:
            if requested_runs is None:
                stored = store.load_latest_table_snapshot(conn, season=season, fingerprint=fingerprint)
            else:
                stored = store.load_table_snapshot(
                    conn, season=season, runs=requested_runs, fingerprint=fingerprint
                )
        finally:
            conn.close()
        if stored is not None:
            stored = _with_division_tables(stored)
            _TABLE_CACHE.clear()
            _TABLE_CACHE[key] = stored
            return stored
        # A fingerprint change means new scores or a new model. Rebuilding the
        # simulation inside the request blocked the API worker for 15-30s and
        # made /api/health time out. Serve the latest snapshot; the pipeline
        # rewrites it. An explicit runs= request still simulates when that
        # exact snapshot is missing.
        if requested_runs is None:
            conn = store.connect()
            try:
                stale = store.load_latest_table_snapshot(conn, season=season)
            finally:
                conn.close()
            if stale is not None:
                # Do not cache this under the new fingerprint. The pipeline
                # writes the matching snapshot in another process.
                return _with_division_tables(stale)
    payload = _with_division_tables(build_tables(runs=requested_runs or 400))
    conn = store.connect()
    try:
        store.save_table_snapshot(
            conn,
            season=int(payload.get("season") or season),
            runs=int(payload.get("simulation_runs") or requested_runs or 400),
            fingerprint=fingerprint,
            created_at=_utc_now(),
            payload=payload,
        )
    finally:
        conn.close()
    _TABLE_CACHE.clear()
    _TABLE_CACHE[key] = payload
    return payload


def _with_division_tables(payload: dict | None) -> dict:
    """Attach regular and projected division tables to a season snapshot."""
    tables = dict(payload or {})
    real = dict(tables.get("real") or {})
    if real:
        real["divisions"] = _division_index(real)
        tables["real"] = real
    projected = _with_projected_records(tables.get("projected"), real)
    tables["projected"] = projected
    if tables.get("odds"):
        odds = dict(tables.get("odds") or {})
        odds["overall"] = projected.get("overall") or odds.get("overall")
        odds["conferences"] = {
            conference: ((projected.get("conferences") or {}).get(conference) or {}).get("table") or []
            for conference in (projected.get("conferences") or {})
        }
        odds["divisions"] = projected.get("divisions") or odds.get("divisions")
        tables["odds"] = odds
    return tables


def _division_index(block: dict | None) -> dict:
    divisions = {}
    for conference, conference_block in ((block or {}).get("conferences") or {}).items():
        for division, rows in ((conference_block or {}).get("divisions") or {}).items():
            divisions[f"{conference} {division}"] = rows
    return divisions


def _division_rows(block: dict | None, conference: str, division: str) -> list:
    grouped = ((block or {}).get("conferences") or {}).get(conference) or {}
    return list((grouped.get("divisions") or {}).get(division) or [])


def _with_projected_records(projected: dict | None, real: dict | None = None) -> dict:
    payload = dict(projected or {})
    current = {row.get("team"): row for row in (real or {}).get("overall") or [] if row.get("team")}
    conferences = {}
    for conference, block in (payload.get("conferences") or {}).items():
        divisions = {}
        for division, rows in ((block or {}).get("divisions") or {}).items():
            divisions[division] = [_projected_record_row(row, current.get(row.get("team"))) for row in rows or []]
        table = [_projected_record_row(row, current.get(row.get("team"))) for row in (block or {}).get("table") or []]
        conferences[conference] = {"divisions": divisions, "table": table}
    payload["conferences"] = conferences
    payload["overall"] = [_projected_record_row(row, current.get(row.get("team"))) for row in payload.get("overall") or []]
    payload["divisions"] = _division_index(payload)
    return payload


def _projected_record_row(row: dict, current: dict | None) -> dict:
    item = dict(row or {})
    if "projected_wins" not in item and "expected_wins" in item:
        item["projected_wins"] = item.get("expected_wins")
        item["projected_losses"] = item.get("expected_losses")
        item["projected_ties"] = item.get("expected_ties")
    if "projected_record" not in item and item.get("projected_wins") is not None:
        ties = item.get("projected_ties") or 0
        wins = item.get("projected_wins")
        losses = item.get("projected_losses")
        item["projected_record"] = f"{wins}-{losses}-{ties}" if ties else f"{wins}-{losses}"
    standing = current or {}
    if standing:
        item["current_w"] = standing.get("w")
        item["current_l"] = standing.get("l")
        item["current_t"] = standing.get("t")
        item["current_pct"] = standing.get("pct")
        item["current_division_rank"] = standing.get("division_rank")
        ties = standing.get("t") or 0
        wins = standing.get("w")
        losses = standing.get("l")
        if wins is not None and losses is not None:
            item["current_record"] = f"{wins}-{losses}-{ties}" if ties else f"{wins}-{losses}"
    return item


def _utc_now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _fingerprint() -> str:
    model_path = nfl_model_file()
    stamp = str(model_path.stat().st_mtime_ns) if model_path.is_file() else "missing"
    conn = store.connect()
    try:
        return "tables-v3:" + model.data_fingerprint(conn) + ":" + stamp
    finally:
        conn.close()


def _resolve_home_away(first: str, second: str, home: Optional[str]) -> tuple[str, str, Optional[dict]]:
    if home:
        home_team = resolve_team(home)
        if home_team not in {first, second}:
            raise ValueError("home must be one of the two teams")
        away_team = second if home_team == first else first
        return home_team, away_team, _scheduled_game(home_team, away_team)
    candidates = [game for game in (_scheduled_game(first, second), _scheduled_game(second, first)) if game]
    upcoming = [game for game in candidates if game.get("home_score") is None or game.get("away_score") is None]
    scheduled = (upcoming or candidates or [None])[0]
    if scheduled:
        return scheduled["home_team"], scheduled["away_team"], scheduled
    return first, second, None


def _scheduled_game(home: str, away: str) -> Optional[dict]:
    if not Path(nfl_store_file()).is_file():
        return None
    conn = store.connect()
    try:
        season = ingest.current_nfl_season()
        row = conn.execute(
            """
            SELECT game_id, season, week, gameday, home_team, away_team, home_score, away_score,
                   home_qb_id, away_qb_id, home_qb_name, away_qb_name
            FROM nfl_games
            WHERE season = ? AND home_team = ? AND away_team = ?
            ORDER BY CASE WHEN home_score IS NULL OR away_score IS NULL THEN 0 ELSE 1 END, gameday
            """,
            (season, home, away),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    return dict(row)
