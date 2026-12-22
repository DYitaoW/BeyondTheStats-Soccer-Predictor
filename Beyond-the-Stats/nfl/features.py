"""Pregame NFL features. A game's own score, box score, and injuries are not inputs.

Season-to-date offense, defense, and ranks use only earlier games. Week 1 falls
back to the previous season. Quarterback features use the listed starter, that
player's earlier passing EPA, and whether the starter is the team's usual QB.
"""
from __future__ import annotations

from collections import defaultdict
from typing import Optional

FEATURE_NAMES = (
    "win_rate_diff",
    "points_for_diff",
    "points_against_diff",
    "pass_epa_diff",
    "rush_epa_diff",
    "off_epa_diff",
    "def_epa_diff",
    "off_rank_diff",
    "def_rank_diff",
    "takeaway_diff",
    "qb_epa_diff",
    "backup_qb_diff",
    "qb_unavailable_diff",
    "rest_diff",
)

SEASON_DECAY = 0.75
_OUT_STATUSES = {"out", "doubtful", "injured reserve", "ir"}


def season_weight(season: int, reference_season: int, decay: float = SEASON_DECAY) -> float:
    """Current or reference season has weight 1. Each older season is multiplied by ``decay``."""
    age = max(0, int(reference_season) - int(season))
    return float(decay) ** age


def _num(value) -> Optional[float]:
    if value is None:
        return None
    text = str(value).strip()
    if text == "" or text.lower() in {"na", "nan", "none", "null"}:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _mean(values: list[float]) -> float:
    if not values:
        return 0.0
    return sum(values) / len(values)


def build_training_rows(
    games: list[dict],
    team_weeks: dict[tuple[str, str], dict],
    qb_weeks: Optional[dict] = None,
    injuries: Optional[dict] = None,
) -> list[dict]:
    """Return completed non-tie games with features from earlier games only."""
    state = _new_state()
    rows = []
    for game in games:
        home = game["home_team"]
        away = game["away_team"]
        home_score = game.get("home_score")
        away_score = game.get("away_score")
        ready = state["played"][home] > 0 and state["played"][away] > 0
        if ready and home_score is not None and away_score is not None and home_score != away_score:
            rows.append(_feature_row(game, state, qb_weeks or {}, injuries or {}))
        if home_score is None or away_score is None:
            continue
        _record_game(state, game, team_weeks, qb_weeks or {})
    return rows


def features_for_matchup(
    games: list[dict],
    team_weeks: dict[tuple[str, str], dict],
    *,
    home_team: str,
    away_team: str,
    home_rest: Optional[int] = None,
    away_rest: Optional[int] = None,
    qb_weeks: Optional[dict] = None,
    injuries: Optional[dict] = None,
    home_qb_id: str = "",
    away_qb_id: str = "",
    home_qb_name: str = "",
    away_qb_name: str = "",
    season: Optional[int] = None,
    week: Optional[int] = None,
) -> dict:
    """Build features for a future game from completed games already stored."""
    state = _new_state()
    for game in games:
        if game.get("home_score") is None or game.get("away_score") is None:
            continue
        _record_game(state, game, team_weeks, qb_weeks or {})
    fake = {
        "home_team": home_team,
        "away_team": away_team,
        "home_rest": home_rest,
        "away_rest": away_rest,
        "home_score": None,
        "away_score": None,
        "home_qb_id": home_qb_id,
        "away_qb_id": away_qb_id,
        "home_qb_name": home_qb_name,
        "away_qb_name": away_qb_name,
        "season": season,
        "week": week,
    }
    row = _feature_row(fake, state, qb_weeks or {}, injuries or {})
    row["home_qb"] = _qb_snapshot(fake, state, injuries or {}, side="home")
    row["away_qb"] = _qb_snapshot(fake, state, injuries or {}, side="away")
    row["home_profile"] = _team_profile(home_team, fake, state)
    row["away_profile"] = _team_profile(away_team, fake, state)
    return row


def _new_state() -> dict:
    return {
        "played": defaultdict(int),
        "wins": defaultdict(list),
        "points_for": defaultdict(list),
        "points_against": defaultdict(list),
        "pass_epa": defaultdict(list),
        "rush_epa": defaultdict(list),
        "season": defaultdict(lambda: defaultdict(_blank_season)),
        "qb_attempts": defaultdict(lambda: defaultdict(lambda: defaultdict(float))),
        "qb_epa": defaultdict(list),
        "qb_name": {},
    }


def _blank_season() -> dict:
    return {
        "games": 0,
        "points_for": 0.0,
        "points_against": 0.0,
        "off_epa": 0.0,
        "def_epa": 0.0,
        "takeaways": 0.0,
    }


def _feature_row(game: dict, state: dict, qb_weeks: dict, injuries: dict) -> dict:
    home = game["home_team"]
    away = game["away_team"]
    home_rest = _num(game.get("home_rest")) or 7.0
    away_rest = _num(game.get("away_rest")) or 7.0
    home_prof = _team_profile(home, game, state)
    away_prof = _team_profile(away, game, state)
    home_qb = _qb_snapshot(game, state, injuries, side="home")
    away_qb = _qb_snapshot(game, state, injuries, side="away")
    features = {
        "win_rate_diff": _mean(state["wins"][home][-8:]) - _mean(state["wins"][away][-8:]),
        "points_for_diff": _mean(state["points_for"][home][-8:]) - _mean(state["points_for"][away][-8:]),
        "points_against_diff": _mean(state["points_against"][home][-8:]) - _mean(state["points_against"][away][-8:]),
        "pass_epa_diff": _mean(state["pass_epa"][home][-8:]) - _mean(state["pass_epa"][away][-8:]),
        "rush_epa_diff": _mean(state["rush_epa"][home][-8:]) - _mean(state["rush_epa"][away][-8:]),
        "off_epa_diff": home_prof["off_epa"] - away_prof["off_epa"],
        "def_epa_diff": away_prof["def_epa"] - home_prof["def_epa"],
        "off_rank_diff": float(away_prof["off_rank"] - home_prof["off_rank"]),
        "def_rank_diff": float(away_prof["def_rank"] - home_prof["def_rank"]),
        "takeaway_diff": home_prof["takeaways"] - away_prof["takeaways"],
        "qb_epa_diff": home_qb["passing_epa"] - away_qb["passing_epa"],
        "backup_qb_diff": float(away_qb["backup"]) - float(home_qb["backup"]),
        "qb_unavailable_diff": float(away_qb["unavailable"]) - float(home_qb["unavailable"]),
        "rest_diff": home_rest - away_rest,
    }
    home_score = game.get("home_score")
    away_score = game.get("away_score")
    label = None
    if home_score is not None and away_score is not None and home_score != away_score:
        label = 1 if home_score > away_score else 0
    return {
        "game_id": game.get("game_id"),
        "season": game.get("season"),
        "features": features,
        "label": label,
    }


def _team_profile(team: str, game: dict, state: dict) -> dict:
    season = int(game.get("season") or 0)
    current = state["season"][season][team]
    source = current if current["games"] else state["season"][season - 1][team]
    ranks = _season_ranks(state, season if current["games"] else season - 1)
    games = source["games"] or 1
    return {
        "team": team,
        "games": source["games"],
        "points_for": source["points_for"] / games,
        "points_against": source["points_against"] / games,
        "off_epa": source["off_epa"] / games,
        "def_epa": source["def_epa"] / games,
        "takeaways": source["takeaways"] / games,
        "off_rank": ranks.get(team, {}).get("off", 16),
        "def_rank": ranks.get(team, {}).get("def", 16),
    }


def _season_ranks(state: dict, season: int) -> dict:
    rows = []
    for team, stats in state["season"][season].items():
        if not stats["games"]:
            continue
        rows.append(
            (
                team,
                stats["off_epa"] / stats["games"],
                stats["def_epa"] / stats["games"],
            )
        )
    offense = sorted(rows, key=lambda item: (-item[1], item[0]))
    defense = sorted(rows, key=lambda item: (item[2], item[0]))
    ranks = {team: {} for team, _, _ in rows}
    for index, (team, _, _) in enumerate(offense, start=1):
        ranks[team]["off"] = index
    for index, (team, _, _) in enumerate(defense, start=1):
        ranks[team]["def"] = index
    return ranks


def _qb_snapshot(game: dict, state: dict, injuries: dict, *, side: str) -> dict:
    team = game[f"{side}_team"]
    season = int(game.get("season") or 0)
    week = int(game.get("week") or 0)
    listed_id = str(game.get(f"{side}_qb_id") or "").strip()
    listed_name = str(game.get(f"{side}_qb_name") or "").strip()
    primary_id = _primary_qb(state, team, season)
    starter_id = listed_id or primary_id
    status = ""
    if season and week and starter_id:
        status = str(injuries.get((season, week, team, starter_id)) or "")
    unavailable = status.strip().lower() in _OUT_STATUSES
    backup = bool(primary_id and starter_id and starter_id != primary_id)
    epa_values = state["qb_epa"].get(starter_id) or []
    return {
        "player_id": starter_id,
        "name": listed_name or state["qb_name"].get(starter_id) or "",
        "primary_id": primary_id,
        "backup": backup or unavailable,
        "unavailable": unavailable,
        "injury_status": status,
        "passing_epa": _mean(epa_values[-4:]),
    }


def _primary_qb(state: dict, team: str, season: int) -> str:
    attempts = state["qb_attempts"][season][team]
    if not attempts:
        attempts = state["qb_attempts"][season - 1][team]
    if not attempts:
        return ""
    return max(attempts, key=lambda player_id: (attempts[player_id], player_id))


def _record_game(state: dict, game: dict, team_weeks: dict, qb_weeks: dict) -> None:
    home = game["home_team"]
    away = game["away_team"]
    home_score = int(game["home_score"])
    away_score = int(game["away_score"])
    _record_team(state, game, team_weeks, qb_weeks, team=home, opponent=away, scored=home_score, allowed=away_score)
    _record_team(state, game, team_weeks, qb_weeks, team=away, opponent=home, scored=away_score, allowed=home_score)


def _record_team(state, game, team_weeks, qb_weeks, *, team, opponent, scored, allowed) -> None:
    if scored > allowed:
        state["wins"][team].append(1.0)
    elif scored < allowed:
        state["wins"][team].append(0.0)
    else:
        state["wins"][team].append(0.5)
    state["played"][team] += 1
    state["points_for"][team].append(float(scored))
    state["points_against"][team].append(float(allowed))
    stats = team_weeks.get((game["game_id"], team)) or {}
    opp_stats = team_weeks.get((game["game_id"], opponent)) or {}
    pass_epa = _num(stats.get("passing_epa"))
    rush_epa = _num(stats.get("rushing_epa"))
    if pass_epa is not None:
        state["pass_epa"][team].append(pass_epa)
    if rush_epa is not None:
        state["rush_epa"][team].append(rush_epa)
    season = int(game.get("season") or 0)
    bucket = state["season"][season][team]
    bucket["games"] += 1
    bucket["points_for"] += float(scored)
    bucket["points_against"] += float(allowed)
    bucket["off_epa"] += (pass_epa or 0.0) + (rush_epa or 0.0)
    opp_pass = _num(opp_stats.get("passing_epa")) or 0.0
    opp_rush = _num(opp_stats.get("rushing_epa")) or 0.0
    bucket["def_epa"] += opp_pass + opp_rush
    takeaways = (_num(stats.get("def_interceptions")) or 0.0) + (_num(stats.get("fumble_recovery_opp")) or 0.0)
    bucket["takeaways"] += takeaways
    for qb in qb_weeks.get((game["game_id"], team), []):
        player_id = str(qb.get("player_id") or "")
        if not player_id:
            continue
        attempts = _num(qb.get("attempts")) or 0.0
        state["qb_attempts"][season][team][player_id] += attempts
        epa = _num(qb.get("passing_epa"))
        if epa is not None and attempts > 0:
            state["qb_epa"][player_id].append(epa)
        if qb.get("player_name"):
            state["qb_name"][player_id] = qb["player_name"]
