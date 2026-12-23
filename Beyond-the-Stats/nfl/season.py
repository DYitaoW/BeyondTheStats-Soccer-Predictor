"""Current NFL standings and a playoff simulation with the league's tiebreakers.

Each run plays out the remaining regular season week by week. A game's
starting probability comes from the model. A simulated result then nudges both
teams' strength for their later games (an Elo-style update in log-odds), so a
team that keeps winning in one run gets stronger in that run. Margins are drawn
too, which lets ties and the net-points tiebreakers happen. Playoff games use
the same model with the current season's team state, and the Super Bowl is
played at a neutral site.
"""
from __future__ import annotations

import math
import random
from collections import defaultdict
from statistics import NormalDist
from typing import Optional

from nfl import ingest, model
from nfl.features import features_for_matchup
from nfl.teams import TEAMS, team_info
from nfl.tiebreak import CONFERENCES, DIVISIONS, Standings

# Settings below were tuned with nfl.season_backtest on 2006-2015 playoff odds
# and checked on 2016-2025.
# Log-odds shift per unit of surprise after each simulated game (about Elo K 35).
HOT_K = 0.2
# Per-run spread of each team's true strength around its rating, in log-odds,
# before a game is played. It shrinks as sqrt(4 / (4 + games played)). Without
# it, preseason odds were overconfident: last season's playoff teams were given
# a 61% chance to return in 2016-2025, against 53% that did.
TEAM_SD_PRESEASON = 0.5
TEAM_SD = 0.0


def team_sd_for(games_played: float) -> float:
    return TEAM_SD_PRESEASON * math.sqrt(4.0 / (4.0 + max(0.0, games_played)))
MARGIN_SD = 13.5
# Share of regulation ties that are still tied after overtime.
TIE_AFTER_OVERTIME = 0.1
_NORMAL = NormalDist()


def build_tables(*, runs: int = 1500, seed: int = 2026) -> dict:
    season = ingest.current_nfl_season()
    context = model.load_context()
    bundle = model.load_bundle()
    games = [
        game
        for game in context["games"]
        if int(game.get("season") or 0) == season and game.get("game_type") == "REG"
    ]

    records = _empty_records()
    completed = []
    remaining = []
    for game in games:
        if game["home_score"] is None or game["away_score"] is None:
            remaining.append(game)
            continue
        _apply_result(records, game["home_team"], game["away_team"], game["home_score"], game["away_score"])
        completed.append((game["home_team"], game["away_team"], int(game["home_score"]) - int(game["away_score"])))

    predictor = _Predictor(context, bundle, season)
    remaining.sort(key=lambda game: (int(game.get("week") or 0), str(game.get("gameday") or ""), game["game_id"]))
    remaining_probs = [(game, predictor.game_prob(game)) for game in remaining]
    runs = max(1, int(runs))
    games_played = 2.0 * len(completed) / len(TEAMS)
    odds = _simulate(completed, remaining_probs, predictor, runs=runs, seed=seed, team_sd=team_sd_for(games_played))

    standings = Standings(completed, rng=random.Random(seed))
    conferences = {}
    for conference in CONFERENCES:
        divisions = {}
        for division in DIVISIONS:
            order = standings.division_order(conference, division)
            rows = [_row(team, records[team], odds[team]) for team in order]
            for index, row in enumerate(rows, start=1):
                row["division_rank"] = index
            divisions[division] = rows
        by_team = {row["team"]: row for rows in divisions.values() for row in rows}
        conference_rows = [by_team[team] for team in standings.conference_table(conference)]
        for index, row in enumerate(conference_rows, start=1):
            row["conference_rank"] = index
        conferences[conference] = {"divisions": divisions, "table": conference_rows}

    playoffs = []
    for conference in CONFERENCES:
        seeds = standings.seeds(conference)
        playoffs.append(
            {
                "conference": conference,
                "seeds": [
                    {
                        "seed": index,
                        "team": team,
                        "name": TEAMS[team][0],
                        "division_winner": index <= 4,
                    }
                    for index, team in enumerate(seeds, start=1)
                ],
            }
        )

    return {
        "ok": True,
        "season": season,
        "simulation_runs": runs,
        "remaining_games": len(remaining),
        "note": (
            "Standings and seeds use the NFL division and wild-card tiebreakers. Each run draws "
            "how far each team's true strength may be from its rating (wider early in the season), "
            "and each simulated result updates both teams' strength for their later games."
        ),
        "conferences": conferences,
        "playoff_picture": playoffs,
        "playoff_odds": [
            {
                "team": team,
                "name": TEAMS[team][0],
                "conference": TEAMS[team][1],
                "division": TEAMS[team][2],
                **odds[team],
            }
            for team in sorted(TEAMS, key=lambda abbr: (-odds[abbr]["super_bowl_pct"], -odds[abbr]["playoff_pct"], abbr))
        ],
    }


class _Predictor:
    """Model probabilities from one replayed team state for the current season."""

    def __init__(self, context: dict, bundle: dict, season: int) -> None:
        self._context = context
        self._bundle = bundle
        self._season = season
        self._pairs: dict[tuple[str, str, bool], float] = {}

    def _prob(self, game: dict) -> float:
        row = features_for_matchup(
            self._context["games"],
            self._context["team_weeks"],
            home_team=game["home_team"],
            away_team=game["away_team"],
            qb_weeks=self._context["qb_weeks"],
            injuries=self._context["injuries"],
            season=self._season,
            week=game.get("week"),
            game=game,
            state=self._context["state"],
        )
        return model.predict_row(self._bundle, row)

    def game_prob(self, game: dict) -> float:
        """A scheduled game, with its venue, rest, listed quarterbacks, and line."""
        return self._prob(game)

    def home_win_prob(self, home: str, away: str, game: dict | None = None, *, neutral: bool = False) -> float:
        if game is not None:
            return self._prob(game)
        key = (home, away, neutral)
        if key not in self._pairs:
            fake = {"home_team": home, "away_team": away, "season": self._season}
            if neutral:
                fake["location"] = "Neutral"
            self._pairs[key] = self._prob(fake)
        return self._pairs[key]


def _empty_records() -> dict:
    return {team: {"w": 0, "l": 0, "t": 0, "pf": 0, "pa": 0} for team in TEAMS}


def _apply_result(records: dict, home: str, away: str, home_score: int, away_score: int) -> None:
    if home not in records or away not in records:
        return
    records[home]["pf"] += int(home_score)
    records[home]["pa"] += int(away_score)
    records[away]["pf"] += int(away_score)
    records[away]["pa"] += int(home_score)
    if home_score > away_score:
        records[home]["w"] += 1
        records[away]["l"] += 1
    elif away_score > home_score:
        records[away]["w"] += 1
        records[home]["l"] += 1
    else:
        records[home]["t"] += 1
        records[away]["t"] += 1


def _pct(record: dict) -> float:
    games = record["w"] + record["l"] + record["t"]
    if games <= 0:
        return 0.0
    return (record["w"] + 0.5 * record["t"]) / games


def _row(team: str, record: dict, odds: dict) -> dict:
    info = team_info(team)
    games = record["w"] + record["l"] + record["t"]
    return {
        **info,
        "w": record["w"],
        "l": record["l"],
        "t": record["t"],
        "played": games,
        "pct": round(_pct(record), 3),
        "pf": record["pf"],
        "pa": record["pa"],
        "diff": record["pf"] - record["pa"],
        **odds,
    }


def _logit(p: float) -> float:
    p = min(0.999, max(0.001, p))
    return math.log(p / (1.0 - p))


def _sigmoid(x: float) -> float:
    return 1.0 / (1.0 + math.exp(-x))


def sample_margin(prob: float, rng: random.Random) -> int:
    """Home margin whose chance of being positive is about ``prob``; ties are rare."""
    prob = min(0.999, max(0.001, prob))
    mu = MARGIN_SD * _NORMAL.inv_cdf(prob)
    margin = int(round(rng.gauss(mu, MARGIN_SD)))
    if margin == 0:
        if rng.random() < TIE_AFTER_OVERTIME:
            return 0
        return 3 if rng.random() < prob else -3
    return margin


def _simulate(
    completed,
    remaining_probs,
    predictor: Optional[_Predictor],
    *,
    runs: int,
    seed: int,
    hot_k: Optional[float] = None,
    team_sd: Optional[float] = None,
    wild_cards: int = 3,
) -> dict:
    """Count playoff, division, conference, and title outcomes over ``runs`` seasons.

    Each run first draws a strength offset per team (``team_sd``, log-odds), for
    how wrong today's ratings may be, then plays the remaining games in order,
    moving both teams' offsets after each result (``hot_k``). With no
    predictor, only the regular season is played.
    """
    hot_k = HOT_K if hot_k is None else hot_k
    team_sd = TEAM_SD if team_sd is None else team_sd
    rng = random.Random(seed)
    counts = {
        team: {"playoff_pct": 0, "division_pct": 0, "conference_pct": 0, "super_bowl_pct": 0}
        for team in TEAMS
    }
    for _ in range(runs):
        results = list(completed)
        shift: dict[str, float] = defaultdict(float)
        if team_sd > 0:
            for team in TEAMS:
                shift[team] = rng.gauss(0.0, team_sd)
        for game, base_prob in remaining_probs:
            home, away = game["home_team"], game["away_team"]
            prob = _sigmoid(_logit(base_prob) + shift[home] - shift[away])
            margin = sample_margin(prob, rng)
            results.append((home, away, margin))
            outcome = 1.0 if margin > 0 else 0.0 if margin < 0 else 0.5
            delta = hot_k * (outcome - prob)
            shift[home] += delta
            shift[away] -= delta
        standings = Standings(results, rng=rng)
        champions = {}
        for conference in CONFERENCES:
            for division in DIVISIONS:
                counts[standings.division_winner(conference, division)]["division_pct"] += 1
            seeds = standings.seeds(conference, wild_cards)
            for team in seeds:
                counts[team]["playoff_pct"] += 1
            if predictor is not None:
                champions[conference] = _play_conference(seeds, predictor, rng, shift)
                counts[champions[conference]]["conference_pct"] += 1
        if predictor is not None:
            winner = _play_game(champions["AFC"], champions["NFC"], predictor, rng, shift, neutral=True)
            counts[winner]["super_bowl_pct"] += 1
    return {
        team: {key: round(value / runs, 4) for key, value in values.items()}
        for team, values in counts.items()
    }


def _play_conference(seeds: list[str], predictor: _Predictor, rng: random.Random, shift: dict) -> str:
    # seeds is 1..7. Seed 1 has a bye; the higher seed hosts every round.
    wild_card = [
        _play_seeded(seeds[1], seeds[6], seeds, predictor, rng, shift),
        _play_seeded(seeds[2], seeds[5], seeds, predictor, rng, shift),
        _play_seeded(seeds[3], seeds[4], seeds, predictor, rng, shift),
    ]
    remaining = sorted([seeds[0], *wild_card], key=seeds.index)
    finalists = [
        _play_seeded(remaining[0], remaining[3], seeds, predictor, rng, shift),
        _play_seeded(remaining[1], remaining[2], seeds, predictor, rng, shift),
    ]
    return _play_seeded(finalists[0], finalists[1], seeds, predictor, rng, shift)


def _play_seeded(team_a: str, team_b: str, seeds: list[str], predictor, rng, shift) -> str:
    if seeds.index(team_a) < seeds.index(team_b):
        home, away = team_a, team_b
    else:
        home, away = team_b, team_a
    return _play_game(home, away, predictor, rng, shift, neutral=False)


def _play_game(home: str, away: str, predictor: _Predictor, rng, shift, *, neutral: bool) -> str:
    base = predictor.home_win_prob(home, away, neutral=neutral)
    prob = _sigmoid(_logit(base) + shift.get(home, 0.0) - shift.get(away, 0.0))
    return home if rng.random() < prob else away
