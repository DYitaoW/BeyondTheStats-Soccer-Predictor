"""Official NFL division and conference tiebreakers.

Tie games count as half a win and half a loss. When a tiebreaker step
eliminates some clubs and leaves two or more tied, the procedure restarts
at the first step of the matching two-club or multi-club format.
"""
from __future__ import annotations

import random
from collections import defaultdict

from nfl.teams import TEAMS


def win_pct(wins: int, losses: int, ties: int) -> float:
    played = wins + losses + ties
    if played <= 0:
        return 0.0
    return (wins + 0.5 * ties) / played


class StandingsBook:
    """Completed or simulated regular-season results used by the tiebreakers."""

    def __init__(self, games: list[dict], game_touchdowns: dict[tuple[str, str], int] | None = None) -> None:
        self.games = [game for game in games if _scored(game)]
        self.game_touchdowns = dict(game_touchdowns or {})
        self.records = {
            team: {"w": 0, "l": 0, "t": 0, "pf": 0, "pa": 0, "td": 0, "td_allowed": 0}
            for team in TEAMS
        }
        self._by_team: dict[str, list[dict]] = defaultdict(list)
        for game in self.games:
            self._apply(game)

    def pct(self, team: str) -> float:
        record = self.records[team]
        return win_pct(record["w"], record["l"], record["t"])

    def division_pct(self, team: str) -> float:
        conference, division = TEAMS[team][1], TEAMS[team][2]
        return self._subset_pct(
            team,
            lambda game, opponent: TEAMS.get(opponent, ("", "", ""))[1:] == (conference, division),
        )

    def conference_pct(self, team: str) -> float:
        conference = TEAMS[team][1]
        return self._subset_pct(team, lambda game, opponent: TEAMS.get(opponent, ("", ""))[1] == conference)

    def head_to_head_pct(self, team: str, clubs: list[str]) -> float | None:
        others = set(clubs) - {team}
        wins = losses = ties = 0
        for game in self._by_team[team]:
            opponent = _opponent(game, team)
            if opponent not in others:
                continue
            result = _result_for(game, team)
            if result > 0:
                wins += 1
            elif result < 0:
                losses += 1
            else:
                ties += 1
        if wins + losses + ties == 0:
            return None
        return win_pct(wins, losses, ties)

    def common_pct(self, team: str, clubs: list[str], *, minimum: int = 0) -> float | None:
        opponents = None
        for club in clubs:
            played = {_opponent(game, club) for game in self._by_team[club]}
            opponents = played if opponents is None else opponents & played
        opponents = {opponent for opponent in (opponents or set()) if opponent not in set(clubs)}
        wins = losses = ties = 0
        for game in self._by_team[team]:
            if _opponent(game, team) not in opponents:
                continue
            result = _result_for(game, team)
            if result > 0:
                wins += 1
            elif result < 0:
                losses += 1
            else:
                ties += 1
        played = wins + losses + ties
        if played < minimum or played == 0:
            return None
        return win_pct(wins, losses, ties)

    def strength_of_victory(self, team: str) -> float:
        total = 0.0
        weight = 0.0
        for game in self._by_team[team]:
            result = _result_for(game, team)
            opponent = _opponent(game, team)
            if opponent not in self.records:
                continue
            if result > 0:
                total += self.pct(opponent)
                weight += 1.0
            elif result == 0:
                total += 0.5 * self.pct(opponent)
                weight += 0.5
        if weight <= 0:
            return 0.0
        return total / weight

    def strength_of_schedule(self, team: str) -> float:
        values = [
            self.pct(opponent)
            for game in self._by_team[team]
            for opponent in [_opponent(game, team)]
            if opponent in self.records
        ]
        if not values:
            return 0.0
        return sum(values) / len(values)

    def combined_rank(self, team: str, *, conference_only: bool) -> int:
        conference = TEAMS[team][1]
        pool = [
            other
            for other, info in TEAMS.items()
            if not conference_only or info[1] == conference
        ]
        scored = _rank_values(pool, lambda other: self.records[other]["pf"], reverse=True)
        allowed = _rank_values(pool, lambda other: self.records[other]["pa"], reverse=False)
        return scored[team] + allowed[team]

    def net_points(self, team: str, clubs: list[str] | None = None, *, conference_only: bool = False) -> int:
        opponents = None
        if clubs:
            shared = None
            for club in clubs:
                played = {_opponent(game, club) for game in self._by_team[club]}
                shared = played if shared is None else shared & played
            opponents = {opponent for opponent in (shared or set()) if opponent not in set(clubs)}
        total = 0
        for game in self._by_team[team]:
            opponent = _opponent(game, team)
            if opponents is not None and opponent not in opponents:
                continue
            if conference_only and TEAMS.get(opponent, ("", ""))[1] != TEAMS[team][1]:
                continue
            scored, allowed = _score_for(game, team)
            total += scored - allowed
        return total

    def net_touchdowns(self, team: str) -> int:
        record = self.records[team]
        return int(record["td"]) - int(record["td_allowed"])

    def split_record(self, team: str, predicate) -> dict:
        wins = losses = ties = 0
        for game in self._by_team[team]:
            opponent = _opponent(game, team)
            if not predicate(game, opponent):
                continue
            result = _result_for(game, team)
            if result > 0:
                wins += 1
            elif result < 0:
                losses += 1
            else:
                ties += 1
        return {"w": wins, "l": losses, "t": ties}

    def _subset_pct(self, team: str, predicate) -> float:
        split = self.split_record(team, predicate)
        return win_pct(split["w"], split["l"], split["t"])

    def _apply(self, game: dict) -> None:
        home = game["home_team"]
        away = game["away_team"]
        if home not in self.records or away not in self.records:
            return
        home_score = int(game["home_score"])
        away_score = int(game["away_score"])
        self.records[home]["pf"] += home_score
        self.records[home]["pa"] += away_score
        self.records[away]["pf"] += away_score
        self.records[away]["pa"] += home_score
        if home_score > away_score:
            self.records[home]["w"] += 1
            self.records[away]["l"] += 1
        elif away_score > home_score:
            self.records[away]["w"] += 1
            self.records[home]["l"] += 1
        else:
            self.records[home]["t"] += 1
            self.records[away]["t"] += 1
        game_id = str(game.get("game_id") or "")
        home_td = int(self.game_touchdowns.get((game_id, home), 0))
        away_td = int(self.game_touchdowns.get((game_id, away), 0))
        self.records[home]["td"] += home_td
        self.records[home]["td_allowed"] += away_td
        self.records[away]["td"] += away_td
        self.records[away]["td_allowed"] += home_td
        self._by_team[home].append(game)
        self._by_team[away].append(game)


def rank_division(teams: list[str], book: StandingsBook, rng: random.Random | None = None) -> list[str]:
    """Order one division, best record first, using the division tiebreakers."""
    return _rank_by_record(teams, book, scope="division", rng=rng)


def seed_conference(book: StandingsBook, conference: str, rng: random.Random | None = None) -> dict:
    """Return division order, playoff seeds, and conference display order."""
    divisions = {}
    winners = []
    rest = []
    for division in ("East", "North", "South", "West"):
        members = [team for team, info in TEAMS.items() if info[1] == conference and info[2] == division]
        ordered = rank_division(members, book, rng)
        divisions[division] = ordered
        winners.append(ordered[0])
        rest.extend(ordered[1:])
    ranked_winners = _rank_clubs(winners, book, scope="conference", rng=rng, division_order=divisions)
    wildcards = _select_wildcards(rest, book, divisions, rng)
    seeds = ranked_winners + wildcards
    remaining = [team for team in rest if team not in set(wildcards)]
    remaining_ordered = _rank_clubs(remaining, book, scope="conference", rng=rng, division_order=divisions) if remaining else []
    return {
        "divisions": divisions,
        "seeds": seeds,
        "table": seeds + remaining_ordered,
    }


def _select_wildcards(rest: list[str], book: StandingsBook, divisions: dict, rng: random.Random | None) -> list[str]:
    remaining = list(rest)
    chosen = []
    while remaining and len(chosen) < 3:
        best_pct = max(book.pct(team) for team in remaining)
        tied = [team for team in remaining if book.pct(team) == best_pct]
        winner = _pick_one(tied, book, scope="conference", rng=rng, division_order=divisions, reduce_divisions=True)
        chosen.append(winner)
        remaining.remove(winner)
    return chosen


def _rank_by_record(teams: list[str], book: StandingsBook, *, scope: str, rng: random.Random | None) -> list[str]:
    remaining = list(teams)
    ordered = []
    while remaining:
        best_pct = max(book.pct(team) for team in remaining)
        tied = [team for team in remaining if book.pct(team) == best_pct]
        winner = tied[0] if len(tied) == 1 else _pick_one(tied, book, scope=scope, rng=rng)
        ordered.append(winner)
        remaining.remove(winner)
    return ordered


def _rank_clubs(
    teams: list[str],
    book: StandingsBook,
    *,
    scope: str,
    rng: random.Random | None,
    division_order: dict | None = None,
) -> list[str]:
    remaining = list(teams)
    ordered = []
    while remaining:
        best_pct = max(book.pct(team) for team in remaining)
        tied = [team for team in remaining if book.pct(team) == best_pct]
        winner = tied[0] if len(tied) == 1 else _pick_one(
            tied, book, scope=scope, rng=rng, division_order=division_order, reduce_divisions=False
        )
        ordered.append(winner)
        remaining.remove(winner)
    return ordered


def _pick_one(
    tied: list[str],
    book: StandingsBook,
    *,
    scope: str,
    rng: random.Random | None,
    division_order: dict | None = None,
    reduce_divisions: bool = False,
) -> str:
    clubs = list(tied)
    if scope == "conference" and len(clubs) > 1:
        same_division = len({TEAMS[team][2] for team in clubs}) == 1
        if same_division:
            division_ranked = rank_division(clubs, book, rng)
            return division_ranked[0]
        if reduce_divisions and len(clubs) >= 3 and division_order:
            clubs = _one_per_division(clubs, division_order)
            if len(clubs) == 1:
                return clubs[0]
    return _break_tie(clubs, book, scope=scope, rng=rng)[0]


def _one_per_division(clubs: list[str], division_order: dict) -> list[str]:
    kept = []
    for division_teams in division_order.values():
        ranked = [team for team in division_teams if team in set(clubs)]
        if ranked:
            kept.append(ranked[0])
    return kept or list(clubs)


def _break_tie(clubs: list[str], book: StandingsBook, *, scope: str, rng: random.Random | None) -> list[str]:
    remaining = list(clubs)
    if len(remaining) <= 1:
        return remaining
    steps = _division_steps(book, remaining) if scope == "division" else _conference_steps(book, remaining)
    for step in steps:
        values = {team: step(team) for team in remaining}
        known = {team: value for team, value in values.items() if value is not None}
        if len(known) != len(remaining):
            continue
        best = max(known.values())
        leaders = [team for team in remaining if known[team] == best]
        if len(leaders) == 1:
            others = _break_tie([team for team in remaining if team != leaders[0]], book, scope=scope, rng=rng)
            return leaders + others
        if len(leaders) < len(remaining):
            ranked_leaders = _break_tie(leaders, book, scope=scope, rng=rng)
            trailers = _break_tie([team for team in remaining if team not in set(leaders)], book, scope=scope, rng=rng)
            return ranked_leaders + trailers
    ordered = sorted(remaining)
    if rng is not None:
        rng.shuffle(ordered)
    return ordered


def _division_steps(book: StandingsBook, clubs: list[str]):
    steps = [
        lambda team: book.head_to_head_pct(team, clubs),
        lambda team: book.division_pct(team),
        lambda team: book.common_pct(team, clubs),
        lambda team: book.conference_pct(team),
        lambda team: book.strength_of_victory(team),
        lambda team: book.strength_of_schedule(team),
        lambda team: -book.combined_rank(team, conference_only=True),
        lambda team: -book.combined_rank(team, conference_only=False),
        lambda team: book.net_points(team, clubs),
        lambda team: book.net_points(team),
        lambda team: book.net_touchdowns(team),
    ]
    return steps


def _conference_steps(book: StandingsBook, clubs: list[str]):
    steps = [
        lambda team: book.head_to_head_pct(team, clubs) if len(clubs) == 2 else _sweep_score(team, clubs, book),
        lambda team: book.conference_pct(team),
        lambda team: book.common_pct(team, clubs, minimum=4),
        lambda team: book.strength_of_victory(team),
        lambda team: book.strength_of_schedule(team),
        lambda team: -book.combined_rank(team, conference_only=True),
        lambda team: -book.combined_rank(team, conference_only=False),
        lambda team: book.net_points(team, conference_only=True),
        lambda team: book.net_points(team),
        lambda team: book.net_touchdowns(team),
    ]
    return steps


def _sweep_score(team: str, clubs: list[str], book: StandingsBook) -> float | None:
    """Head-to-head sweep: 1 if this club beat every other tied club, 0 if it lost to every one."""
    others = [club for club in clubs if club != team]
    if not others:
        return None
    results = []
    for other in others:
        pct = book.head_to_head_pct(team, [team, other])
        if pct is None:
            return None
        results.append(pct)
    if all(value == 1.0 for value in results):
        return 1.0
    if all(value == 0.0 for value in results):
        return 0.0
    return 0.5


def _rank_values(teams: list[str], key, *, reverse: bool) -> dict[str, int]:
    ordered = sorted(teams, key=key, reverse=reverse)
    ranks = {}
    index = 0
    while index < len(ordered):
        value = key(ordered[index])
        end = index
        while end < len(ordered) and key(ordered[end]) == value:
            end += 1
        rank = index + 1
        for team in ordered[index:end]:
            ranks[team] = rank
        index = end
    return ranks


def _scored(game: dict) -> bool:
    return game.get("home_score") is not None and game.get("away_score") is not None and game.get("home_score") != "" and game.get("away_score") != ""


def _opponent(game: dict, team: str) -> str:
    return game["away_team"] if game["home_team"] == team else game["home_team"]


def _result_for(game: dict, team: str) -> int:
    scored, allowed = _score_for(game, team)
    if scored > allowed:
        return 1
    if scored < allowed:
        return -1
    return 0


def _score_for(game: dict, team: str) -> tuple[int, int]:
    if game["home_team"] == team:
        return int(game["home_score"]), int(game["away_score"])
    return int(game["away_score"]), int(game["home_score"])
