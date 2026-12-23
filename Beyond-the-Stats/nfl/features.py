"""Pregame NFL features. A game's own score, box score, and injuries are not inputs.

``FeatureState`` replays completed games in date order and answers "what did we
know before this kickoff". Games that share a kickoff date are featured before
any of them is recorded, so a same-day result never leaks into another row.

Team strength blends three things:

* an Elo rating that moves with the margin of victory and reverts a third of
  the way to the mean each offseason;
* opponent-adjusted EPA per play, where the season so far is blended with last
  season's value regressed toward the league average (the prior counts as
  ``prior_games`` games, so it fades as the season goes on);
* recent form, an exponentially weighted average of the last few games that
  is only partly carried into a new season.

Quarterbacks are valued by shrunk EPA per dropback with older seasons
discounted. ``qb_drop`` is how much worse the expected starter is than the
team's usual starter. Training uses the starter who actually played. For a game
that has not been played, the listed starter is used, and when that player (or
the usual starter, if none is listed) is ruled out on the injury report, the
team's next quarterback is used instead.

Betting lines are kept in ``row["market"]``, apart from ``row["features"]``,
so they reach the market model but are never returned by the API.
"""
from __future__ import annotations

import math
from collections import defaultdict
from datetime import date
from typing import Iterable, Optional

# Inputs of the model used when a game has no betting line: one feature per
# idea, so no two inputs measure the same thing and every weight keeps the
# expected sign. Point margin, win rate, passing EPA, takeaways, EPA form,
# division and weather are still computed (and shown in the API) but are not
# inputs: with Elo and EPA already in, they flipped signs and made held-out
# seasons slightly worse, and weather is only filled in after a game is played.
FEATURE_NAMES = (
    "elo_diff",
    "off_epa_diff",
    "def_epa_diff",
    "qb_value_diff",
    "qb_drop_diff",
    "form_margin_diff",
    "rest_diff",
    "home_field",
    "skill_missing_diff",
    "altitude",
)

MARKET_KEYS = ("market_logit", "spread_line", "total_line")

# Inputs of the model used when a game has a betting line. Team stats on top of
# the line did not improve held-out results.
MARKET_FEATURE_NAMES = MARKET_KEYS

SEASON_DECAY = 0.85

# Tuned on 2009-2018 by coordinate descent on walk-forward log loss.
PARAMS = {
    "elo_k": 25.0,
    "elo_hfa": 30.0,
    "elo_revert": 1.0 / 3.0,
    "elo_mean": 1505.0,
    "prior_games": 10.0,
    "prior_regress": 0.5,
    "form_alpha": 0.2,
    "form_carry": 0.5,
    "qb_k": 75.0,
    "qb_prior": -0.2,
    "qb_decay": 0.8,
    "league_prior_games": 32.0,
    "spread_to_logit": 0.14,
    # Skill players (RB, FB, WR, TE): production is an average of receiving
    # plus rushing EPA per game, weighted toward recent games and shrunk for
    # players with few games. Players count toward a team for ``skill_window``
    # of its games after their last appearance for it.
    "skill_alpha": 0.2,
    "skill_window": 4,
    "skill_shrink": 4.0,
    "skill_carry": 0.6,
    "skill_questionable": 0.3,
}

_OUT_STATUSES = {"out", "doubtful", "injured reserve", "ir"}
# Weekly roster statuses that mean the player is with the team this week.
# INA (game-day inactive) counts as with the team: that list comes out just
# before kickoff, so the injury report decides instead.
_ON_TEAM_STATUSES = {"ACT", "INA"}
_EPA_KEYS = ("off_pp", "def_pp", "adj_off", "adj_def", "pass_pp", "off_epa_game", "def_epa_game")
_LEAGUE_DEFAULTS = {"wins": 0.5, "pf": 21.5, "pa": 21.5}
_DEFAULT_PLAYS = 63.0
_MAX_INJURY_WEEK = 23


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
        number = float(text)
    except ValueError:
        return None
    if math.isnan(number):
        return None
    return number


def _int(value) -> int:
    number = _num(value)
    return 0 if number is None else int(number)


def _mean(values: list[float]) -> float:
    if not values:
        return 0.0
    return sum(values) / len(values)


def _parse_day(value) -> Optional[date]:
    text = str(value or "").strip()[:10]
    if len(text) != 10:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _american_to_prob(value: Optional[float]) -> Optional[float]:
    if value is None or value == 0:
        return None
    if value < 0:
        return -value / (-value + 100.0)
    return 100.0 / (value + 100.0)


def _is_completed(game: dict) -> bool:
    return game.get("home_score") is not None and game.get("away_score") is not None and game.get("home_score") != "" and game.get("away_score") != ""


def is_neutral(game: dict) -> bool:
    return str(game.get("location") or "").strip().lower() == "neutral"


_REPORTED_WEEKS: dict[int, tuple[int, set]] = {}
_ROSTER_LABELS = {"RES": "Reserve", "DEV": "Practice squad", "": "Not on roster"}


def _reported_weeks(injuries: dict) -> set:
    """(season, week, team) triples that have an injury report."""
    key = id(injuries)
    cached = _REPORTED_WEEKS.get(key)
    if cached is None or cached[0] != len(injuries):
        cached = (len(injuries), {(k[0], k[1], k[2]) for k in injuries})
        _REPORTED_WEEKS.clear()
        _REPORTED_WEEKS[key] = cached
    return cached[1]


def roster_label(status: Optional[str]) -> str:
    return _ROSTER_LABELS.get(status or "", status or "")


def injury_status(injuries: dict, season: int, week: Optional[int], team: str, player_id: str) -> str:
    """Report status for a week. With no week, the latest report of that season.

    When the team's report for that week is not out yet, the most recent report
    from the previous two weeks is used, so a player ruled out stays out until
    a new report says otherwise.
    """
    if not injuries or not player_id or not season:
        return ""
    if week:
        week = int(week)
        status = injuries.get((season, week, team, player_id))
        if status is None and week > 1:
            reported = _reported_weeks(injuries)
            if (season, week, team) not in reported:
                for back in (1, 2):
                    if (season, week - back, team) in reported:
                        status = injuries.get((season, week - back, team, player_id))
                        break
        return str(status or "")
    for wk in range(_MAX_INJURY_WEEK, 0, -1):
        status = injuries.get((season, wk, team, player_id))
        if status is not None:
            return str(status or "")
    return ""


def roster_status(rosters: dict, season: int, week: Optional[int], team: str, player_id: str) -> Optional[str]:
    """Roster status that week, "" when not on the roster, None when no roster is stored."""
    if not rosters or not season:
        return None
    if week:
        roster = rosters.get((season, int(week), team))
    else:
        roster = None
        for wk in range(_MAX_INJURY_WEEK, 0, -1):
            roster = rosters.get((season, wk, team))
            if roster is not None:
                break
    if roster is None:
        return None
    return roster.get(player_id, "")


class FeatureState:
    """Everything known about teams and quarterbacks after the games recorded so far."""

    def __init__(
        self,
        team_weeks: Optional[dict] = None,
        qb_weeks: Optional[dict] = None,
        params: Optional[dict] = None,
        *,
        skill_weeks: Optional[dict] = None,
        rosters: Optional[dict] = None,
    ):
        self.p = dict(PARAMS)
        self.p.update(params or {})
        self.team_weeks = team_weeks or {}
        self.qb_weeks = qb_weeks or {}
        self.skill_weeks = skill_weeks or {}
        self.rosters = rosters or {}
        # player -> {"value", "games", "season", "team", "position", "name"}
        self.skill: dict[str, dict] = {}
        self.team_recent: dict[str, dict[str, int]] = defaultdict(dict)  # team -> player -> team game index
        self.team_games: dict[str, int] = defaultdict(int)
        self.seasons: dict = defaultdict(lambda: defaultdict(float))  # (season, team) -> sums
        self.league: dict = defaultdict(lambda: defaultdict(float))  # season -> sums over team games
        self.elo: dict[str, float] = {}
        self.elo_season: dict[str, int] = {}
        self.form: dict[str, dict] = {}
        self.last_day: dict[str, tuple[int, date]] = {}
        self.played: dict[str, int] = defaultdict(int)
        self.qb_season: dict = defaultdict(lambda: defaultdict(lambda: [0.0, 0.0]))  # player -> season -> [epa, plays]
        self.team_qb: dict = defaultdict(lambda: defaultdict(float))  # (season, team) -> player -> plays
        self.qb_recent: dict[str, list[float]] = defaultdict(list)
        self.qb_name: dict[str, str] = {}
        self.latest_season = 0
        self._version = 0
        self._rank_cache: dict = {}

    # ------------------------------------------------------------------ ratings
    def league_mean(self, season: int, key: str) -> float:
        count = "epa_games" if key in _EPA_KEYS else "games"
        default = _LEAGUE_DEFAULTS.get(key, 0.0)
        prev = self.league.get(season - 1)
        prev_mean = prev[key] / prev[count] if prev and prev[count] else default
        cur = self.league.get(season)
        if not cur or not cur[count]:
            return prev_mean
        k = self.p["league_prior_games"]
        return (cur[key] + k * prev_mean) / (cur[count] + k)

    def rating(self, team: str, season: int, key: str) -> float:
        """Season-so-far mean blended with last season regressed toward the league."""
        count = "epa_games" if key in _EPA_KEYS else "games"
        league = self.league_mean(season, key)
        prev = self.seasons.get((season - 1, team))
        if prev and prev[count] > 0:
            r = self.p["prior_regress"]
            prior = (prev[key] / prev[count]) * (1.0 - r) + league * r
        else:
            prior = league
        cur = self.seasons.get((season, team))
        n = cur[count] if cur else 0.0
        total = cur[key] if cur else 0.0
        k = self.p["prior_games"]
        return (total + k * prior) / (n + k)

    def elo_for(self, team: str, season: int) -> float:
        mean = self.p["elo_mean"]
        rating = self.elo.get(team, mean)
        last = self.elo_season.get(team)
        if last is not None and season and last != season:
            revert = self.p["elo_revert"]
            rating = rating * (1.0 - revert) + mean * revert
        return rating

    def form_for(self, team: str, season: int) -> tuple[float, float]:
        form = self.form.get(team)
        if not form:
            return 0.0, 0.0
        carry = 1.0 if form["season"] == season else self.p["form_carry"]
        return form["net"] * carry, form["margin"] * carry

    # ------------------------------------------------------------ quarterbacks
    def qb_value(self, player_id: str, season: int) -> float:
        k = self.p["qb_k"]
        prior = self.p["qb_prior"]
        hist = self.qb_season.get(player_id) if player_id else None
        if not hist:
            return prior
        num = k * prior
        den = k
        decay = self.p["qb_decay"]
        for qb_season, (epa, dropbacks) in hist.items():
            if qb_season > season:
                continue
            weight = decay ** (season - qb_season)
            num += weight * epa
            den += weight * dropbacks
        return num / den

    def _ranked_qbs(self, team: str, season: int) -> list[str]:
        for key in ((season, team), (season - 1, team)):
            usage = self.team_qb.get(key)
            if usage:
                return sorted(usage, key=lambda pid: (-usage[pid], pid))
        return []

    def primary_qb(self, team: str, season: int) -> str:
        ranked = self._ranked_qbs(team, season)
        return ranked[0] if ranked else ""

    def next_qb(self, team: str, season: int, exclude: str, week: Optional[int] = None, injuries: Optional[dict] = None) -> str:
        """Next quarterback by playing time who is with the team and not ruled out."""
        fallback = ""
        for player_id in self._ranked_qbs(team, season):
            if player_id == exclude:
                continue
            fallback = fallback or player_id
            if self.qb_available(team, season, week, player_id, injuries) is False:
                continue
            return player_id
        return fallback

    def qb_available(self, team: str, season: int, week: Optional[int], player_id: str, injuries: Optional[dict]) -> Optional[bool]:
        """False when ruled out or not on the team's roster; None when nothing is known."""
        status = injury_status(injuries or {}, season, week, team, player_id)
        if status.strip().lower() in _OUT_STATUSES:
            return False
        on_roster = roster_status(self.rosters, season, week, team, player_id)
        if on_roster is not None and on_roster not in _ON_TEAM_STATUSES:
            return False
        return None if on_roster is None and not status else True

    def expected_qb(self, game: dict, side: str, injuries: Optional[dict] = None) -> dict:
        team = game[f"{side}_team"]
        season = _int(game.get("season"))
        week = _int(game.get("week")) or None
        listed_id = str(game.get(f"{side}_qb_id") or "").strip()
        listed_name = str(game.get(f"{side}_qb_name") or "").strip()
        primary = self.primary_qb(team, season)
        candidate = listed_id or primary
        status = injury_status(injuries or {}, season, week, team, candidate)
        unavailable = self.qb_available(team, season, week, candidate, injuries) is False if candidate else False
        on_roster = roster_status(self.rosters, season, week, team, candidate) if candidate else None
        # A listed starter on the practice squad is usually elevated for the game.
        if unavailable and candidate == listed_id and on_roster == "DEV" and status.strip().lower() not in _OUT_STATUSES:
            unavailable = False
        if unavailable and not status:
            status = roster_label(on_roster)
        starter = candidate
        name = listed_name if candidate == listed_id else ""
        # A finished game's listed starter is the one who played. For a game not
        # yet played, swap in the next quarterback when the listed or usual
        # starter is ruled out, on reserve, or no longer on the roster.
        if unavailable and not _is_completed(game):
            starter = self.next_qb(team, season, exclude=candidate, week=week, injuries=injuries)
            name = ""
        value = self.qb_value(starter, season)
        primary_value = self.qb_value(primary, season) if primary else value
        return {
            "player_id": starter,
            "name": name or self.qb_name.get(starter) or "",
            "primary_id": primary,
            "listed_id": listed_id,
            "backup": bool(primary and starter != primary),
            "unavailable": unavailable,
            "injury_status": status,
            "passing_epa": _mean(self.qb_recent.get(starter, [])[-4:]),
            "value": value,
            "drop": primary_value - value,
        }

    # ------------------------------------------------------------ skill players
    def skill_value(self, player_id: str, season: int) -> float:
        info = self.skill.get(player_id)
        if not info:
            return 0.0
        value = info["value"] * info["games"] / (info["games"] + self.p["skill_shrink"])
        if info["season"] != season:
            value *= self.p["skill_carry"]
        return value

    def availability(self, team: str, season: int, week: Optional[int], player_id: str, injuries: Optional[dict]) -> tuple[float, str]:
        """(share missing, status). 1 when ruled out, on reserve, or off the roster; partial when questionable."""
        status = injury_status(injuries or {}, season, week, team, player_id)
        lowered = status.strip().lower()
        if lowered in _OUT_STATUSES:
            return 1.0, status
        on_roster = roster_status(self.rosters, season, week, team, player_id)
        if on_roster is not None and on_roster not in _ON_TEAM_STATUSES:
            return 1.0, roster_label(on_roster)
        if lowered == "questionable":
            return self.p["skill_questionable"], status
        return 0.0, status

    def recent_skill_players(self, team: str) -> list[str]:
        """Skill players who played for the team within its last ``skill_window`` games."""
        window = self.p["skill_window"]
        played = self.team_games.get(team, 0)
        return [pid for pid, index in self.team_recent.get(team, {}).items() if played - index < window]

    def skill_report(self, game: dict, side: str, injuries: Optional[dict] = None) -> dict:
        """Recent production of the team's skill players who are expected to miss the game.

        A player counts toward the team when he played for it within its last
        ``skill_window`` games. He is missing when the injury report rules him
        out, or the weekly roster has him on reserve or no longer on the team.
        A questionable player counts as partly missing.
        """
        team = game[f"{side}_team"]
        season = _int(game.get("season"))
        week = _int(game.get("week")) or None
        missing = 0.0
        out = []
        for player_id in self.recent_skill_players(team):
            value = self.skill_value(player_id, season)
            if value <= 0:
                continue
            share, status = self.availability(team, season, week, player_id, injuries)
            if share <= 0:
                continue
            missing += share * value
            if value < 0.2:
                continue  # counted, but too small to list
            info = self.skill[player_id]
            out.append(
                {
                    "player_id": player_id,
                    "name": info.get("name") or "",
                    "position": info.get("position") or "",
                    "status": status,
                    "epa_per_game": round(value, 3),
                }
            )
        out.sort(key=lambda item: -item["epa_per_game"])
        return {"missing": missing, "out": out}

    # ---------------------------------------------------------------- context
    def rest_for(self, team: str, game: dict, side: str) -> float:
        rest = _num(game.get(f"{side}_rest"))
        if rest is not None:
            return rest
        season = _int(game.get("season"))
        day = _parse_day(game.get("gameday"))
        last = self.last_day.get(team)
        if day and last and last[0] == season:
            return float(min(14, max(3, (day - last[1]).days)))
        return 7.0

    def market_for(self, game: dict) -> Optional[dict]:
        spread = _num(game.get("spread_line"))
        home_ml = _american_to_prob(_num(game.get("home_moneyline")))
        away_ml = _american_to_prob(_num(game.get("away_moneyline")))
        s2l = self.p["spread_to_logit"]
        if home_ml and away_ml:
            prob = min(0.99, max(0.01, home_ml / (home_ml + away_ml)))
            logit = math.log(prob / (1.0 - prob))
        elif spread is not None:
            logit = spread * s2l
        else:
            return None
        total = _num(game.get("total_line"))
        return {
            "market_logit": logit,
            "spread_line": spread if spread is not None else logit / s2l,
            "total_line": total if total is not None else 44.0,
        }

    # ------------------------------------------------------------------- rows
    def row_for(self, game: dict, injuries: Optional[dict] = None) -> dict:
        home = game["home_team"]
        away = game["away_team"]
        season = _int(game.get("season")) or self.latest_season
        game = dict(game, season=season)
        home_qb = self.expected_qb(game, "home", injuries)
        away_qb = self.expected_qb(game, "away", injuries)
        home_skill = self.skill_report(game, "home", injuries)
        away_skill = self.skill_report(game, "away", injuries)
        elo_diff = self.elo_for(home, season) - self.elo_for(away, season)

        def diff(key: str) -> float:
            return self.rating(home, season, key) - self.rating(away, season, key)

        home_form = self.form_for(home, season)
        away_form = self.form_for(away, season)
        rest = self.rest_for(home, game, "home") - self.rest_for(away, game, "away")
        roof = str(game.get("roof") or "").strip().lower()
        outdoor = roof not in {"dome", "closed"}
        wind = (_num(game.get("wind")) or 0.0) if outdoor else 0.0
        temp = _num(game.get("temp"))
        cold = 1.0 if outdoor and temp is not None and temp < 35 else 0.0
        div = 1.0 if _num(game.get("div_game")) == 1 else 0.0
        pass_diff = diff("pass_pp")
        features = {
            "elo_diff": elo_diff,
            "off_epa_diff": diff("adj_off"),
            "def_epa_diff": -diff("adj_def"),
            "pass_epa_diff": pass_diff,
            "point_diff": diff("margin"),
            "win_rate_diff": diff("wins"),
            "takeaway_diff": diff("takeaways"),
            "form_epa_diff": home_form[0] - away_form[0],
            "form_margin_diff": home_form[1] - away_form[1],
            "qb_value_diff": home_qb["value"] - away_qb["value"],
            "qb_drop_diff": away_qb["drop"] - home_qb["drop"],
            "rest_diff": max(-7.0, min(7.0, rest)),
            "home_field": 0.0 if is_neutral(game) else 1.0,
            "div_game": div,
            "div_elo": div * elo_diff,
            "wind": wind,
            "wind_pass": wind * pass_diff,
            "cold": cold,
            "skill_missing_diff": away_skill["missing"] - home_skill["missing"],
            # Denver home games. Team-by-team home edges were tested and did not
            # carry over from one span of seasons to the next; altitude did.
            "altitude": 1.0 if not is_neutral(game) and str(game.get("stadium_id") or "").startswith("DEN") else 0.0,
        }
        label = None
        if _is_completed(game):
            home_score = int(game["home_score"])
            away_score = int(game["away_score"])
            if home_score != away_score:
                label = 1 if home_score > away_score else 0
        return {
            "game_id": game.get("game_id"),
            "season": season,
            "week": game.get("week"),
            "features": features,
            "market": self.market_for(game),
            "label": label,
            "home_qb": home_qb,
            "away_qb": away_qb,
            "home_skill_out": home_skill["out"],
            "away_skill_out": away_skill["out"],
        }

    def team_profile(self, team: str, season: int) -> dict:
        current = self.seasons.get((season, team))
        source = current if current and current["games"] else self.seasons.get((season - 1, team))
        source = source or defaultdict(float)
        games = source["games"] or 1.0
        epa_games = source["epa_games"] or 1.0
        ranks = self.ranks(season)
        return {
            "team": team,
            "games": int(source["games"]),
            "points_for": source["pf"] / games,
            "points_against": source["pa"] / games,
            "off_epa": source["off_epa_game"] / epa_games,
            "def_epa": source["def_epa_game"] / epa_games,
            "off_epa_per_play": self.rating(team, season, "adj_off"),
            "def_epa_per_play": self.rating(team, season, "adj_def"),
            "takeaways": source["takeaways"] / games,
            "elo": round(self.elo_for(team, season), 1),
            "off_rank": ranks.get(team, {}).get("off", 16),
            "def_rank": ranks.get(team, {}).get("def", 16),
        }

    def ranks(self, season: int) -> dict:
        key = (season, self._version)
        if key in self._rank_cache:
            return self._rank_cache[key]
        teams = sorted({team for (s, team), stats in self.seasons.items() if s in (season, season - 1) and stats["games"]})
        offense = sorted(teams, key=lambda t: (-self.rating(t, season, "adj_off"), t))
        defense = sorted(teams, key=lambda t: (self.rating(t, season, "adj_def"), t))
        ranks = {team: {} for team in teams}
        for index, team in enumerate(offense, start=1):
            ranks[team]["off"] = index
        for index, team in enumerate(defense, start=1):
            ranks[team]["def"] = index
        self._rank_cache = {key: ranks}
        return ranks

    # ---------------------------------------------------------------- updates
    def record(self, game: dict) -> None:
        home = game["home_team"]
        away = game["away_team"]
        season = _int(game.get("season"))
        home_score = int(game["home_score"])
        away_score = int(game["away_score"])
        self.latest_season = max(self.latest_season, season)
        pre = {
            team: (self.rating(team, season, "adj_off"), self.rating(team, season, "adj_def"))
            for team in (home, away)
        }
        league_pp = self.league_mean(season, "off_pp")
        elo_home = self.elo_for(home, season)
        elo_away = self.elo_for(away, season)
        self._record_team(game, season, home, away, home_score, away_score, pre[away], league_pp)
        self._record_team(game, season, away, home, away_score, home_score, pre[home], league_pp)

        hfa = 0.0 if is_neutral(game) else self.p["elo_hfa"]
        diff = elo_home + hfa - elo_away
        expected = 1.0 / (1.0 + 10.0 ** (-diff / 400.0))
        margin = home_score - away_score
        result = 1.0 if margin > 0 else 0.0 if margin < 0 else 0.5
        if margin:
            winner_diff = diff if margin > 0 else -diff
            mult = math.log(abs(margin) + 1.0) * 2.2 / (winner_diff * 0.001 + 2.2)
        else:
            mult = 1.0
        shift = self.p["elo_k"] * mult * (result - expected)
        self.elo[home] = elo_home + shift
        self.elo[away] = elo_away - shift
        self.elo_season[home] = season
        self.elo_season[away] = season
        self._version += 1

    def _record_team(self, game, season, team, opponent, scored, allowed, opp_pre, league_pp) -> None:
        bucket = self.seasons[(season, team)]
        league = self.league[season]
        stats = self.team_weeks.get((game.get("game_id"), team)) or {}
        opp_stats = self.team_weeks.get((game.get("game_id"), opponent)) or {}
        won = 1.0 if scored > allowed else 0.0 if scored < allowed else 0.5
        takeaways = (_num(stats.get("def_interceptions")) or 0.0) + (_num(stats.get("fumble_recovery_opp")) or 0.0)
        values = {"games": 1.0, "pf": scored, "pa": allowed, "wins": won, "margin": scored - allowed, "takeaways": takeaways}

        off = _epa_per_play(stats)
        defense = _epa_per_play(opp_stats)
        net = None
        if off is not None and defense is not None:
            opp_off, opp_def = opp_pre
            adj_off = off[0] - (opp_def - league_pp)
            adj_def = defense[0] - (opp_off - league_pp)
            values.update(
                {
                    "epa_games": 1.0,
                    "off_pp": off[0],
                    "def_pp": defense[0],
                    "adj_off": adj_off,
                    "adj_def": adj_def,
                    "pass_pp": off[2],
                    "off_epa_game": off[1],
                    "def_epa_game": defense[1],
                }
            )
            net = adj_off - adj_def
        for key, value in values.items():
            bucket[key] += value
            league[key] += value

        prev_net, prev_margin = self.form_for(team, season)
        alpha = self.p["form_alpha"]
        self.form[team] = {
            "season": season,
            "net": prev_net if net is None else alpha * net + (1.0 - alpha) * prev_net,
            "margin": alpha * (scored - allowed) + (1.0 - alpha) * prev_margin,
        }
        self.played[team] += 1
        day = _parse_day(game.get("gameday"))
        if day:
            self.last_day[team] = (season, day)

        for qb in self.qb_weeks.get((game.get("game_id"), team), []):
            player_id = str(qb.get("player_id") or "")
            if not player_id:
                continue
            dropbacks = (_num(qb.get("attempts")) or 0.0) + (_num(qb.get("sacks_suffered")) or 0.0)
            carries = _num(qb.get("carries")) or 0.0
            epa = _num(qb.get("passing_epa"))
            rush_epa = _num(qb.get("rushing_epa")) or 0.0
            if qb.get("player_name"):
                self.qb_name[player_id] = qb["player_name"]
            if dropbacks <= 0 or epa is None:
                continue
            # Quarterback value counts scrambles and designed runs with passes.
            totals = self.qb_season[player_id][season]
            totals[0] += epa + rush_epa
            totals[1] += dropbacks + carries
            self.team_qb[(season, team)][player_id] += dropbacks
            recent = self.qb_recent[player_id]
            recent.append(epa)
            if len(recent) > 8:
                del recent[:-8]

        self.team_games[team] += 1
        index = self.team_games[team]
        alpha = self.p["skill_alpha"]
        for player in self.skill_weeks.get((game.get("game_id"), team), []):
            player_id = str(player.get("player_id") or "")
            if not player_id:
                continue
            epa = (_num(player.get("receiving_epa")) or 0.0) + (_num(player.get("rushing_epa")) or 0.0)
            info = self.skill.get(player_id)
            if info is None:
                info = {"value": epa, "games": 0}
            elif info.get("team") == team:
                info["value"] = alpha * epa + (1.0 - alpha) * info["value"]
            else:
                # New team: keep half of what he showed elsewhere.
                old_team = info.get("team")
                if old_team and self.team_recent[old_team].get(player_id) is not None:
                    self.team_recent[old_team].pop(player_id, None)
                info["value"] = 0.5 * info["value"] + 0.5 * epa
            info["games"] += 1
            info["season"] = season
            info["team"] = team
            info["position"] = player.get("position") or info.get("position") or ""
            info["name"] = player.get("player_name") or info.get("name") or ""
            self.skill[player_id] = info
            self.team_recent[team][player_id] = index

    def replay(self, games: Iterable[dict]) -> "FeatureState":
        for game in games:
            if _is_completed(game):
                self.record(game)
        return self


def _epa_per_play(stats: dict) -> Optional[tuple[float, float, float]]:
    """(EPA per play, EPA total, passing EPA per dropback) or None without EPA."""
    pass_epa = _num(stats.get("passing_epa"))
    rush_epa = _num(stats.get("rushing_epa"))
    if pass_epa is None and rush_epa is None:
        return None
    dropbacks = (_num(stats.get("attempts")) or 0.0) + (_num(stats.get("sacks_suffered")) or 0.0)
    carries = _num(stats.get("carries")) or 0.0
    plays = dropbacks + carries
    total = (pass_epa or 0.0) + (rush_epa or 0.0)
    if plays <= 0:
        plays = _DEFAULT_PLAYS
        dropbacks = _DEFAULT_PLAYS * 0.58
    return total / plays, total, (pass_epa or 0.0) / max(1.0, dropbacks)


def _batch_key(game: dict) -> tuple:
    return (str(game.get("season") or ""), str(game.get("week") or ""), str(game.get("gameday") or ""))


def build_training_rows(
    games: list[dict],
    team_weeks: dict[tuple[str, str], dict],
    qb_weeks: Optional[dict] = None,
    injuries: Optional[dict] = None,
    *,
    params: Optional[dict] = None,
    skill_weeks: Optional[dict] = None,
    rosters: Optional[dict] = None,
) -> list[dict]:
    """Return completed non-tie games with features from earlier games only."""
    state = FeatureState(team_weeks, qb_weeks, params, skill_weeks=skill_weeks, rosters=rosters)
    rows = []
    batch: list[dict] = []
    for game in list(games) + [None]:
        if batch and (game is None or _batch_key(game) != _batch_key(batch[0])):
            for item in batch:
                if not _is_completed(item):
                    continue
                if state.played[item["home_team"]] > 0 and state.played[item["away_team"]] > 0:
                    row = state.row_for(item, injuries)
                    if row["label"] is not None:
                        for key in ("home_qb", "away_qb", "home_skill_out", "away_skill_out"):
                            row.pop(key, None)
                        rows.append(row)
            for item in batch:
                if _is_completed(item):
                    state.record(item)
            batch = []
        if game is not None:
            batch.append(game)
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
    game: Optional[dict] = None,
    state: Optional[FeatureState] = None,
    skill_weeks: Optional[dict] = None,
    rosters: Optional[dict] = None,
) -> dict:
    """Build features for a future game from completed games already stored."""
    if state is None:
        state = FeatureState(team_weeks, qb_weeks, skill_weeks=skill_weeks, rosters=rosters).replay(games)
    fake = dict(game or {})
    fake.update(
        {
            "home_team": home_team,
            "away_team": away_team,
            "home_rest": home_rest if home_rest is not None else fake.get("home_rest"),
            "away_rest": away_rest if away_rest is not None else fake.get("away_rest"),
            "home_score": None,
            "away_score": None,
            "home_qb_id": home_qb_id or fake.get("home_qb_id") or "",
            "away_qb_id": away_qb_id or fake.get("away_qb_id") or "",
            "home_qb_name": home_qb_name or fake.get("home_qb_name") or "",
            "away_qb_name": away_qb_name or fake.get("away_qb_name") or "",
            "season": season or fake.get("season") or state.latest_season,
            "week": week if week is not None else fake.get("week"),
        }
    )
    row = state.row_for(fake, injuries)
    row["home_profile"] = state.team_profile(home_team, row["season"])
    row["away_profile"] = state.team_profile(away_team, row["season"])
    return row
