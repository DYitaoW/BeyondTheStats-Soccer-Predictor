"""Pregame NFL features. A game's own score and box score are never inputs."""
from __future__ import annotations

from collections import defaultdict, deque
from typing import Optional

FEATURE_NAMES = (
    "win_rate_diff",
    "points_for_diff",
    "points_against_diff",
    "pass_epa_diff",
    "rush_epa_diff",
    "rest_diff",
)

_WINDOW = 8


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


def _mean(values: deque) -> float:
    if not values:
        return 0.0
    return sum(values) / len(values)


def build_training_rows(games: list[dict], team_weeks: dict[tuple[str, str], dict]) -> list[dict]:
    """Return completed non-tie games with features from earlier games only."""
    history = defaultdict(lambda: {
        "wins": deque(maxlen=_WINDOW),
        "points_for": deque(maxlen=_WINDOW),
        "points_against": deque(maxlen=_WINDOW),
        "pass_epa": deque(maxlen=_WINDOW),
        "rush_epa": deque(maxlen=_WINDOW),
    })
    rows = []
    for game in games:
        home = game["home_team"]
        away = game["away_team"]
        home_score = game.get("home_score")
        away_score = game.get("away_score")
        ready = len(history[home]["wins"]) > 0 and len(history[away]["wins"]) > 0
        if ready and home_score is not None and away_score is not None and home_score != away_score:
            rows.append(_feature_row(game, history))
        if home_score is None or away_score is None:
            continue
        _record_result(history[home], game, team_weeks, team=home, scored=home_score, allowed=away_score)
        _record_result(history[away], game, team_weeks, team=away, scored=away_score, allowed=home_score)
    return rows


def features_for_matchup(
    games: list[dict],
    team_weeks: dict[tuple[str, str], dict],
    *,
    home_team: str,
    away_team: str,
    home_rest: Optional[int] = None,
    away_rest: Optional[int] = None,
) -> dict:
    """Build features for a future game from completed games already stored."""
    history = defaultdict(lambda: {
        "wins": deque(maxlen=_WINDOW),
        "points_for": deque(maxlen=_WINDOW),
        "points_against": deque(maxlen=_WINDOW),
        "pass_epa": deque(maxlen=_WINDOW),
        "rush_epa": deque(maxlen=_WINDOW),
    })
    for game in games:
        if game.get("home_score") is None or game.get("away_score") is None:
            continue
        home = game["home_team"]
        away = game["away_team"]
        _record_result(history[home], game, team_weeks, team=home, scored=game["home_score"], allowed=game["away_score"])
        _record_result(history[away], game, team_weeks, team=away, scored=game["away_score"], allowed=game["home_score"])
    fake = {
        "home_team": home_team,
        "away_team": away_team,
        "home_rest": home_rest,
        "away_rest": away_rest,
        "home_score": None,
        "away_score": None,
    }
    return _feature_row(fake, history)


def _feature_row(game: dict, history) -> dict:
    home = history[game["home_team"]]
    away = history[game["away_team"]]
    home_rest = _num(game.get("home_rest")) or 7.0
    away_rest = _num(game.get("away_rest")) or 7.0
    features = {
        "win_rate_diff": _mean(home["wins"]) - _mean(away["wins"]),
        "points_for_diff": _mean(home["points_for"]) - _mean(away["points_for"]),
        "points_against_diff": _mean(home["points_against"]) - _mean(away["points_against"]),
        "pass_epa_diff": _mean(home["pass_epa"]) - _mean(away["pass_epa"]),
        "rush_epa_diff": _mean(home["rush_epa"]) - _mean(away["rush_epa"]),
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


def _record_result(slot, game, team_weeks, *, team: str, scored: int, allowed: int) -> None:
    if scored > allowed:
        slot["wins"].append(1.0)
    elif scored < allowed:
        slot["wins"].append(0.0)
    else:
        slot["wins"].append(0.5)
    slot["points_for"].append(float(scored))
    slot["points_against"].append(float(allowed))
    stats = team_weeks.get((game["game_id"], team)) or {}
    pass_epa = _num(stats.get("passing_epa"))
    rush_epa = _num(stats.get("rushing_epa"))
    if pass_epa is not None:
        slot["pass_epa"].append(pass_epa)
    if rush_epa is not None:
        slot["rush_epa"].append(rush_epa)
