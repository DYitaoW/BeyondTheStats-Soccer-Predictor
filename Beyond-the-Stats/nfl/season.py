"""Current NFL standings, projected tables, and playoff simulation."""
from __future__ import annotations

import json
import random
from collections import defaultdict

from nfl import ingest, store
from nfl.teams import TEAMS, team_info
from nfl.tiebreakers import StandingsBook, seed_conference, win_pct

_DIVISIONS = ("East", "North", "South", "West")
_CONFERENCES = ("AFC", "NFC")
_STAGE_KEYS = (
    "division_pct",
    "playoff_pct",
    "bye_pct",
    "wild_card_pct",
    "divisional_pct",
    "conference_game_pct",
    "conference_pct",
    "super_bowl_pct",
)


def build_real_tables() -> dict:
    """Live standings from completed regular-season games. Does not need the model."""
    season, games, touchdowns = _season_games()
    completed = [game for game in games if _played(game)]
    book = StandingsBook(completed, touchdowns)
    real = _grouped_tables(book, {team: {} for team in TEAMS}, rng=None)
    return {
        "ok": True,
        "season": season,
        "remaining_games": sum(1 for game in games if not _played(game)),
        "tiebreakers": "NFL division and conference procedures",
        "real": real,
        "overall": real["overall"],
        "conferences": real["conferences"],
    }


def _season_games() -> tuple[int, list[dict], dict]:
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
        touchdowns = _load_game_touchdowns(conn, season)
    finally:
        conn.close()
    return season, games, touchdowns


def build_tables(*, runs: int = 1500, seed: int = 2026) -> dict:
    season, games, touchdowns = _season_games()

    completed = [game for game in games if _played(game)]
    remaining = [game for game in games if not _played(game)]
    book = StandingsBook(completed, touchdowns)
    predictor = _Predictor()
    remaining_probs = [
        (game, predictor.home_win_prob(game["home_team"], game["away_team"], game))
        for game in remaining
    ]
    simulation = _simulate(
        completed,
        remaining_probs,
        predictor,
        touchdowns,
        runs=max(1, int(runs)),
        seed=seed,
    )
    real = _grouped_tables(book, simulation["odds"], rng=None)
    projected = _projected_tables(simulation)
    playoffs = _playoff_payload(book, real, simulation)

    return {
        "ok": True,
        "season": season,
        "simulation_runs": max(1, int(runs)),
        "remaining_games": len(remaining),
        "tiebreakers": "NFL division and conference procedures",
        "note": (
            "Real tables use completed regular-season games and official NFL tiebreakers. "
            "Projected tables and playoff odds come from simulating the remaining games. "
            "super_bowl_pct is the chance to win the Super Bowl; conference_pct is the chance to reach it."
        ),
        "real": real,
        "projected": projected,
        "odds": {
            "overall": projected["overall"],
            "conferences": {
                conference: projected["conferences"][conference]["table"]
                for conference in _CONFERENCES
            },
            "divisions": {
                f"{conference} {division}": projected["conferences"][conference]["divisions"][division]
                for conference in _CONFERENCES
                for division in _DIVISIONS
            },
        },
        "playoffs": playoffs,
        "conferences": real["conferences"],
        "overall": real["overall"],
        "playoff_picture": playoffs["real_seeds"],
        "playoff_odds": sorted(
            (
                {
                    "team": team,
                    "name": TEAMS[team][0],
                    "conference": TEAMS[team][1],
                    "division": TEAMS[team][2],
                    **simulation["odds"][team],
                }
                for team in TEAMS
            ),
            key=lambda row: (-row["super_bowl_pct"], -row["playoff_pct"], row["team"]),
        ),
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
        self._cache: dict[tuple[str, str, str], float] = {}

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


def _grouped_tables(book: StandingsBook, odds: dict, rng: random.Random | None) -> dict:
    conferences = {}
    overall = []
    for conference in _CONFERENCES:
        seeded = seed_conference(book, conference, rng)
        divisions = {}
        for division, order in seeded["divisions"].items():
            rows = []
            for index, team in enumerate(order, start=1):
                row = _team_row(team, book, odds[team])
                row["division_rank"] = index
                rows.append(row)
            divisions[division] = rows
        division_rank = {
            team: index
            for order in seeded["divisions"].values()
            for index, team in enumerate(order, start=1)
        }
        table = []
        for index, team in enumerate(seeded["table"], start=1):
            row = _team_row(team, book, odds[team])
            row["division_rank"] = division_rank[team]
            row["conference_rank"] = index
            row["playoff_seed"] = index if index <= 7 else None
            table.append(row)
        conferences[conference] = {"divisions": divisions, "table": table}
        overall.extend(table)
    overall.sort(key=lambda row: (-row["pct"], -row["diff"], -row["pf"], row["team"]))
    for index, row in enumerate(overall, start=1):
        row["overall_rank"] = index
    return {"overall": overall, "conferences": conferences, "rank_basis": "win percentage, then point differential"}


def _projected_tables(simulation: dict) -> dict:
    odds = simulation["odds"]
    expected = simulation["expected"]
    conferences = {}
    overall = []
    for conference in _CONFERENCES:
        divisions = {}
        table = []
        for division in _DIVISIONS:
            rows = []
            for team, info in TEAMS.items():
                if info[1] != conference or info[2] != division:
                    continue
                rows.append(_projected_row(team, expected[team], odds[team]))
            rows.sort(key=lambda row: (-row["division_pct"], -row["expected_wins"], row["team"]))
            for index, row in enumerate(rows, start=1):
                row["division_rank"] = index
            divisions[division] = rows
            table.extend(rows)
        table.sort(key=lambda row: (-row["playoff_pct"], -row["division_pct"], -row["expected_wins"], row["team"]))
        for index, row in enumerate(table, start=1):
            row["conference_rank"] = index
        conferences[conference] = {"divisions": divisions, "table": table}
        overall.extend(table)
    overall.sort(key=lambda row: (-row["super_bowl_pct"], -row["playoff_pct"], -row["expected_wins"], row["team"]))
    for index, row in enumerate(overall, start=1):
        row["overall_rank"] = index
    return {"overall": overall, "conferences": conferences}


def _playoff_payload(book: StandingsBook, real: dict, simulation: dict) -> dict:
    real_seeds = []
    projected_seeds = []
    for conference in _CONFERENCES:
        real_seeds.append(
            {
                "conference": conference,
                "seeds": [
                    {
                        "seed": row["playoff_seed"],
                        "team": row["team"],
                        "name": row["name"],
                        "division_winner": row["division_rank"] == 1,
                    }
                    for row in real["conferences"][conference]["table"]
                    if row.get("playoff_seed")
                ],
            }
        )
        projected_seeds.append(
            {
                "conference": conference,
                "seeds": _most_likely_seeds(conference, simulation["odds"]),
                "bracket": _projected_bracket(conference, simulation["odds"]),
            }
        )
    winners = {
        "afc": _leader(simulation["odds"], "conference_pct", conference="AFC"),
        "nfc": _leader(simulation["odds"], "conference_pct", conference="NFC"),
        "super_bowl": _leader(simulation["odds"], "super_bowl_pct"),
    }
    return {
        "real_seeds": real_seeds,
        "projected_seeds": projected_seeds,
        "stage_odds": [
            {
                "team": team,
                "name": TEAMS[team][0],
                "conference": TEAMS[team][1],
                "division": TEAMS[team][2],
                **{key: simulation["odds"][team][key] for key in _STAGE_KEYS},
                "division_position_odds": simulation["odds"][team]["division_position_odds"],
                "playoff_seed_odds": simulation["odds"][team]["playoff_seed_odds"],
            }
            for team in TEAMS
        ],
        "winners": winners,
    }


def _most_likely_seeds(conference: str, odds: dict) -> list[dict]:
    claimed = set()
    seeds = []
    for seed in range(1, 8):
        candidates = [
            team
            for team, info in TEAMS.items()
            if info[1] == conference and team not in claimed
        ]
        team = max(candidates, key=lambda abbr: (odds[abbr]["playoff_seed_odds"].get(str(seed), 0.0), abbr))
        claimed.add(team)
        seeds.append(
            {
                "seed": seed,
                "team": team,
                "name": TEAMS[team][0],
                "seed_pct": odds[team]["playoff_seed_odds"].get(str(seed), 0.0),
                "division_winner": seed <= 4,
            }
        )
    return seeds


def _projected_bracket(conference: str, odds: dict) -> list[dict]:
    seeds = _most_likely_seeds(conference, odds)
    by_seed = {row["seed"]: row for row in seeds}
    games = []
    for home_seed, away_seed in ((2, 7), (3, 6), (4, 5)):
        home = by_seed[home_seed]
        away = by_seed[away_seed]
        games.append(
            {
                "round": "wild_card",
                "home_seed": home_seed,
                "away_seed": away_seed,
                "home_team": home["team"],
                "away_team": away["team"],
                "home_advance_pct": home["seed_pct"],
                "away_advance_pct": away["seed_pct"],
            }
        )
    games.append({"round": "bye", "seed": 1, "team": by_seed[1]["team"], "seed_pct": by_seed[1]["seed_pct"]})
    return games


def _leader(odds: dict, key: str, conference: str | None = None) -> dict:
    teams = [team for team, info in TEAMS.items() if conference is None or info[1] == conference]
    team = max(teams, key=lambda abbr: (odds[abbr][key], abbr))
    return {"team": team, "name": TEAMS[team][0], "pct": odds[team][key]}


def _team_row(team: str, book: StandingsBook, odds: dict) -> dict:
    info = team_info(team)
    record = book.records[team]
    conference, division = info["conference"], info["division"]
    div = book.split_record(team, lambda game, opponent: TEAMS.get(opponent, ("", "", ""))[1:] == (conference, division))
    conf = book.split_record(team, lambda game, opponent: TEAMS.get(opponent, ("", ""))[1] == conference)
    home = book.split_record(team, lambda game, opponent: game["home_team"] == team)
    away = book.split_record(team, lambda game, opponent: game["away_team"] == team)
    played = record["w"] + record["l"] + record["t"]
    return {
        **info,
        "w": record["w"],
        "l": record["l"],
        "t": record["t"],
        "played": played,
        "pct": round(win_pct(record["w"], record["l"], record["t"]), 3),
        "pf": record["pf"],
        "pa": record["pa"],
        "diff": record["pf"] - record["pa"],
        "division_record": _record_text(div),
        "conference_record": _record_text(conf),
        "home_record": _record_text(home),
        "away_record": _record_text(away),
        "strength_of_victory": round(book.strength_of_victory(team), 3),
        "strength_of_schedule": round(book.strength_of_schedule(team), 3),
        **odds,
    }


def _projected_row(team: str, expected: dict, odds: dict) -> dict:
    info = team_info(team)
    return {
        **info,
        "expected_wins": expected["w"],
        "expected_losses": expected["l"],
        "expected_ties": expected["t"],
        "expected_pf": expected["pf"],
        "expected_pa": expected["pa"],
        **odds,
    }


def _record_text(split: dict) -> str:
    if split["t"]:
        return f"{split['w']}-{split['l']}-{split['t']}"
    return f"{split['w']}-{split['l']}"


def _simulate(completed, remaining_probs, predictor: _Predictor, touchdowns, *, runs: int, seed: int) -> dict:
    rng = random.Random(seed)
    counts = {team: _empty_counts() for team in TEAMS}
    expected = {team: {"w": 0.0, "l": 0.0, "t": 0.0, "pf": 0.0, "pa": 0.0} for team in TEAMS}
    for _ in range(runs):
        games = [dict(game) for game in completed]
        for game, probability in remaining_probs:
            games.append(_simulate_game(game, probability, rng))
        book = StandingsBook(games, touchdowns)
        for team in TEAMS:
            record = book.records[team]
            expected[team]["w"] += record["w"]
            expected[team]["l"] += record["l"]
            expected[team]["t"] += record["t"]
            expected[team]["pf"] += record["pf"]
            expected[team]["pa"] += record["pa"]
        champions = {}
        for conference in _CONFERENCES:
            seeded = seed_conference(book, conference, rng)
            for division, order in seeded["divisions"].items():
                counts[order[0]]["division"] += 1
                for position, team in enumerate(order, start=1):
                    counts[team]["division_position"][position] += 1
            seeds = seeded["seeds"]
            for seed_no, team in enumerate(seeds, start=1):
                counts[team]["playoff"] += 1
                counts[team]["playoff_seed"][seed_no] += 1
                if seed_no == 1:
                    counts[team]["bye"] += 1
                    counts[team]["divisional"] += 1
                else:
                    counts[team]["wild_card"] += 1
            advanced = _play_conference_rounds(seeds, predictor, rng, counts)
            champions[conference] = advanced
            counts[advanced]["conference"] += 1
        winner = _play_game(champions["AFC"], champions["NFC"], predictor, rng, neutral=True)
        counts[winner]["super_bowl"] += 1
    odds = {}
    for team in TEAMS:
        row = counts[team]
        odds[team] = {
            "division_pct": round(row["division"] / runs, 4),
            "playoff_pct": round(row["playoff"] / runs, 4),
            "bye_pct": round(row["bye"] / runs, 4),
            "wild_card_pct": round(row["wild_card"] / runs, 4),
            "divisional_pct": round(row["divisional"] / runs, 4),
            "conference_game_pct": round(row["conference_game"] / runs, 4),
            "conference_pct": round(row["conference"] / runs, 4),
            "super_bowl_pct": round(row["super_bowl"] / runs, 4),
            "division_position_odds": {
                str(position): round(row["division_position"][position] / runs, 4) for position in range(1, 5)
            },
            "playoff_seed_odds": {
                str(seed_no): round(row["playoff_seed"][seed_no] / runs, 4) for seed_no in range(1, 8)
            },
        }
        for key in ("w", "l", "t", "pf", "pa"):
            expected[team][key] = round(expected[team][key] / runs, 2)
    return {"odds": odds, "expected": expected}


def _empty_counts() -> dict:
    return {
        "division": 0,
        "playoff": 0,
        "bye": 0,
        "wild_card": 0,
        "divisional": 0,
        "conference_game": 0,
        "conference": 0,
        "super_bowl": 0,
        "division_position": defaultdict(int),
        "playoff_seed": defaultdict(int),
    }


def _simulate_game(game: dict, probability: float, rng: random.Random) -> dict:
    simulated = dict(game)
    home_wins = rng.random() < probability
    margin = 3 + rng.randrange(0, 15)
    winner_score = 17 + rng.randrange(0, 14)
    loser_score = max(0, winner_score - margin)
    if home_wins:
        simulated["home_score"] = winner_score
        simulated["away_score"] = loser_score
    else:
        simulated["home_score"] = loser_score
        simulated["away_score"] = winner_score
    simulated["simulated"] = True
    return simulated


def _play_conference_rounds(seeds: list[str], predictor: _Predictor, rng: random.Random, counts: dict) -> str:
    winners = {
        2: _higher_seed_game(seeds, 2, 7, predictor, rng),
        3: _higher_seed_game(seeds, 3, 6, predictor, rng),
        4: _higher_seed_game(seeds, 4, 5, predictor, rng),
    }
    for team in winners.values():
        counts[team]["divisional"] += 1
    remaining = [seeds[0], winners[2], winners[3], winners[4]]
    remaining.sort(key=lambda team: seeds.index(team))
    finalists = [
        _play_seeded(remaining[0], remaining[-1], seeds, predictor, rng),
        _play_seeded(remaining[1], remaining[2], seeds, predictor, rng),
    ]
    for team in finalists:
        counts[team]["conference_game"] += 1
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


def _load_game_touchdowns(conn, season: int) -> dict[tuple[str, str], int]:
    touchdowns = {}
    rows = conn.execute(
        "SELECT game_id, team, payload_json FROM nfl_team_week WHERE season = ?",
        (season,),
    )
    for row in rows:
        try:
            payload = json.loads(row["payload_json"])
        except json.JSONDecodeError:
            payload = {}
        touchdowns[(str(row["game_id"]), str(row["team"]))] = _touchdown_total(payload)
    return touchdowns


def _touchdown_total(payload: dict) -> int:
    total = 0
    for key in ("passing_tds", "rushing_tds", "def_tds", "fumble_recovery_tds", "pt_return_tds", "special_teams_tds"):
        try:
            total += int(float(payload.get(key) or 0))
        except (TypeError, ValueError):
            continue
    return total


def _played(game: dict) -> bool:
    return game.get("home_score") is not None and game.get("away_score") is not None
