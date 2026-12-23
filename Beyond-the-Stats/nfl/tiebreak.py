"""NFL standings with the league's division and wild-card tiebreakers.

Division ties, in order: head-to-head, division record, common games,
conference record, strength of victory, strength of schedule, net points in
common games, net points in all games, coin toss.

Wild-card ties: first keep only the highest club of each division (by the
division tiebreakers), then head-to-head (two clubs; for three or more, only a
club that beat, or lost to, every other club), conference record, common games
with at least four played, strength of victory, strength of schedule, net
points in conference games, net points in all games, coin toss.

Whenever a step separates some clubs but leaves more than one tied, the rest
start again from the first step. The points-ranking steps and net touchdowns
are not modelled; net points come next, then the coin toss.
"""
from __future__ import annotations

import random
from collections import defaultdict
from typing import Callable, Iterable, Optional

from nfl.teams import TEAMS

DIVISIONS = ("East", "North", "South", "West")
CONFERENCES = ("AFC", "NFC")

_EPS = 1e-12


class Standings:
    """Results of one season so far, as (home, away, home margin) triples."""

    def __init__(self, results: Iterable[tuple[str, str, int]], rng: Optional[random.Random] = None):
        self.rng = rng or random.Random(0)
        self.games: dict[str, list[tuple[str, float, int]]] = defaultdict(list)
        for home, away, margin in results:
            if home not in TEAMS or away not in TEAMS:
                continue
            score = 1.0 if margin > 0 else 0.0 if margin < 0 else 0.5
            self.games[home].append((away, score, margin))
            self.games[away].append((home, 1.0 - score, -margin))
        self._overall: dict[str, float] = {}
        self._division_order: dict[tuple[str, str], list[str]] = {}

    # ----------------------------------------------------------- records
    def record(self, team: str) -> tuple[int, int, int]:
        wins = losses = ties = 0
        for _, score, _ in self.games[team]:
            if score == 1.0:
                wins += 1
            elif score == 0.0:
                losses += 1
            else:
                ties += 1
        return wins, losses, ties

    def pct(self, team: str) -> float:
        if team not in self._overall:
            games = self.games[team]
            self._overall[team] = sum(score for _, score, _ in games) / len(games) if games else 0.0
        return self._overall[team]

    def _pct_where(self, team: str, keep: Callable[[str], bool]) -> float:
        picked = [score for opp, score, _ in self.games[team] if keep(opp)]
        return sum(picked) / len(picked) if picked else 0.0

    def _net_where(self, team: str, keep: Callable[[str], bool]) -> float:
        return float(sum(margin for opp, _, margin in self.games[team] if keep(opp)))

    def head_to_head(self, team: str, group: list[str]) -> float:
        others = set(group) - {team}
        return self._pct_where(team, lambda opp: opp in others)

    def division_pct(self, team: str) -> float:
        conf, div = TEAMS[team][1], TEAMS[team][2]
        return self._pct_where(team, lambda opp: opp != team and TEAMS[opp][1] == conf and TEAMS[opp][2] == div)

    def conference_pct(self, team: str) -> float:
        conf = TEAMS[team][1]
        return self._pct_where(team, lambda opp: TEAMS[opp][1] == conf)

    def common_opponents(self, group: list[str]) -> set[str]:
        sets = [{opp for opp, _, _ in self.games[team]} for team in group]
        common = set.intersection(*sets) if sets else set()
        return common - set(group)

    def common_pct(self, team: str, common: set[str]) -> float:
        return self._pct_where(team, lambda opp: opp in common)

    def common_games(self, team: str, common: set[str]) -> int:
        return sum(1 for opp, _, _ in self.games[team] if opp in common)

    def strength_of_victory(self, team: str) -> float:
        beaten = [opp for opp, score, _ in self.games[team] if score == 1.0]
        return self._combined(beaten)

    def strength_of_schedule(self, team: str) -> float:
        return self._combined([opp for opp, _, _ in self.games[team]])

    def _combined(self, teams: list[str]) -> float:
        points = games = 0.0
        for opp in teams:
            played = self.games[opp]
            points += sum(score for _, score, _ in played)
            games += len(played)
        return points / games if games else 0.0

    def net_points(self, team: str) -> float:
        return self._net_where(team, lambda opp: True)

    def net_conference(self, team: str) -> float:
        conf = TEAMS[team][1]
        return self._net_where(team, lambda opp: TEAMS[opp][1] == conf)

    def net_common(self, team: str, common: set[str]) -> float:
        return self._net_where(team, lambda opp: opp in common)

    # ------------------------------------------------------------ ordering
    def division_order(self, conference: str, division: str) -> list[str]:
        key = (conference, division)
        if key not in self._division_order:
            members = [team for team, info in TEAMS.items() if info[1] == conference and info[2] == division]
            self._division_order[key] = self._order(members, self._pick_division)
        return self._division_order[key]

    def division_winner(self, conference: str, division: str) -> str:
        return self.division_order(conference, division)[0]

    def conference_order(self, teams: list[str]) -> list[str]:
        """Order clubs of one conference with the wild-card tiebreakers."""
        return self._order(teams, self._pick_wildcard)

    def seeds(self, conference: str, wild_cards: int = 3) -> list[str]:
        """Four division winners, then ``wild_cards`` wild cards (2 before 2020)."""
        winners = [self.division_winner(conference, division) for division in DIVISIONS]
        rest = [team for team, info in TEAMS.items() if info[1] == conference and team not in winners]
        return self.conference_order(winners) + self.conference_order(rest)[:wild_cards]

    def conference_table(self, conference: str) -> list[str]:
        winners = [self.division_winner(conference, division) for division in DIVISIONS]
        rest = [team for team, info in TEAMS.items() if info[1] == conference and team not in winners]
        return self.conference_order(winners) + self.conference_order(rest)

    def _order(self, teams: list[str], pick: Callable[[list[str]], str]) -> list[str]:
        by_pct: dict[float, list[str]] = defaultdict(list)
        for team in teams:
            by_pct[self.pct(team)].append(team)
        out = []
        for value in sorted(by_pct, reverse=True):
            remaining = sorted(by_pct[value])
            while remaining:
                best = remaining[0] if len(remaining) == 1 else pick(remaining)
                out.append(best)
                remaining.remove(best)
        return out

    def _pick_division(self, group: list[str]) -> str:
        if len(group) == 1:
            return group[0]
        common = self.common_opponents(group)
        steps = (
            lambda t: self.head_to_head(t, group),
            self.division_pct,
            lambda t: self.common_pct(t, common),
            self.conference_pct,
            self.strength_of_victory,
            self.strength_of_schedule,
            lambda t: self.net_common(t, common),
            self.net_points,
        )
        return self._apply(group, steps, self._pick_division)

    def _pick_wildcard(self, group: list[str]) -> str:
        # Keep only the best club from each division.
        candidates = []
        for division in DIVISIONS:
            members = [team for team in group if TEAMS[team][2] == division]
            if not members:
                continue
            order = self.division_order(TEAMS[members[0]][1], division)
            candidates.append(min(members, key=order.index))
        if len(candidates) == 1:
            return candidates[0]
        group = sorted(candidates)
        common = self.common_opponents(group)
        enough_common = all(self.common_games(team, common) >= 4 for team in group)
        steps = (
            lambda t: self._wildcard_head_to_head(t, group),
            self.conference_pct,
            (lambda t: self.common_pct(t, common)) if enough_common else (lambda t: 0.0),
            self.strength_of_victory,
            self.strength_of_schedule,
            self.net_conference,
            self.net_points,
        )
        return self._apply(group, steps, self._pick_wildcard)

    def _wildcard_head_to_head(self, team: str, group: list[str]) -> float:
        others = [opp for opp in group if opp != team]
        met = {opp: [] for opp in others}
        for opp, score, _ in self.games[team]:
            if opp in met:
                met[opp].append(score)
        if len(group) == 2:
            scores = met[others[0]]
            return sum(scores) / len(scores) if scores else 0.0
        if all(met[opp] and all(score == 1.0 for score in met[opp]) for opp in others):
            return 1.0
        if all(met[opp] and all(score == 0.0 for score in met[opp]) for opp in others):
            return -1.0
        return 0.0

    def _apply(self, group: list[str], steps, restart: Callable[[list[str]], str]) -> str:
        for step in steps:
            values = {team: step(team) for team in group}
            top = max(values.values())
            keep = sorted(team for team in group if values[team] >= top - _EPS)
            if len(keep) == 1:
                return keep[0]
            if len(keep) < len(group):
                return restart(keep)
        return self.rng.choice(sorted(group))
