"""On-demand NFL refresh, training, matchup odds, and season tables."""
from __future__ import annotations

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


def clear_table_cache() -> None:
    _TABLE_CACHE.clear()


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
    return {"ok": True, "season": season, **snapshot}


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
            _TABLE_CACHE.clear()
            _TABLE_CACHE[key] = stored
            return stored
    payload = build_tables(runs=requested_runs or 400)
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


def _utc_now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _fingerprint() -> str:
    model_path = nfl_model_file()
    stamp = str(model_path.stat().st_mtime_ns) if model_path.is_file() else "missing"
    conn = store.connect()
    try:
        return "tables-v2:" + model.data_fingerprint(conn) + ":" + stamp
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
