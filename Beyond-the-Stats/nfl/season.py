"""Current NFL standings and a simple playoff simulation."""
from __future__ import annotations

import random
from collections import defaultdict

from nfl import ingest, store
from nfl.teams import TEAMS, team_info

_DIVISIONS = ("East", "North", "South", "West")
_CONFERENCES = ("AFC", "NFC")


def build_tables(*, runs: int = 1500, seed: int = 2026) -> dict:
    season = ingest.current_nfl_season()
    conn = store.connect()
    try:
        games = [
            dict(row)
            for row in conn.execute(
                """
                SELECT game_id, season, week, game_type, gameday, home_team, away_team, home_score, away_score,
                       home_rest, away_rest, home_qb_id, away_qb_id, home_qb_name, away_qb_name
                FROM nfl_games
                WHERE season = ? AND game_type = 'REG'
                ORDER BY gameday, game_id
                """,
                (season,),
            )
        ]
    finally:
        conn.close()

    records = _empty_records()
    remaining = []
    for game in games:
        if game["home_score"] is None or game["away_score"] is None:
            remaining.append(game)
            continue
        _apply_result(records, game["home_team"], game["away_team"], game["home_score"], game["away_score"])

    predictor = _Predictor()
    remaining_probs = [
        (game, predictor.home_win_prob(game["home_team"], game["away_team"], game))
        for game in remaining
    ]
    odds = _simulate(records, remaining_probs, predictor, runs=max(1, int(runs)), seed=seed)
    conferences = {}
    for conference in _CONFERENCES:
        divisions = {}
        conference_rows = []
        for division in _DIVISIONS:
            rows = [
                _row(team, records[team], odds[team])
                for team, info in TEAMS.items()
                if info[1] == conference and info[2] == division
            ]
            rows.sort(key=_standing_key)
            for index, row in enumerate(rows, start=1):
                row["division_rank"] = index
            divisions[division] = rows
            conference_rows.extend(rows)
        conference_rows.sort(key=_standing_key)
        for index, row in enumerate(conference_rows, start=1):
            row["conference_rank"] = index
        conferences[conference] = {"divisions": divisions, "table": conference_rows}

    playoffs = []
    for conference in _CONFERENCES:
        seeds = _seed_conference(records, conference)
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
        "simulation_runs": max(1, int(runs)),
        "remaining_games": len(remaining),
        "note": "Remaining regular-season games use the current model probability and are not re-featured after each simulated result.",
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
    def __init__(self) -> None:
        import joblib
        import numpy as np

        from nfl.features import FEATURE_NAMES, features_for_matchup
        from nfl.paths import nfl_model_file

        self._np = np
        self._feature_names = FEATURE_NAMES
        self._features_for_matchup = features_for_matchup
        self._bundle = joblib.load(nfl_model_file())
        conn = store.connect()
        try:
            self._games = store.load_games(conn)
            self._team_weeks = store.load_team_week_index(conn)
            self._qb_weeks = store.load_qb_week_index(conn)
            self._injuries = store.load_injury_index(conn)
        finally:
            conn.close()
        self._cache: dict[tuple[str, str], float] = {}

    def home_win_prob(self, home: str, away: str, game: dict | None = None) -> float:
        key = (home, away, str((game or {}).get("game_id") or ""))
        if key not in self._cache:
            scheduled = game or {}
            row = self._features_for_matchup(
                self._games,
                self._team_weeks,
                home_team=home,
                away_team=away,
                home_rest=scheduled.get("home_rest"),
                away_rest=scheduled.get("away_rest"),
                qb_weeks=self._qb_weeks,
                injuries=self._injuries,
                home_qb_id=str(scheduled.get("home_qb_id") or ""),
                away_qb_id=str(scheduled.get("away_qb_id") or ""),
                home_qb_name=str(scheduled.get("home_qb_name") or ""),
                away_qb_name=str(scheduled.get("away_qb_name") or ""),
                season=scheduled.get("season"),
                week=scheduled.get("week"),
            )
            vector = self._np.array(
                [[row["features"][name] for name in self._bundle["feature_names"]]],
                dtype=float,
            )
            self._cache[key] = float(self._bundle["model"].predict_proba(vector)[0, 1])
        return self._cache[key]


def _empty_records() -> dict:
    return {
        team: {"w": 0, "l": 0, "t": 0, "pf": 0, "pa": 0}
        for team in TEAMS
    }


def _apply_result(records: dict, home: str, away: str, home_score: int, away_score: int) -> None:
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


def _standing_key(row: dict) -> tuple:
    return (-row["pct"], -row["diff"], -row["pf"], row["team"])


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


def _rank_teams(records: dict, teams: list[str]) -> list[str]:
    return sorted(
        teams,
        key=lambda team: (-_pct(records[team]), -(records[team]["pf"] - records[team]["pa"]), -records[team]["pf"], team),
    )


def _seed_conference(records: dict, conference: str) -> list[str]:
    winners = []
    rest = []
    for division in _DIVISIONS:
        members = [team for team, info in TEAMS.items() if info[1] == conference and info[2] == division]
        ordered = _rank_teams(records, members)
        winners.append(ordered[0])
        rest.extend(ordered[1:])
    seeds = _rank_teams(records, winners) + _rank_teams(records, rest)[:3]
    return seeds


def _simulate(base_records, remaining_probs, predictor: _Predictor, *, runs: int, seed: int) -> dict:
    rng = random.Random(seed)
    counts = {
        team: {"playoff_pct": 0, "division_pct": 0, "conference_pct": 0, "super_bowl_pct": 0}
        for team in TEAMS
    }
    for _ in range(runs):
        records = {team: dict(values) for team, values in base_records.items()}
        for game, probability in remaining_probs:
            if rng.random() < probability:
                _apply_result(records, game["home_team"], game["away_team"], 1, 0)
            else:
                _apply_result(records, game["home_team"], game["away_team"], 0, 1)
        champions = {}
        for conference in _CONFERENCES:
            seeds = _seed_conference(records, conference)
            for team, info in TEAMS.items():
                if info[1] == conference and info[2] and _rank_teams(
                    records,
                    [member for member, member_info in TEAMS.items() if member_info[1] == conference and member_info[2] == info[2]],
                )[0] == team:
                    counts[team]["division_pct"] += 1
            for team in seeds:
                counts[team]["playoff_pct"] += 1
            champions[conference] = _play_conference(seeds, predictor, rng)
            counts[champions[conference]]["conference_pct"] += 1
        winner = _play_game(champions["AFC"], champions["NFC"], predictor, rng, neutral=True)
        counts[winner]["super_bowl_pct"] += 1
    return {
        team: {key: round(value / runs, 4) for key, value in values.items()}
        for team, values in counts.items()
    }


def _play_conference(seeds: list[str], predictor: _Predictor, rng: random.Random) -> str:
    # seeds is 1..7. Seed 1 has a bye.
    winners = {}
    winners[2] = _higher_seed_game(seeds, 2, 7, predictor, rng)
    winners[3] = _higher_seed_game(seeds, 3, 6, predictor, rng)
    winners[4] = _higher_seed_game(seeds, 4, 5, predictor, rng)
    remaining = [seeds[0], winners[2], winners[3], winners[4]]
    remaining.sort(key=lambda team: seeds.index(team))
    top = remaining[0]
    bottom = remaining[-1]
    middle = remaining[1:3]
    finalists = [
        _play_seeded(top, bottom, seeds, predictor, rng),
        _play_seeded(middle[0], middle[1], seeds, predictor, rng),
    ]
    return _play_seeded(finalists[0], finalists[1], seeds, predictor, rng)


def _higher_seed_game(seeds, seed_a: int, seed_b: int, predictor, rng) -> str:
    home = seeds[seed_a - 1]
    away = seeds[seed_b - 1]
    return home if rng.random() < predictor.home_win_prob(home, away) else away


def _play_seeded(team_a: str, team_b: str, seeds: list[str], predictor, rng) -> str:
    if seeds.index(team_a) < seeds.index(team_b):
        home, away = team_a, team_b
    else:
        home, away = team_b, team_a
    return home if rng.random() < predictor.home_win_prob(home, away) else away


def _play_game(team_a: str, team_b: str, predictor, rng, *, neutral: bool) -> str:
    if neutral:
        prob_a = 0.5 * (
            predictor.home_win_prob(team_a, team_b) + (1.0 - predictor.home_win_prob(team_b, team_a))
        )
        return team_a if rng.random() < prob_a else team_b
    return team_a if rng.random() < predictor.home_win_prob(team_a, team_b) else team_b
