"""On-demand NFL refresh, training, matchup odds, and season tables."""
from __future__ import annotations

import threading
from pathlib import Path
from typing import Optional

from nfl import ingest, model, players, store
from nfl.odds import odds_from_probability
from nfl.paths import nfl_model_file, nfl_player_model_file, nfl_store_file
from nfl.season import build_tables
from nfl.teams import resolve_team

_LOCK = threading.Lock()
_TABLE_CACHE: dict = {}


def clear_table_cache() -> None:
    _TABLE_CACHE.clear()


def train_on_demand(*, force: bool = True, refresh: bool = True, public: bool = True) -> dict:
    """Refresh nflverse files when needed, then train the NFL model.

    ``public`` drops market comparisons from the metrics, for API output.
    """
    with _LOCK:
        ingest_result = None
        if refresh:
            ingest_result = ingest.ensure_historical_data()
        trained = model.train_model(force=force)
        if public:
            trained = dict(trained, metrics=model.public_metrics(trained.get("metrics")))
        try:
            player_result = players.train_player_model(force=force)
            player_result = dict(player_result, metrics=players.public_player_metrics(player_result.get("metrics")))
        except Exception as exc:  # the game model stays usable when player projections fail
            player_result = {"action": "failed", "error": str(exc)}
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
            "players": player_result,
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
        payload["metrics"] = model.public_metrics(bundle.get("metrics"))
        payload["trained_at_utc"] = bundle.get("trained_at_utc")
    player_path = nfl_player_model_file()
    payload["player_model_ready"] = player_path.is_file()
    if player_path.is_file():
        import joblib

        try:
            player_bundle = joblib.load(player_path)
            payload["player_metrics"] = players.public_player_metrics(player_bundle.get("metrics"))
        except Exception as exc:
            payload["player_metrics"] = {"error": str(exc)}
    return payload


def player_projections(team_a: str, team_b: Optional[str] = None, *, home: Optional[str] = None) -> dict:
    """Projected stat lines for both teams in a matchup, or for one team's next game."""
    first = resolve_team(team_a)
    context = model.load_context()
    if team_b:
        second = resolve_team(team_b)
        if first == second:
            raise ValueError("Choose two different teams")
        home_team, away_team, scheduled = _resolve_home_away(first, second, home)
    else:
        scheduled = _next_game(context, first)
        if scheduled is None:
            raise ValueError(f"{first} has no upcoming game this season. Pass team_b to project a matchup.")
        home_team, away_team = scheduled["home_team"], scheduled["away_team"]
    season = (scheduled or {}).get("season") or ingest.current_nfl_season()
    game = model.matchup_game(context, home_team, away_team, scheduled, season)
    projected = players.project_game(game)
    return {
        "ok": True,
        "home_team": home_team,
        "away_team": away_team,
        "season": game.get("season"),
        "week": game.get("week"),
        "gameday": game.get("gameday"),
        "home": projected["home"]["players"],
        "away": projected["away"]["players"],
    }


def _next_game(context: dict, team: str) -> Optional[dict]:
    season = ingest.current_nfl_season()
    upcoming = [
        game
        for game in context["games"]
        if int(game.get("season") or 0) == season
        and team in (game.get("home_team"), game.get("away_team"))
        and (game.get("home_score") is None or game.get("away_score") is None)
    ]
    upcoming.sort(key=lambda game: (str(game.get("gameday") or ""), int(game.get("week") or 0)))
    if not upcoming:
        return None
    game = upcoming[0]
    return {key: game.get(key) for key in ("game_id", "season", "week", "gameday", "home_team", "away_team", "home_score", "away_score")}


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
        "home_skill_out": prediction.get("home_skill_out") or [],
        "away_skill_out": prediction.get("away_skill_out") or [],
        "season_decay": prediction.get("season_decay"),
    }


def team_report(team: str) -> dict:
    abbr = resolve_team(team)
    season = ingest.current_nfl_season()
    context = model.load_context()
    conn = store.connect()
    try:
        latest = conn.execute(
            """
            SELECT game_id, season, week, home_team, away_team, home_qb_id, away_qb_id,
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
        context,
        team=abbr,
        opponent=opponent or abbr,
        game=game,
        side=side,
        season=season,
    )
    return {"ok": True, "season": season, **snapshot}


def features_for_team(context: dict, *, team, opponent, game, side, season) -> dict:
    from nfl.features import features_for_matchup

    home = team if side == "home" else opponent
    away = opponent if side == "home" else team
    row = features_for_matchup(
        context["games"],
        context["team_weeks"],
        home_team=home,
        away_team=away,
        qb_weeks=context["qb_weeks"],
        injuries=context["injuries"],
        home_qb_id=str(game.get("home_qb_id") or ""),
        away_qb_id=str(game.get("away_qb_id") or ""),
        home_qb_name=str(game.get("home_qb_name") or ""),
        away_qb_name=str(game.get("away_qb_name") or ""),
        season=game.get("season") or season,
        week=game.get("week"),
        state=context["state"],
    )
    profile = row["home_profile"] if side == "home" else row["away_profile"]
    qb = model._public_qb(row["home_qb"] if side == "home" else row["away_qb"])
    skill_out = row.get("home_skill_out" if side == "home" else "away_skill_out") or []
    return {"team": team, "profile": profile, "qb": qb, "skill_out": skill_out, "next_game": game or None}


def season_tables(*, runs: int = 1500, force: bool = False) -> dict:
    key = (str(nfl_store_file()), str(nfl_model_file()), int(runs), _fingerprint())
    if not force and key in _TABLE_CACHE:
        return _TABLE_CACHE[key]
    payload = build_tables(runs=runs)
    _TABLE_CACHE.clear()
    _TABLE_CACHE[key] = payload
    return payload


def _fingerprint() -> str:
    model_path = nfl_model_file()
    stamp = str(model_path.stat().st_mtime_ns) if model_path.is_file() else "missing"
    conn = store.connect()
    try:
        return model.data_fingerprint(conn) + ":" + stamp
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
