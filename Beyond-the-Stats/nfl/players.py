"""Per-game stat projections for quarterbacks, running backs, receivers, and tight ends.

One gradient-boosted regression per position group and stat predicts the
player's expected line in his next game. The inputs are:

* the player's recent form (weighted to recent games), his season so far, and
  last season;
* his share of the team's targets and carries;
* his team's volume (pass attempts, carries) and the opponent's yards and
  touchdowns allowed, including receiving yards allowed to his position;
* the game: home or away, dome, wind and cold, rest, the expected margin and
  total, and the expected quarterback;
* teammates who are ruled out (their targets and carries are vacated) and
  whether the player himself is questionable.

The expected margin and total come from the betting lines when they exist.
They are inputs only: no line, or anything derived from one, is ever part of
the output, which lists only player projections.

Every retrain scores the last ``BACKTEST_SEASONS`` seasons walk-forward against
two simple baselines, the player's recent weighted average and his
season-to-date average (``python -m nfl players-backtest`` scores more seasons).
"""
from __future__ import annotations

import hashlib
import json
import math
import threading
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional

import joblib
import numpy as np

from nfl import features, store
from nfl.paths import nfl_player_model_file

PLAYER_MODEL_VERSION = 1
FIRST_TRAIN_SEASON = 2009  # injury reports start in 2009
BACKTEST_SEASONS = 3  # routine retrains; `python -m nfl players-backtest` scores more
FULL_BACKTEST_SEASONS = 8
TRAIN_DECAY = 0.9

STATS = tuple(name for name in store.PLAYER_STAT_FIELDS if name != "sacks")
GROUP_STATS = {
    "QB": (
        "attempts",
        "completions",
        "passing_yards",
        "passing_tds",
        "interceptions",
        "carries",
        "rushing_yards",
        "rushing_tds",
    ),
    "RB": ("carries", "rushing_yards", "rushing_tds", "targets", "receptions", "receiving_yards", "receiving_tds"),
    "REC": ("targets", "receptions", "receiving_yards", "receiving_tds"),
}
GROUP_OF = {"QB": "QB", "RB": "RB", "FB": "RB", "WR": "REC", "TE": "REC"}
SERVE_LIMITS = {"RB": 3, "WR": 5, "TE": 2}  # plus the expected starting quarterback

PLAYER_ALPHA = 0.3
TEAM_ALPHA = 0.25
DEF_ALPHA = 0.15
_TEAM_KEYS = ("attempts", "carries", "targets", "passing_yards", "rushing_yards")
_DEF_KEYS = (
    "passing_yards",
    "rushing_yards",
    "passing_tds",
    "rushing_tds",
    "interceptions",
    "sacks",
    "rec_RB",
    "rec_WR",
    "rec_TE",
)

FEATURES = (
    "is_te",
    "is_fb",
    *(f"ew_{s}" for s in STATS),
    *(f"season_{s}" for s in STATS),
    *(f"prev_{s}" for s in STATS),
    "games_played",
    "season_games",
    "target_share",
    "carry_share",
    "attempt_share",
    "team_attempts",
    "team_carries",
    "team_pass_rate",
    "team_passing_yards",
    "team_rushing_yards",
    "team_adj_off",
    "opp_adj_def",
    *(f"opp_{k}" for k in _DEF_KEYS[:6]),
    "opp_rec_pos",
    "home",
    "dome",
    "wind",
    "cold",
    "rest",
    "exp_margin",
    "exp_total",
    "implied_points",
    "qb_value",
    "qb_backup",
    "questionable",
    "vacated_targets",
    "vacated_carries",
    "week",
)

_NAN = float("nan")
_LOCK = threading.Lock()
_STATE_CACHE: dict = {}
_STATS_CACHE: dict = {}


def _num(value) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return 0.0
    return 0.0 if math.isnan(out) else out


def _ewma(old: Optional[float], new: float, alpha: float) -> float:
    return new if old is None else alpha * new + (1.0 - alpha) * old


class PlayerState:
    """Player, team-offense, and defense history after the games recorded so far."""

    def __init__(self, player_stats: dict):
        self.stats = player_stats
        # player -> {"ew": {stat}, "games", "team", "position", "name", "seasons": {season: {stat, "games"}},
        #            "target_share", "carry_share", "attempt_share"}
        self.players: dict[str, dict] = {}
        self.team: dict[str, dict] = defaultdict(dict)
        self.defense: dict[str, dict] = defaultdict(dict)

    # ---------------------------------------------------------------- updates
    def record(self, game: dict) -> None:
        season = int(game.get("season") or 0)
        game_id = game.get("game_id")
        lines = {team: self.stats.get((game_id, team), []) for team in (game["home_team"], game["away_team"])}
        for team, opponent in ((game["home_team"], game["away_team"]), (game["away_team"], game["home_team"])):
            rows = lines[team]
            if not rows:
                continue
            totals = {stat: sum(row[stat] for row in rows) for stat in STATS}
            totals["sacks"] = sum(row.get("sacks", 0.0) for row in rows)
            offense = self.team[team]
            for key in _TEAM_KEYS:
                offense[key] = _ewma(offense.get(key), totals[key], TEAM_ALPHA)
            allowed = {
                "passing_yards": totals["passing_yards"],
                "rushing_yards": totals["rushing_yards"],
                "passing_tds": totals["passing_tds"],
                "rushing_tds": totals["rushing_tds"],
                "interceptions": totals["interceptions"],
                "sacks": totals["sacks"],
            }
            for pos in ("RB", "WR", "TE"):
                allowed[f"rec_{pos}"] = sum(
                    row["receiving_yards"] for row in rows if ("RB" if row["position"] == "FB" else row["position"]) == pos
                )
            defense = self.defense[opponent]
            for key in _DEF_KEYS:
                defense[key] = _ewma(defense.get(key), allowed[key], DEF_ALPHA)
            for row in rows:
                self._record_player(row, team, season, totals)

    def _record_player(self, row: dict, team: str, season: int, totals: dict) -> None:
        player_id = str(row.get("player_id") or "")
        if not player_id:
            return
        info = self.players.get(player_id)
        if info is None:
            info = {"ew": {}, "games": 0, "seasons": {}}
            self.players[player_id] = info
        for stat in STATS:
            info["ew"][stat] = _ewma(info["ew"].get(stat), row[stat], PLAYER_ALPHA)
        bucket = info["seasons"].setdefault(season, defaultdict(float))
        for stat in STATS:
            bucket[stat] += row[stat]
        bucket["games"] += 1
        for share, stat in (("target_share", "targets"), ("carry_share", "carries"), ("attempt_share", "attempts")):
            if totals[stat] > 0:
                value = row[stat] / totals[stat]
                info[share] = value if info.get("team") != team else _ewma(info.get(share), value, PLAYER_ALPHA)
        info["games"] += 1
        info["team"] = team
        info["position"] = row.get("position") or info.get("position") or ""
        info["name"] = row.get("player_name") or info.get("name") or ""

    def replay(self, games: Iterable[dict]) -> "PlayerState":
        for game in games:
            if features._is_completed(game):
                self.record(game)
        return self

    # ------------------------------------------------------------------ reads
    def season_mean(self, player_id: str, season: int, stat: str) -> float:
        bucket = (self.players.get(player_id) or {}).get("seasons", {}).get(season)
        if not bucket or not bucket["games"]:
            return _NAN
        return bucket[stat] / bucket["games"]

    def opportunity(self, player_id: str, team: str) -> float:
        """Expected targets plus carries a game, used to rank who to project."""
        info = self.players.get(player_id) or {}
        offense = self.team.get(team) or {}
        return info.get("target_share", 0.0) * offense.get("targets", 30.0) + info.get("carry_share", 0.0) * offense.get(
            "carries", 25.0
        )

    def game_context(self, fs: features.FeatureState, game: dict, side: str, injuries: Optional[dict]) -> dict:
        """Features shared by every player on one side of a game."""
        team = game[f"{side}_team"]
        opponent = game["away_team" if side == "home" else "home_team"]
        season = int(game.get("season") or fs.latest_season)
        week = int(game.get("week") or 0) or None
        sign = 1.0 if side == "home" else -1.0
        neutral = features.is_neutral(game)
        spread = features._num(game.get("spread_line"))
        if spread is not None:
            margin = sign * spread
        else:
            hfa = 0.0 if neutral else fs.p["elo_hfa"]
            margin = sign * (fs.elo_for(game["home_team"], season) + hfa - fs.elo_for(game["away_team"], season)) / 25.0
        total = features._num(game.get("total_line"))
        if total is None:
            total = fs.rating(team, season, "pf") + fs.rating(opponent, season, "pf")
        roof = str(game.get("roof") or "").strip().lower()
        outdoor = roof not in {"dome", "closed"}
        temp = features._num(game.get("temp"))
        qb = fs.expected_qb(game, side, injuries)
        offense = self.team.get(team) or {}
        defense = self.defense.get(opponent) or {}
        attempts = offense.get("attempts", _NAN)
        carries = offense.get("carries", _NAN)
        plays = (attempts or 0.0) + (carries or 0.0)

        # Targets and carries of recent teammates who are expected to miss the game.
        roster = []
        vacated_t = vacated_c = 0.0
        for player_id in fs.recent_skill_players(team):
            info = self.players.get(player_id)
            if not info or info.get("team") != team:
                continue
            share, status = fs.availability(team, season, week, player_id, injuries)
            roster.append((player_id, share, status))
            vacated_t += share * info.get("target_share", 0.0)
            vacated_c += share * info.get("carry_share", 0.0)
        qb_status = fs.availability(team, season, week, qb["player_id"], injuries)[1] if qb.get("player_id") else ""
        return {
            "team": team,
            "season": season,
            "qb": qb,
            "qb_status": qb_status,
            "roster": roster,
            "vacated": (vacated_t, vacated_c),
            "values": {
                "team_attempts": attempts,
                "team_carries": carries,
                "team_pass_rate": attempts / plays if plays else _NAN,
                "team_passing_yards": offense.get("passing_yards", _NAN),
                "team_rushing_yards": offense.get("rushing_yards", _NAN),
                "team_adj_off": fs.rating(team, season, "adj_off"),
                "opp_adj_def": fs.rating(opponent, season, "adj_def"),
                **{f"opp_{k}": defense.get(k, _NAN) for k in _DEF_KEYS[:6]},
                "home": 0.0 if neutral or side != "home" else 1.0,
                "dome": 0.0 if outdoor else 1.0,
                "wind": (features._num(game.get("wind")) or 0.0) if outdoor else 0.0,
                "cold": 1.0 if outdoor and temp is not None and temp < 35 else 0.0,
                "rest": fs.rest_for(team, game, side),
                "exp_margin": margin,
                "exp_total": total,
                "implied_points": total / 2.0 + margin / 2.0,
                "qb_value": qb["value"],
                "qb_backup": 1.0 if qb["backup"] else 0.0,
                "week": float(week or 0),
            },
            "defense": defense,
        }

    def player_row(self, context: dict, player_id: str, questionable: float = 0.0, own_share: float = 0.0) -> Optional[dict]:
        info = self.players.get(player_id)
        if not info:
            return None
        season = context["season"]
        position = info.get("position") or ""
        group = GROUP_OF.get(position)
        if group is None:
            return None
        values = dict(context["values"])
        values["is_te"] = 1.0 if position == "TE" else 0.0
        values["is_fb"] = 1.0 if position == "FB" else 0.0
        for stat in STATS:
            values[f"ew_{stat}"] = info["ew"].get(stat, _NAN)
            values[f"season_{stat}"] = self.season_mean(player_id, season, stat)
            values[f"prev_{stat}"] = self.season_mean(player_id, season - 1, stat)
        season_bucket = info["seasons"].get(season)
        values["games_played"] = math.log1p(info["games"])
        values["season_games"] = float(season_bucket["games"]) if season_bucket else 0.0
        same_team = info.get("team") == context["team"]
        for share in ("target_share", "carry_share", "attempt_share"):
            values[share] = info.get(share, 0.0) * (1.0 if same_team else 0.7)
        rec_key = "rec_RB" if position == "FB" else f"rec_{position}" if position in {"RB", "WR", "TE"} else None
        values["opp_rec_pos"] = context["defense"].get(rec_key, _NAN) if rec_key else 0.0
        values["questionable"] = questionable
        vacated_t, vacated_c = context["vacated"]
        values["vacated_targets"] = max(0.0, vacated_t - own_share * info.get("target_share", 0.0))
        values["vacated_carries"] = max(0.0, vacated_c - own_share * info.get("carry_share", 0.0))
        return {"group": group, "position": position, "x": [float(values[name]) for name in FEATURES]}


# ------------------------------------------------------------------ training
def load_player_stats(db_path: Optional[Path] = None, fingerprint: str = "") -> dict:
    key = (str(db_path), fingerprint)
    with _LOCK:
        cached = _STATS_CACHE.get(key)
    if cached is not None:
        return cached
    conn = store.connect(db_path) if db_path is not None else store.connect()
    try:
        index = store.load_player_stat_index(conn)
    finally:
        conn.close()
    with _LOCK:
        _STATS_CACHE.clear()
        _STATS_CACHE[key] = index
    return index


def _candidates(ps: PlayerState, context: dict, game: dict, side: str, training: bool) -> list[tuple[str, float, str]]:
    """(player_id, questionable share, status) of the players to project for one side."""
    out = []
    qb_id = str(game.get(f"{side}_qb_id") or "") if training else context["qb"].get("player_id") or ""
    if qb_id and GROUP_OF.get((ps.players.get(qb_id) or {}).get("position")) == "QB":
        # The status shown is the projected quarterback's own, not that of a starter he replaces.
        out.append((qb_id, 0.0, "" if training else context.get("qb_status") or ""))
    for player_id, share, status in context["roster"]:
        position = (ps.players.get(player_id) or {}).get("position")
        if position not in {"RB", "FB", "WR", "TE"} or share >= 1.0:
            continue
        out.append((player_id, share, status))
    return out


def build_rows(
    context: dict, player_stats: dict, *, first_season: int = FIRST_TRAIN_SEASON
) -> tuple[dict, PlayerState]:
    """Walk through history and return, per position group, rows built from earlier games only."""
    fs = features.FeatureState(
        context["team_weeks"], context["qb_weeks"], skill_weeks=context["skill_weeks"], rosters=context["rosters"]
    )
    ps = PlayerState(player_stats)
    injuries = context["injuries"]
    groups: dict[str, dict] = {g: {"x": [], "season": [], "y": {s: [] for s in GROUP_STATS[g]}, "ew": {s: [] for s in GROUP_STATS[g]}, "avg": {s: [] for s in GROUP_STATS[g]}} for g in GROUP_STATS}
    batch: list[dict] = []
    for game in list(context["games"]) + [None]:
        if batch and (game is None or features._batch_key(game) != features._batch_key(batch[0])):
            for item in batch:
                if not features._is_completed(item) or int(item.get("season") or 0) < first_season:
                    continue
                for side in ("home", "away"):
                    team = item[f"{side}_team"]
                    actual = {row["player_id"]: row for row in player_stats.get((item.get("game_id"), team), [])}
                    if not actual:
                        continue
                    gctx = ps.game_context(fs, item, side, injuries)
                    for player_id, share, _status in _candidates(ps, gctx, item, side, training=True):
                        row = ps.player_row(gctx, player_id, questionable=share, own_share=share)
                        if row is None:
                            continue
                        group = groups[row["group"]]
                        line = actual.get(player_id) or {}
                        group["x"].append(row["x"])
                        group["season"].append(gctx["season"])
                        for stat in GROUP_STATS[row["group"]]:
                            group["y"][stat].append(_num(line.get(stat)))
                            ew = ps.players[player_id]["ew"].get(stat, 0.0)
                            avg = ps.season_mean(player_id, gctx["season"], stat)
                            if math.isnan(avg):
                                avg = ps.season_mean(player_id, gctx["season"] - 1, stat)
                            group["ew"][stat].append(ew)
                            group["avg"][stat].append(ew if math.isnan(avg) else avg)
            for item in batch:
                if features._is_completed(item):
                    fs.record(item)
                    ps.record(item)
            batch = []
        if game is not None:
            batch.append(game)
    for group in groups.values():
        group["x"] = np.asarray(group["x"], dtype=float).reshape(-1, len(FEATURES))
        group["season"] = np.asarray(group["season"], dtype=int)
        for key in ("y", "ew", "avg"):
            group[key] = {stat: np.asarray(values, dtype=float) for stat, values in group[key].items()}
    return groups, ps


def _regressor():
    from sklearn.ensemble import HistGradientBoostingRegressor

    return HistGradientBoostingRegressor(
        loss="poisson",
        learning_rate=0.05,
        max_iter=250,
        max_leaf_nodes=31,
        min_samples_leaf=40,
        l2_regularization=1.0,
        early_stopping=False,
        random_state=0,
    )


class _Constant:
    """Stand-in model for a stat that never happened in the training rows."""

    def __init__(self, value: float):
        self.value = value

    def predict(self, x) -> np.ndarray:
        return np.full(len(x), self.value)


def _fit(x: np.ndarray, y: np.ndarray, seasons: np.ndarray, reference: int):
    if len(y) < 200:
        return None
    if float(np.clip(y, 0.0, None).sum()) <= 0.0:
        return _Constant(0.0)
    weights = np.array([features.season_weight(int(s), reference, TRAIN_DECAY) for s in seasons])
    model = _regressor()
    model.fit(x, np.clip(y, 0.0, None), sample_weight=weights)
    return model


def _errors(y: np.ndarray, p: np.ndarray) -> dict:
    return {"mae": float(np.mean(np.abs(y - p))), "rmse": float(np.sqrt(np.mean((y - p) ** 2)))}


def backtest(groups: dict, seasons: list[int]) -> dict:
    """Walk-forward errors per group and stat, model against two baselines."""
    out: dict = {}
    for name, group in groups.items():
        stats_out = {}
        for stat in GROUP_STATS[name]:
            preds, truth, ew, avg = [], [], [], []
            for season in seasons:
                train = group["season"] < season
                test = group["season"] == season
                if not test.any():
                    continue
                model = _fit(group["x"][train], group["y"][stat][train], group["season"][train], season)
                if model is None:
                    continue
                preds.append(model.predict(group["x"][test]))
                truth.append(group["y"][stat][test])
                ew.append(group["ew"][stat][test])
                avg.append(group["avg"][stat][test])
            if not preds:
                continue
            y = np.concatenate(truth)
            stats_out[stat] = {
                "rows": int(len(y)),
                "mean": float(np.mean(y)),
                "model": _errors(y, np.concatenate(preds)),
                "recent_average": _errors(y, np.concatenate(ew)),
                "season_average": _errors(y, np.concatenate(avg)),
            }
        out[name] = stats_out
    return {"seasons": seasons, "groups": out}


def player_fingerprint(context: dict) -> str:
    payload = {"data": context["fingerprint"], "version": PLAYER_MODEL_VERSION, "features": list(FEATURES), "stats": GROUP_STATS}
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


def train_player_model(
    *, force: bool = True, db_path: Optional[Path] = None, model_path: Optional[Path] = None, backtest_seasons: int = BACKTEST_SEASONS
) -> dict:
    from nfl import model as game_model

    dest = Path(model_path) if model_path is not None else nfl_player_model_file()
    context = game_model.load_context(db_path)
    fingerprint = player_fingerprint(context)
    if not force and dest.is_file():
        try:
            existing = joblib.load(dest)
        except Exception:
            existing = None
        if existing and existing.get("fingerprint") == fingerprint:
            return {"action": "skipped", "model_path": str(dest), "metrics": existing.get("metrics")}
    player_stats = load_player_stats(db_path, context["fingerprint"])
    groups, ps = build_rows(context, player_stats)
    seasons_seen = sorted({int(s) for g in groups.values() for s in g["season"]})
    if not seasons_seen:
        raise ValueError("No player stats to train on.")
    latest = seasons_seen[-1]
    test_seasons = [s for s in seasons_seen if s > seasons_seen[0]][-backtest_seasons:]
    metrics = backtest(groups, test_seasons)
    models = {}
    for name, group in groups.items():
        models[name] = {}
        for stat in GROUP_STATS[name]:
            fitted = _fit(group["x"], group["y"][stat], group["season"], latest)
            if fitted is not None:
                models[name][stat] = fitted
    metrics["rows"] = {name: int(len(group["season"])) for name, group in groups.items()}
    bundle = {
        "version": PLAYER_MODEL_VERSION,
        "fingerprint": fingerprint,
        "features": list(FEATURES),
        "models": models,
        "metrics": metrics,
        "trained_at_utc": datetime.now(timezone.utc).isoformat(),
    }
    dest.parent.mkdir(parents=True, exist_ok=True)
    joblib.dump(bundle, dest)
    with _LOCK:
        _STATE_CACHE.clear()
        _STATE_CACHE[(str(db_path), context["fingerprint"])] = ps
    return {"action": "trained", "model_path": str(dest), "metrics": metrics}


# ------------------------------------------------------------------- serving
def load_player_bundle(model_path: Optional[Path] = None) -> dict:
    from nfl.model import StaleModelError

    dest = Path(model_path) if model_path is not None else nfl_player_model_file()
    bundle = joblib.load(dest)
    if bundle.get("version") != PLAYER_MODEL_VERSION or bundle.get("features") != list(FEATURES):
        raise StaleModelError("The NFL player model was trained with an older feature set. Retrain it with POST /api/nfl/retrain.")
    return bundle


def player_state(context: dict, db_path: Optional[Path] = None) -> PlayerState:
    key = (str(db_path), context["fingerprint"])
    with _LOCK:
        cached = _STATE_CACHE.get(key)
    if cached is not None:
        return cached
    ps = PlayerState(load_player_stats(db_path, context["fingerprint"])).replay(context["games"])
    with _LOCK:
        _STATE_CACHE.clear()
        _STATE_CACHE[key] = ps
    return ps


def _poisson_at_least(mean: float, k: int) -> float:
    mean = max(0.0, mean)
    below = sum(math.exp(-mean) * mean**i / math.factorial(i) for i in range(k))
    return max(0.0, min(1.0, 1.0 - below))


def _public_line(stat: str, value: float) -> float:
    return round(value, 2) if stat.endswith("_tds") or stat == "interceptions" else round(value, 1)


def project_side(bundle: dict, ps: PlayerState, fs: features.FeatureState, game: dict, side: str, injuries: Optional[dict]) -> dict:
    """Projected stat lines for the expected quarterback and top skill players on one side."""
    context = ps.game_context(fs, game, side, injuries)
    team = context["team"]
    chosen: dict[str, list] = defaultdict(list)
    for player_id, share, status in _candidates(ps, context, game, side, training=False):
        info = ps.players.get(player_id) or {}
        if info.get("team") != team and GROUP_OF.get(info.get("position")) != "QB":
            continue
        chosen["QB" if GROUP_OF.get(info.get("position")) == "QB" else info.get("position")].append((player_id, share, status))
    players = []
    for position, items in chosen.items():
        if position == "FB":
            continue
        if position != "QB":
            items = sorted(items, key=lambda item: -ps.opportunity(item[0], team))[: SERVE_LIMITS.get(position, 0)]
        for player_id, share, status in items[:1] if position == "QB" else items:
            row = ps.player_row(context, player_id, questionable=share, own_share=share)
            if row is None:
                continue
            models = bundle["models"].get(row["group"]) or {}
            x = np.asarray([row["x"]], dtype=float)
            line = {stat: max(0.0, float(models[stat].predict(x)[0])) for stat in GROUP_STATS[row["group"]] if stat in models}
            if "completions" in line and "attempts" in line:
                line["completions"] = min(line["completions"], line["attempts"])
            if "receptions" in line and "targets" in line:
                line["receptions"] = min(line["receptions"], line["targets"])
            info = ps.players[player_id]
            entry = {
                "player_id": player_id,
                "name": info.get("name") or "",
                "position": info.get("position") or position,
                "status": status or None,
                "projection": {stat: _public_line(stat, value) for stat, value in line.items()},
            }
            if row["group"] == "QB":
                entry["prob_2plus_passing_tds"] = round(_poisson_at_least(line.get("passing_tds", 0.0), 2), 3)
            scoring = line.get("rushing_tds", 0.0) + line.get("receiving_tds", 0.0)
            entry["prob_anytime_td"] = round(_poisson_at_least(scoring, 1), 3)
            players.append(entry)
    order = {"QB": 0, "RB": 1, "WR": 2, "TE": 3}
    players.sort(key=lambda p: (order.get(p["position"], 9), -sum(p["projection"].get(s, 0.0) for s in ("passing_yards", "rushing_yards", "receiving_yards"))))
    return {"team": team, "players": players}


def project_game(game: dict, *, db_path: Optional[Path] = None, model_path: Optional[Path] = None) -> dict:
    from nfl import model as game_model

    bundle = load_player_bundle(model_path)
    context = game_model.load_context(db_path)
    ps = player_state(context, db_path)
    fs = context["state"]
    game = dict(game)
    game.setdefault("season", fs.latest_season)
    return {
        "home": project_side(bundle, ps, fs, game, "home", context["injuries"]),
        "away": project_side(bundle, ps, fs, game, "away", context["injuries"]),
    }


def public_player_metrics(metrics: Optional[dict]) -> Optional[dict]:
    """Backtest summary for API output: errors per group and stat."""
    if not metrics:
        return metrics
    return {"seasons": metrics.get("seasons"), "rows": metrics.get("rows"), "groups": metrics.get("groups")}
