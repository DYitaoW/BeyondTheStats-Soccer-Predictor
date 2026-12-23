"""NFL home-win models trained from the NFL SQLite store.

Two logistic regressions are saved together:

* ``market``: used when the game has a betting line (moneyline, spread, total);
* ``base``: team strength, quarterback, and context features for games with no
  line yet, such as games more than a week out.

Every retrain also scores the last ``BACKTEST_SEASONS`` seasons walk-forward:
each season is predicted by models fitted only on the seasons before it.
"""
from __future__ import annotations

import hashlib
import json
import math
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import joblib
import numpy as np
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

from nfl import features, store
from nfl.paths import nfl_model_file, nfl_store_file

MODEL_VERSION = 3
BACKTEST_SEASONS = 8
_MIN_TRAIN_ROWS = 50
_CONTEXT_LOCK = threading.Lock()
_CONTEXT_CACHE: dict = {}


class StaleModelError(FileNotFoundError):
    """The saved model was built by an older feature set. Retrain it."""


def _vector(row: dict, names) -> list[float]:
    market = row.get("market") or {}
    out = []
    for name in names:
        if name in features.MARKET_KEYS:
            out.append(float(market.get(name, 0.0)))
        else:
            out.append(float(row["features"][name]))
    return out


def _matrix(rows: list[dict], names) -> tuple[np.ndarray, np.ndarray]:
    x = np.array([_vector(row, names) for row in rows], dtype=float)
    y = np.array([row["label"] for row in rows], dtype=int)
    return x, y


def _new_pipeline() -> Pipeline:
    return Pipeline([("scale", StandardScaler()), ("clf", LogisticRegression(max_iter=2000))])


def _fit(rows: list[dict], names, reference_season: int) -> Optional[Pipeline]:
    if len(rows) < _MIN_TRAIN_ROWS:
        return None
    x, y = _matrix(rows, names)
    if len(set(y.tolist())) < 2:
        return None
    weights = np.array([features.season_weight(int(row["season"]), reference_season) for row in rows], dtype=float)
    model = _new_pipeline()
    model.fit(x, y, clf__sample_weight=weights)
    return model


def _scores(y: list[int], p: list[float]) -> dict:
    if not y:
        return {"games": 0}
    ya = np.array(y, dtype=float)
    pa = np.clip(np.array(p, dtype=float), 1e-6, 1 - 1e-6)
    return {
        "games": int(len(ya)),
        "accuracy": float(((pa >= 0.5) == (ya == 1)).mean()),
        "brier": float(((pa - ya) ** 2).mean()),
        "log_loss": float(-(ya * np.log(pa) + (1 - ya) * np.log(1 - pa)).mean()),
    }


def _calibration(y: list[int], p: list[float], bins: int = 10) -> list[dict]:
    out = []
    for index in range(bins):
        lo = index / bins
        hi = (index + 1) / bins
        picked = [(pi, yi) for pi, yi in zip(p, y) if lo <= pi < hi or (index == bins - 1 and pi == 1.0)]
        if not picked:
            continue
        out.append(
            {
                "bin": f"{lo:.1f}-{hi:.1f}",
                "games": len(picked),
                "predicted": round(sum(pi for pi, _ in picked) / len(picked), 4),
                "actual": round(sum(yi for _, yi in picked) / len(picked), 4),
            }
        )
    return out


def _predict(models: dict, row: dict) -> tuple[float, str]:
    market = models.get("market")
    if market is not None and row.get("market"):
        x = np.array([_vector(row, market["feature_names"])], dtype=float)
        return float(market["model"].predict_proba(x)[0, 1]), "market"
    base = models["base"]
    x = np.array([_vector(row, base["feature_names"])], dtype=float)
    return float(base["model"].predict_proba(x)[0, 1]), "base"


def _fit_models(rows: list[dict], reference_season: int) -> Optional[dict]:
    base = _fit(rows, features.FEATURE_NAMES, reference_season)
    if base is None:
        return None
    market_rows = [row for row in rows if row.get("market")]
    market = _fit(market_rows, features.MARKET_FEATURE_NAMES, reference_season)
    return {
        "base": {"model": base, "feature_names": list(features.FEATURE_NAMES), "rows": len(rows)},
        "market": None
        if market is None
        else {"model": market, "feature_names": list(features.MARKET_FEATURE_NAMES), "rows": len(market_rows)},
    }


def backtest(rows: list[dict], seasons: list[int]) -> dict:
    """Walk-forward results: each season predicted from earlier seasons only."""
    per_season = []
    pooled = {"served": ([], []), "base": ([], []), "market_baseline": ([], [])}
    for season in seasons:
        train = [row for row in rows if int(row["season"]) < season]
        test = [row for row in rows if int(row["season"]) == season]
        if not test:
            continue
        models = _fit_models(train, season - 1)
        if models is None:
            continue
        served_y, served_p, base_p, mkt_y, mkt_p = [], [], [], [], []
        market_used = 0
        for row in test:
            prob, source = _predict(models, row)
            market_used += source == "market"
            served_y.append(row["label"])
            served_p.append(prob)
            base_p.append(_predict({"base": models["base"]}, row)[0])
            if row.get("market"):
                mkt_y.append(row["label"])
                mkt_p.append(1.0 / (1.0 + math.exp(-row["market"]["market_logit"])))
        entry = {
            "season": season,
            "train_games": len(train),
            "market_games": market_used,
            "served": _scores(served_y, served_p),
            "base": _scores(served_y, base_p),
            "market_baseline": _scores(mkt_y, mkt_p),
        }
        per_season.append(entry)
        pooled["served"][0].extend(served_y)
        pooled["served"][1].extend(served_p)
        pooled["base"][0].extend(served_y)
        pooled["base"][1].extend(base_p)
        pooled["market_baseline"][0].extend(mkt_y)
        pooled["market_baseline"][1].extend(mkt_p)
    return {
        "seasons": [entry["season"] for entry in per_season],
        "served": _scores(*pooled["served"]),
        "base": _scores(*pooled["base"]),
        "market_baseline": _scores(*pooled["market_baseline"]),
        "calibration": _calibration(pooled["served"][0], pooled["served"][1]),
        "per_season": per_season,
    }


def data_fingerprint(conn) -> str:
    counts = store.table_counts(conn)
    last = conn.execute(
        "SELECT MAX(gameday) AS gameday, COUNT(*) AS n FROM nfl_games WHERE home_score IS NOT NULL"
    ).fetchone()
    payload = {
        "games": counts["nfl_games"],
        "team_weeks": counts["nfl_team_week"],
        "player_weeks": counts.get("nfl_player_week"),
        "injuries": counts.get("nfl_injuries"),
        "rosters": counts.get("nfl_rosters"),
        "feature_names": list(features.FEATURE_NAMES),
        "market_feature_names": list(features.MARKET_FEATURE_NAMES),
        "params": features.PARAMS,
        "season_decay": features.SEASON_DECAY,
        "model_version": MODEL_VERSION,
        "scored": int(last["n"] or 0),
        "last_gameday": last["gameday"],
        "sources": [
            (row["source_key"], row["sha256"])
            for row in conn.execute("SELECT source_key, sha256 FROM nfl_sources WHERE source_key = 'schedules'")
        ],
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def load_context(db_path: Optional[Path] = None) -> dict:
    """Games, indexes, and a replayed FeatureState, cached until the store changes."""
    db = Path(db_path) if db_path is not None else nfl_store_file()
    conn = store.connect(db)
    try:
        fingerprint = data_fingerprint(conn)
        key = (str(db), fingerprint)
        with _CONTEXT_LOCK:
            cached = _CONTEXT_CACHE.get(key)
        if cached is not None:
            return cached
        games = store.load_games(conn)
        team_weeks = store.load_team_week_index(conn)
        qb_weeks = store.load_qb_week_index(conn)
        injuries = store.load_injury_index(conn)
        skill_weeks = store.load_skill_week_index(conn)
        rosters = store.load_roster_index(conn)
    finally:
        conn.close()
    state = features.FeatureState(team_weeks, qb_weeks, skill_weeks=skill_weeks, rosters=rosters).replay(games)
    context = {
        "games": games,
        "games_by_id": {game["game_id"]: game for game in games},
        "team_weeks": team_weeks,
        "qb_weeks": qb_weeks,
        "injuries": injuries,
        "skill_weeks": skill_weeks,
        "rosters": rosters,
        "state": state,
        "fingerprint": fingerprint,
    }
    with _CONTEXT_LOCK:
        _CONTEXT_CACHE.clear()
        _CONTEXT_CACHE[key] = context
    return context


def train_model(
    *,
    db_path: Optional[Path] = None,
    model_path: Optional[Path] = None,
    holdout_season: Optional[int] = None,
    force: bool = False,
) -> dict:
    """Train when no model exists, the stored games changed, or the feature set changed."""
    db = Path(db_path) if db_path is not None else nfl_store_file()
    dest = Path(model_path) if model_path is not None else nfl_model_file()
    context = load_context(db)
    fingerprint = context["fingerprint"]
    if dest.is_file() and not force:
        bundle = joblib.load(dest)
        if bundle.get("fingerprint") == fingerprint and bundle.get("version") == MODEL_VERSION:
            return {"action": "skipped", "model_path": str(dest), "metrics": bundle.get("metrics")}

    rows = features.build_training_rows(
        context["games"],
        context["team_weeks"],
        context["qb_weeks"],
        context["injuries"],
        skill_weeks=context["skill_weeks"],
        rosters=context["rosters"],
    )
    if len(rows) < _MIN_TRAIN_ROWS:
        raise RuntimeError(f"Need at least {_MIN_TRAIN_ROWS} completed NFL games with prior history, found {len(rows)}")

    seasons = sorted({int(row["season"]) for row in rows})
    holdout = int(holdout_season) if holdout_season is not None else seasons[-1]
    window = [season for season in seasons if season <= holdout][-BACKTEST_SEASONS:]
    report = backtest(rows, window)

    metrics: dict = {"holdout_season": None, "train_games": len(rows), "test_games": 0}
    last = next((entry for entry in report["per_season"] if entry["season"] == holdout), None)
    if last is not None:
        test_rows = [row for row in rows if int(row["season"]) == holdout]
        metrics.update(
            {
                "holdout_season": holdout,
                "train_games": last["train_games"],
                "test_games": last["served"]["games"],
                "accuracy": last["served"]["accuracy"],
                "brier": last["served"]["brier"],
                "log_loss": last["served"]["log_loss"],
                "home_win_rate": float(np.mean([row["label"] for row in test_rows])),
                "base_model": last["base"],
            }
        )
    else:
        # Too little history for a walk-forward split (small test stores).
        models = _fit_models(rows, seasons[-1])
        if models is None:
            raise RuntimeError("NFL training rows need both home wins and home losses")
        tail = rows[-max(1, len(rows) // 5):]
        y = [row["label"] for row in tail]
        p = [_predict(models, row)[0] for row in tail]
        metrics.update({"test_games": len(tail), **{k: v for k, v in _scores(y, p).items() if k != "games"}})
    metrics["backtest"] = report

    newest = seasons[-1]
    production = _fit_models(rows, newest)
    if production is None:
        raise RuntimeError("NFL training rows need both home wins and home losses")
    metrics.update(
        {
            "season_decay": features.SEASON_DECAY,
            "weight_reference_season": newest,
            "production_games": len(rows),
            "production_market_games": 0 if production["market"] is None else production["market"]["rows"],
            "model_version": MODEL_VERSION,
        }
    )

    bundle = {
        "version": MODEL_VERSION,
        **production,
        "fingerprint": fingerprint,
        "metrics": metrics,
        "trained_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "target": "home_win",
        "season_decay": features.SEASON_DECAY,
        "params": dict(features.PARAMS),
    }
    dest.parent.mkdir(parents=True, exist_ok=True)
    joblib.dump(bundle, dest)
    return {"action": "trained", "model_path": str(dest), "metrics": metrics}


def public_metrics(metrics: Optional[dict]) -> Optional[dict]:
    """Metrics for API and Discord output, without anything about betting lines.

    The full metrics, including the comparison with the market, stay in the
    model file and in ``python -m nfl train`` output.
    """
    if not isinstance(metrics, dict):
        return metrics
    hidden = ("market",)

    def keep(key: str) -> bool:
        return not any(word in str(key).lower() for word in hidden)

    def clean(value):
        if isinstance(value, dict):
            return {k: clean(v) for k, v in value.items() if keep(k)}
        if isinstance(value, list):
            return [clean(v) for v in value]
        return value

    return clean(metrics)


def load_bundle(model_path: Optional[Path] = None) -> dict:
    dest = Path(model_path) if model_path is not None else nfl_model_file()
    bundle = joblib.load(dest)
    if bundle.get("version") != MODEL_VERSION or "base" not in bundle:
        raise StaleModelError("The NFL model was trained with an older feature set. Retrain it with POST /api/nfl/retrain.")
    return bundle


def predict_row(bundle: dict, row: dict) -> float:
    return _predict(bundle, row)[0]


def matchup_game(context: dict, home_team: str, away_team: str, scheduled: Optional[dict], season: Optional[int]) -> dict:
    """Full schedule row (venue, rest, lines) for a scheduled game, or a plain one."""
    if scheduled and scheduled.get("game_id") in context["games_by_id"]:
        game = dict(context["games_by_id"][scheduled["game_id"]])
        if game.get("home_team") == home_team and game.get("away_team") == away_team:
            if game.get("home_score") is None or game.get("away_score") is None:
                return game
            # Already played: keep the venue, but predict as of today, with the
            # latest injury report and no week-specific starters, rest, or lines.
            return {
                "season": season or game.get("season"),
                "home_team": home_team,
                "away_team": away_team,
                "location": game.get("location"),
                "roof": game.get("roof"),
            }
    game = dict(scheduled or {})
    game.setdefault("season", season)
    game["home_team"] = home_team
    game["away_team"] = away_team
    return game


def predict_home_win(
    home_team: str,
    away_team: str,
    *,
    db_path: Optional[Path] = None,
    model_path: Optional[Path] = None,
    home_rest: Optional[int] = None,
    away_rest: Optional[int] = None,
    scheduled: Optional[dict] = None,
    season: Optional[int] = None,
    neutral: bool = False,
) -> dict:
    bundle = load_bundle(model_path)
    context = load_context(db_path)
    if season is None:
        from nfl.ingest import current_nfl_season

        season = (scheduled or {}).get("season") or current_nfl_season()
    game = matchup_game(context, home_team, away_team, scheduled, season)
    if neutral:
        game["location"] = "Neutral"
    row = features.features_for_matchup(
        context["games"],
        context["team_weeks"],
        home_team=home_team,
        away_team=away_team,
        home_rest=home_rest,
        away_rest=away_rest,
        qb_weeks=context["qb_weeks"],
        injuries=context["injuries"],
        season=game.get("season") or season,
        week=game.get("week"),
        game=game,
        state=context["state"],
    )
    proba = predict_row(bundle, row)
    return {
        "home_team": home_team,
        "away_team": away_team,
        "prob_home_win": proba,
        "prob_away_win": 1.0 - proba,
        # Team and quarterback features only. Betting lines stay in row["market"].
        "features": row["features"],
        "home_qb": _public_qb(row.get("home_qb")),
        "away_qb": _public_qb(row.get("away_qb")),
        "home_profile": row.get("home_profile"),
        "away_profile": row.get("away_profile"),
        "home_skill_out": row.get("home_skill_out") or [],
        "away_skill_out": row.get("away_skill_out") or [],
        "season_decay": bundle.get("season_decay", features.SEASON_DECAY),
    }


def _public_qb(qb: Optional[dict]) -> Optional[dict]:
    if not qb:
        return qb
    out = dict(qb)
    out["value"] = round(float(out.get("value") or 0.0), 4)
    out["drop"] = round(float(out.get("drop") or 0.0), 4)
    return out
