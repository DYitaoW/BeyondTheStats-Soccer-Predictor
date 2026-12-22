"""NFL game lists, game projections, and player stat projections."""
from __future__ import annotations

import json
from typing import Optional

from nfl import ingest, store
from nfl.teams import TEAMS, resolve_team, team_info

_STAT_FIELDS = (
    "passing_yards",
    "passing_tds",
    "rushing_yards",
    "rushing_tds",
    "receiving_yards",
    "receiving_tds",
    "receptions",
)
_PLAYER_CACHE: dict = {}


def list_games(
    *,
    week: Optional[str] = None,
    date: Optional[str] = None,
    team: Optional[str] = None,
) -> dict:
    season = ingest.current_nfl_season()
    games = _season_games(season)
    selected_week = None
    selected_date = (date or "").strip() or None
    week_text = (week or "").strip().lower()
    if selected_date:
        games = [game for game in games if str(game.get("gameday") or "") == selected_date]
    elif week_text and week_text != "all":
        try:
            selected_week = int(week_text)
        except ValueError as exc:
            raise ValueError("week must be an integer or all") from exc
        games = [game for game in games if int(game.get("week") or 0) == selected_week]
    elif week_text != "all":
        selected_week = _next_week(games)
        if selected_week is not None:
            games = [game for game in games if int(game.get("week") or 0) == selected_week]
    team_abbr = None
    if team:
        team_abbr = resolve_team(team)
        games = [game for game in games if team_abbr in {game.get("home_team"), game.get("away_team")}]
    simulations = _simulation_index()
    rows = [_game_payload(game, simulations.get(str(game.get("game_id"))), include_players=False) for game in games]
    return {
        "ok": True,
        "season": season,
        "week": selected_week,
        "date": selected_date,
        "team": team_abbr,
        "games": rows,
        "count": len(rows),
    }


def game_detail(game_id: str) -> dict:
    season = ingest.current_nfl_season()
    game_id = str(game_id or "").strip()
    if not game_id:
        raise ValueError("game_id is required")
    games = _season_games(season)
    game = next((row for row in games if str(row.get("game_id")) == game_id), None)
    if game is None:
        raise ValueError(f"Unknown NFL game: {game_id}")
    simulations = _simulation_index()
    payload = _game_payload(game, simulations.get(game_id), include_players=True)
    return {"ok": True, "season": season, "game": payload}


def player_stats(*, team: Optional[str] = None, position: Optional[str] = None, limit: int = 50) -> dict:
    season = ingest.current_nfl_season()
    rows = _player_season_rows(season)
    team_abbr = resolve_team(team) if team else None
    position_key = (position or "").strip().upper() or None
    if team_abbr:
        rows = [row for row in rows if row["team"] == team_abbr]
    if position_key:
        rows = [row for row in rows if row["position"] == position_key]
    rows.sort(key=lambda row: (-(row["passing_yards"] + row["rushing_yards"] + row["receiving_yards"]), row["name"]))
    limit = max(1, min(200, int(limit)))
    return {
        "ok": True,
        "season": season,
        "team": team_abbr,
        "position": position_key,
        "players": rows[:limit],
        "count": min(len(rows), limit),
    }


def player_projections(*, team: Optional[str] = None, position: Optional[str] = None, limit: int = 50) -> dict:
    season = ingest.current_nfl_season()
    rows = _player_season_rows(season)
    remaining = _remaining_games_by_team(season)
    team_abbr = resolve_team(team) if team else None
    position_key = (position or "").strip().upper() or None
    projected = []
    for row in rows:
        if team_abbr and row["team"] != team_abbr:
            continue
        if position_key and row["position"] != position_key:
            continue
        projected.append(_project_player(row, remaining.get(row["team"], 0)))
    projected.sort(
        key=lambda row: (
            -(row["projected"]["passing_yards"] + row["projected"]["rushing_yards"] + row["projected"]["receiving_yards"]),
            row["name"],
        )
    )
    limit = max(1, min(200, int(limit)))
    return {
        "ok": True,
        "season": season,
        "team": team_abbr,
        "position": position_key,
        "players": projected[:limit],
        "count": min(len(projected), limit),
    }


def playoff_bracket(*, runs: Optional[int] = None) -> dict:
    from nfl.service import season_tables

    tables = season_tables(runs=runs)
    playoffs = tables.get("playoffs") or {}
    bracket = playoffs.get("bracket") or {}
    if not bracket:
        bracket = _fallback_bracket(tables)
    real = tables.get("real") or {}
    projected = tables.get("projected") or {}
    return {
        "ok": True,
        "season": tables.get("season"),
        "simulation_runs": tables.get("simulation_runs"),
        "bye_odds": playoffs.get("bye_odds") or [],
        "bracket": bracket,
        "winners": playoffs.get("winners") or {},
        "real": real,
        "projected": projected,
        "conferences": real.get("conferences"),
        "divisions": real.get("divisions"),
    }


def _season_games(season: int) -> list[dict]:
    conn = store.connect()
    try:
        rows = conn.execute(
            """
            SELECT game_id, season, week, game_type, gameday, home_team, away_team, home_score, away_score,
                   home_qb_name, away_qb_name, payload_json
            FROM nfl_games
            WHERE season = ? AND game_type = 'REG'
            ORDER BY gameday, week, game_id
            """,
            (int(season),),
        ).fetchall()
    finally:
        conn.close()
    games = []
    for row in rows:
        game = dict(row)
        try:
            payload = json.loads(game.pop("payload_json") or "{}")
        except json.JSONDecodeError:
            payload = {}
        game["gametime"] = payload.get("gametime")
        game["weekday"] = payload.get("weekday")
        games.append(game)
    return games


def _next_week(games: list[dict]) -> Optional[int]:
    upcoming = [int(game["week"]) for game in games if game.get("home_score") is None and game.get("week") is not None]
    if upcoming:
        return min(upcoming)
    weeks = [int(game["week"]) for game in games if game.get("week") is not None]
    return max(weeks) if weeks else None


def _simulation_index() -> dict[str, dict]:
    try:
        from nfl.service import season_tables

        tables = season_tables(runs=None)
    except Exception:
        return {}
    return {str(row.get("game_id")): row for row in tables.get("game_simulations") or []}


def _game_payload(game: dict, simulation: Optional[dict], *, include_players: bool) -> dict:
    played = game.get("home_score") is not None and game.get("away_score") is not None
    home = game["home_team"]
    away = game["away_team"]
    payload = {
        "game_id": game.get("game_id"),
        "season": game.get("season"),
        "week": game.get("week"),
        "gameday": game.get("gameday"),
        "gametime": game.get("gametime"),
        "weekday": game.get("weekday"),
        "home_team": home,
        "away_team": away,
        "home_name": team_info(home)["name"] if home in TEAMS else home,
        "away_name": team_info(away)["name"] if away in TEAMS else away,
        "home_score": game.get("home_score"),
        "away_score": game.get("away_score"),
        "home_qb": game.get("home_qb_name"),
        "away_qb": game.get("away_qb_name"),
        "status": "final" if played else "scheduled",
    }
    if played:
        if game["home_score"] > game["away_score"]:
            payload["winner"] = home
        elif game["away_score"] > game["home_score"]:
            payload["winner"] = away
        else:
            payload["winner"] = None
        payload["result"] = "T" if payload["winner"] is None else "W"
    else:
        projection = _game_projection(game, simulation)
        payload["projection"] = projection
    if include_players:
        payload["players"] = {
            "home": _team_game_players(int(game["season"]), home, project=not played),
            "away": _team_game_players(int(game["season"]), away, project=not played),
        }
        if played:
            payload["players"]["home_actual"] = _game_player_lines(str(game.get("game_id")), home)
            payload["players"]["away_actual"] = _game_player_lines(str(game.get("game_id")), away)
    return payload


def _game_projection(game: dict, simulation: Optional[dict]) -> dict:
    from nfl.odds import odds_from_probability
    from nfl.service import matchup_odds

    home = game["home_team"]
    away = game["away_team"]
    matchup = {}
    if not simulation:
        try:
            matchup = matchup_odds(home, away, home=home)
        except Exception:
            matchup = {}
    home_prob = ((matchup.get("home") or {}).get("probability"))
    away_prob = ((matchup.get("away") or {}).get("probability"))
    if simulation:
        home_pct = simulation.get("home_win_pct")
        away_pct = simulation.get("away_win_pct")
        winner = simulation.get("projected_winner")
        winner_pct = simulation.get("projected_winner_pct")
        if home_pct is not None:
            matchup = {"home": odds_from_probability(home_pct), "away": odds_from_probability(away_pct or 0)}
    else:
        home_pct = home_prob
        away_pct = away_prob
        if home_prob is None or away_prob is None:
            winner = None
            winner_pct = None
        else:
            winner = home if home_prob >= away_prob else away
            winner_pct = max(home_prob, away_prob)
    return {
        "home_win_pct": home_pct,
        "away_win_pct": away_pct,
        "projected_winner": winner,
        "projected_winner_pct": winner_pct,
        "model_home_win_pct": simulation.get("model_home_win_pct") if simulation else home_prob,
        "home_odds": matchup.get("home"),
        "away_odds": matchup.get("away"),
        "source": "simulation" if simulation else "model",
    }


def _player_season_rows(season: int) -> list[dict]:
    from nfl.service import _fingerprint

    cache_key = (int(season), _fingerprint())
    cached = _PLAYER_CACHE.get(cache_key)
    if cached is not None:
        return cached
    conn = store.connect()
    try:
        rows = conn.execute(
            """
            SELECT player_id, player_name, team, position, payload_json
            FROM nfl_player_week
            WHERE season = ? AND season_type = 'REG'
            """,
            (int(season),),
        ).fetchall()
    finally:
        conn.close()
    totals: dict[tuple[str, str], dict] = {}
    for row in rows:
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except json.JSONDecodeError:
            payload = {}
        key = (str(row["player_id"]), str(row["team"] or ""))
        current = totals.get(key)
        if current is None:
            current = {
                "player_id": row["player_id"],
                "name": row["player_name"],
                "team": row["team"],
                "position": row["position"],
                "games": 0,
                **{field: 0.0 for field in _STAT_FIELDS},
            }
            totals[key] = current
        current["games"] += 1
        for field in _STAT_FIELDS:
            current[field] += _number(payload.get(field))
    rows = list(totals.values())
    _PLAYER_CACHE.clear()
    _PLAYER_CACHE[cache_key] = rows
    return rows


def _project_player(row: dict, remaining_games: int) -> dict:
    games = max(1, int(row.get("games") or 0))
    projected = {}
    per_game = {}
    for field in _STAT_FIELDS:
        rate = float(row.get(field) or 0.0) / games
        per_game[field] = round(rate, 2)
        projected[field] = round(float(row.get(field) or 0.0) + rate * remaining_games, 1)
    return {
        "player_id": row["player_id"],
        "name": row["name"],
        "team": row["team"],
        "position": row["position"],
        "games": row["games"],
        "remaining_games": remaining_games,
        "current": {field: row[field] for field in _STAT_FIELDS},
        "per_game": per_game,
        "projected": projected,
    }


def _remaining_games_by_team(season: int) -> dict[str, int]:
    remaining = {team: 0 for team in TEAMS}
    for game in _season_games(season):
        if game.get("home_score") is None or game.get("away_score") is None:
            remaining[game["home_team"]] = remaining.get(game["home_team"], 0) + 1
            remaining[game["away_team"]] = remaining.get(game["away_team"], 0) + 1
    return remaining


def _team_game_players(season: int, team: str, *, project: bool) -> dict:
    rows = [row for row in _player_season_rows(season) if row["team"] == team]
    passer = _best(rows, "passing_yards")
    rusher = _best(rows, "rushing_yards")
    receivers = sorted(rows, key=lambda row: (-row["receiving_yards"], row["name"]))[:2]
    payload = {
        "passer": _player_line(passer, project),
        "rusher": _player_line(rusher, project),
        "receivers": [_player_line(row, project) for row in receivers if row["receiving_yards"] > 0],
    }
    return payload


def _player_line(row: Optional[dict], project: bool) -> Optional[dict]:
    if not row:
        return None
    games = max(1, int(row.get("games") or 0))
    line = {
        "player_id": row["player_id"],
        "name": row["name"],
        "team": row["team"],
        "position": row["position"],
        "games": row["games"],
    }
    source = "projected_game" if project else "season"
    line[source] = {
        field: round(float(row.get(field) or 0.0) / games, 1) if project else row[field]
        for field in _STAT_FIELDS
    }
    return line


def _game_player_lines(game_id: str, team: str) -> list[dict]:
    conn = store.connect()
    try:
        rows = conn.execute(
            """
            SELECT player_id, player_name, team, position, payload_json
            FROM nfl_player_week
            WHERE game_id = ? AND team = ?
            """,
            (game_id, team),
        ).fetchall()
    finally:
        conn.close()
    lines = []
    for row in rows:
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except json.JSONDecodeError:
            payload = {}
        stats = {field: _number(payload.get(field)) for field in _STAT_FIELDS}
        if not any(stats.values()):
            continue
        lines.append(
            {
                "player_id": row["player_id"],
                "name": row["player_name"],
                "position": row["position"],
                **stats,
            }
        )
    lines.sort(key=lambda row: (-(row["passing_yards"] + row["rushing_yards"] + row["receiving_yards"]), row["name"]))
    return lines


def _best(rows: list[dict], field: str) -> Optional[dict]:
    ranked = [row for row in rows if float(row.get(field) or 0) > 0]
    if not ranked:
        return None
    return max(ranked, key=lambda row: (row[field], row["name"]))


def _fallback_bracket(tables: dict) -> dict:
    from nfl.season import _Predictor, _modal_full_bracket

    simulation = {
        "odds": {
            row["team"]: row
            for row in tables.get("playoff_odds") or []
        },
        "playoff_matchups": [],
    }
    if len(simulation["odds"]) < 32:
        return {}
    return _modal_full_bracket(simulation, _Predictor())


def _number(value) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0
