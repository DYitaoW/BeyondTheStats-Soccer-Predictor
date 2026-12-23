"""Playoff-odds backtest: would past simulations have named the right playoff teams?

For each past season and checkpoint week (0 = before the season), history is
replayed up to that point and the rest of the season is predicted with only
what was known then:

* the stats model is fitted on earlier seasons only;
* remaining games carry no betting lines, listed starters, injury reports,
  rosters, or weather, because none of those exist weeks ahead.

The simulated playoff and division odds are scored against what happened.
Two reference forecasts use base rates alone: every team at the league-wide
playoff rate, and last season's playoff teams at the historical return rate.
"""
from __future__ import annotations

import math
from collections import defaultdict
from typing import Iterable, Optional

from nfl import features, model
from nfl.season import _simulate
from nfl.teams import TEAMS
from nfl.tiebreak import CONFERENCES, DIVISIONS, Standings

CHECKPOINTS = (0, 4, 8, 12)
FIRST_SEASON = 2006  # current divisions date from 2002; the model needs a few seasons of history
_FUTURE_ONLY_FIELDS = (
    "home_qb_id",
    "away_qb_id",
    "home_qb_name",
    "away_qb_name",
    "spread_line",
    "total_line",
    "home_moneyline",
    "away_moneyline",
    "temp",
    "wind",
)


def wild_cards_for(season: int) -> int:
    return 3 if season >= 2020 else 2


def _is_done(game: dict) -> bool:
    return game.get("home_score") is not None and game.get("away_score") is not None


def season_truth(games: list[dict], season: int) -> Optional[dict]:
    """Playoff teams (from postseason games) and division winners, or None if unfinished."""
    regular = [g for g in games if int(g["season"]) == season and g.get("game_type") == "REG"]
    playoff_games = [g for g in games if int(g["season"]) == season and g.get("game_type") not in ("REG", None, "")]
    if not regular or any(not _is_done(g) for g in regular) or not playoff_games:
        return None
    playoffs = {g["home_team"] for g in playoff_games} | {g["away_team"] for g in playoff_games}
    standings = Standings(
        [(g["home_team"], g["away_team"], int(g["home_score"]) - int(g["away_score"])) for g in regular]
    )
    winners = {standings.division_winner(c, d) for c in CONFERENCES for d in DIVISIONS}
    return {"playoffs": playoffs, "division": winners}


def prepare(
    seasons: Optional[Iterable[int]] = None,
    checkpoints: Iterable[int] = CHECKPOINTS,
    *,
    context: Optional[dict] = None,
    params: Optional[dict] = None,
) -> list[dict]:
    """Game probabilities at every checkpoint, ready to simulate with any settings."""
    context = context or model.load_context()
    games = context["games"]
    rows = features.build_training_rows(
        games,
        context["team_weeks"],
        context["qb_weeks"],
        context["injuries"],
        params=params,
        skill_weeks=context["skill_weeks"],
        rosters=context["rosters"],
    )
    finished = {}
    candidates = sorted({int(g["season"]) for g in games}) if seasons is None else list(seasons)
    for season in candidates:
        if season < FIRST_SEASON:
            continue
        truth = season_truth(games, season)
        if truth is not None:
            finished[season] = truth
    targets = sorted(finished)
    checkpoints = sorted(set(int(c) for c in checkpoints))
    models = {season: model._fit_models([r for r in rows if int(r["season"]) < season], season - 1) for season in targets}

    # Rosters and injury reports are left out: entries for future weeks would leak.
    state = features.FeatureState(context["team_weeks"], context["qb_weeks"], params, skill_weeks=context["skill_weeks"])
    pending = {(season, week) for season in targets for week in checkpoints}
    prepared = []
    for game in games:
        season = int(game["season"])
        week = int(game.get("week") or 0)
        if game.get("game_type") == "REG":
            due = sorted(w for (s, w) in pending if s == season and week > w)
            for checkpoint in due:
                pending.discard((season, checkpoint))
                if models.get(season) is None:
                    continue
                prepared.append(_snapshot(games, state, models[season], season, checkpoint, finished))
        if _is_done(game):
            state.record(game)
    return prepared


def _snapshot(games, state, models, season, checkpoint, finished) -> dict:
    regular = [g for g in games if int(g["season"]) == season and g.get("game_type") == "REG"]
    completed = [
        (g["home_team"], g["away_team"], int(g["home_score"]) - int(g["away_score"]))
        for g in regular
        if int(g.get("week") or 0) <= checkpoint
    ]
    remaining = sorted(
        (g for g in regular if int(g.get("week") or 0) > checkpoint),
        key=lambda g: (int(g.get("week") or 0), str(g.get("gameday") or ""), g["game_id"]),
    )
    probs = []
    for game in remaining:
        plain = {key: value for key, value in game.items() if key not in _FUTURE_ONLY_FIELDS}
        plain["home_score"] = None
        plain["away_score"] = None
        row = state.row_for(plain, {})
        probs.append((game, model._predict({"base": models["base"]}, row)[0]))
    return {
        "season": season,
        "week": checkpoint,
        "completed": completed,
        "remaining": probs,
        "truth": finished[season],
        "last_playoffs": finished.get(season - 1, {}).get("playoffs") or _postseason_teams(games, season - 1),
    }


def _postseason_teams(games, season) -> set:
    return {
        team
        for g in games
        if int(g["season"]) == season and g.get("game_type") not in ("REG", None, "")
        for team in (g["home_team"], g["away_team"])
    }


def _brier_logloss(pairs: list[tuple[float, int]]) -> dict:
    if not pairs:
        return {"teams": 0}
    brier = sum((p - y) ** 2 for p, y in pairs) / len(pairs)
    loss = -sum(y * math.log(min(1 - 1e-4, max(1e-4, p))) + (1 - y) * math.log(min(1 - 1e-4, max(1e-4, 1 - p))) for p, y in pairs) / len(pairs)
    return {"teams": len(pairs), "brier": round(brier, 4), "log_loss": round(loss, 4)}


def _calibration(pairs: list[tuple[float, int]]) -> list[dict]:
    edges = (0.0, 0.05, 0.2, 0.4, 0.6, 0.8, 0.95, 1.01)
    out = []
    for lo, hi in zip(edges, edges[1:]):
        picked = [(p, y) for p, y in pairs if lo <= p < hi]
        if picked:
            out.append(
                {
                    "range": f"{lo:.2f}-{min(hi, 1.0):.2f}",
                    "teams": len(picked),
                    "predicted": round(sum(p for p, _ in picked) / len(picked), 3),
                    "actual": round(sum(y for _, y in picked) / len(picked), 3),
                }
            )
    return out


def score(
    prepared: list[dict],
    *,
    runs: int = 500,
    hot_k: Optional[float] = None,
    team_sd: Optional[float] = None,
    seed: int = 7,
    return_rate: Optional[float] = None,
) -> dict:
    """Simulate every checkpoint and score playoff and division odds by week."""
    by_week: dict[int, dict] = defaultdict(lambda: {"playoff": [], "division": [], "flat": [], "return_rate": [], "last": []})
    seasons = sorted({item["season"] for item in prepared})
    if return_rate is None:
        rates = []
        for item in prepared:
            if item["week"] == min(i["week"] for i in prepared) and item["last_playoffs"]:
                rates.append(len(item["truth"]["playoffs"] & item["last_playoffs"]) / len(item["last_playoffs"]))
        # Leave-one-out would be stricter; one pooled rate over many seasons barely moves.
        return_rate = sum(rates) / len(rates) if rates else 0.5
    for item in prepared:
        season = item["season"]
        odds = _simulate(
            item["completed"], item["remaining"], None, runs=runs, seed=seed + season, hot_k=hot_k,
            team_sd=team_sd, wild_cards=wild_cards_for(season),
        )
        spots = 2 * (4 + wild_cards_for(season))
        last = item["last_playoffs"]
        others = max(1, len(TEAMS) - len(last))
        rest_rate = max(0.0, (spots - return_rate * len(last)) / others)
        bucket = by_week[item["week"]]
        for team in TEAMS:
            made = 1 if team in item["truth"]["playoffs"] else 0
            bucket["playoff"].append((odds[team]["playoff_pct"], made))
            bucket["division"].append((odds[team]["division_pct"], 1 if team in item["truth"]["division"] else 0))
            bucket["flat"].append((spots / len(TEAMS), made))
            bucket["return_rate"].append((return_rate if team in last else rest_rate, made))
            if team in last:
                bucket["last"].append((odds[team]["playoff_pct"], made))
    report = {"seasons": seasons, "runs": runs, "return_rate_used": round(return_rate, 3), "weeks": {}}
    for week in sorted(by_week):
        bucket = by_week[week]
        last = bucket["last"]
        report["weeks"][week] = {
            "playoff": _brier_logloss(bucket["playoff"]),
            "division": _brier_logloss(bucket["division"]),
            "baseline_flat_rate": _brier_logloss(bucket["flat"]),
            "baseline_last_season_playoffs": _brier_logloss(bucket["return_rate"]),
            "last_season_playoff_teams": {
                "teams": len(last),
                "predicted_return": round(sum(p for p, _ in last) / len(last), 3) if last else None,
                "actual_return": round(sum(y for _, y in last) / len(last), 3) if last else None,
            },
            "calibration": _calibration(bucket["playoff"]),
        }
    return report
