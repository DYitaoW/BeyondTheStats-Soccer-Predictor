"""Simple NFL home-win model trained from the NFL SQLite store."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import joblib
import numpy as np
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import accuracy_score, brier_score_loss, log_loss
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

from nfl import features, store
from nfl.paths import nfl_model_file, nfl_store_file


def _matrix(rows: list[dict]) -> tuple[np.ndarray, np.ndarray]:
    x = np.array([[row["features"][name] for name in features.FEATURE_NAMES] for row in rows], dtype=float)
    y = np.array([row["label"] for row in rows], dtype=int)
    return x, y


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
        "feature_names": list(features.FEATURE_NAMES),
        "season_decay": features.SEASON_DECAY,
        "scored": int(last["n"] or 0),
        "last_gameday": last["gameday"],
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


def train_model(
    *,
    db_path: Optional[Path] = None,
    model_path: Optional[Path] = None,
    holdout_season: Optional[int] = None,
    force: bool = False,
) -> dict:
    """Train when no model exists or the stored games changed."""
    db = Path(db_path) if db_path is not None else nfl_store_file()
    dest = Path(model_path) if model_path is not None else nfl_model_file()
    conn = store.connect(db)
    try:
        fingerprint = data_fingerprint(conn)
        if dest.is_file() and not force:
            bundle = joblib.load(dest)
            if bundle.get("fingerprint") == fingerprint:
                return {"action": "skipped", "model_path": str(dest), "metrics": bundle.get("metrics")}

        games = store.load_games(conn)
        team_weeks = store.load_team_week_index(conn)
        qb_weeks = store.load_qb_week_index(conn)
        injuries = store.load_injury_index(conn)
    finally:
        conn.close()

    rows = features.build_training_rows(games, team_weeks, qb_weeks, injuries)
    if len(rows) < 50:
        raise RuntimeError(f"Need at least 50 completed NFL games with prior history, found {len(rows)}")

    seasons = sorted({int(row["season"]) for row in rows if row.get("season") is not None})
    holdout = int(holdout_season) if holdout_season is not None else seasons[-1]
    train_rows = [row for row in rows if int(row["season"]) < holdout]
    test_rows = [row for row in rows if int(row["season"]) == holdout]
    if len(train_rows) < 50 or not test_rows:
        train_rows = rows
        test_rows = rows[-max(1, len(rows) // 5):]
        holdout = None

    model = Pipeline(
        [
            ("scale", StandardScaler()),
            ("clf", LogisticRegression(max_iter=500)),
        ]
    )
    x_train, y_train = _matrix(train_rows)
    reference = max(int(row["season"]) for row in train_rows if row.get("season") is not None)
    weights = np.array(
        [features.season_weight(int(row["season"]), reference) for row in train_rows],
        dtype=float,
    )
    model.fit(x_train, y_train, clf__sample_weight=weights)

    metrics = {"holdout_season": holdout, "train_games": len(train_rows), "test_games": len(test_rows)}
    if test_rows:
        x_test, y_test = _matrix(test_rows)
        proba = model.predict_proba(x_test)[:, 1]
        pred = (proba >= 0.5).astype(int)
        metrics.update(
            {
                "accuracy": float(accuracy_score(y_test, pred)),
                "brier": float(brier_score_loss(y_test, proba)),
                "log_loss": float(log_loss(y_test, proba, labels=[0, 1])),
                "home_win_rate": float(y_test.mean()),
            }
        )

    # The saved model includes the current season at full weight. Older seasons
    # stay in training, discounted by SEASON_DECAY for each year of age.
    production = Pipeline(
        [
            ("scale", StandardScaler()),
            ("clf", LogisticRegression(max_iter=500)),
        ]
    )
    x_all, y_all = _matrix(rows)
    newest = max(int(row["season"]) for row in rows if row.get("season") is not None)
    all_weights = np.array(
        [features.season_weight(int(row["season"]), newest) for row in rows],
        dtype=float,
    )
    production.fit(x_all, y_all, clf__sample_weight=all_weights)
    metrics["season_decay"] = features.SEASON_DECAY
    metrics["weight_reference_season"] = newest
    metrics["production_games"] = len(rows)

    bundle = {
        "model": production,
        "feature_names": list(features.FEATURE_NAMES),
        "fingerprint": fingerprint,
        "metrics": metrics,
        "trained_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "target": "home_win",
        "season_decay": features.SEASON_DECAY,
    }
    dest.parent.mkdir(parents=True, exist_ok=True)
    joblib.dump(bundle, dest)
    return {"action": "trained", "model_path": str(dest), "metrics": metrics}


def predict_home_win(
    home_team: str,
    away_team: str,
    *,
    db_path: Optional[Path] = None,
    model_path: Optional[Path] = None,
    home_rest: Optional[int] = None,
    away_rest: Optional[int] = None,
    scheduled: Optional[dict] = None,
) -> dict:
    dest = Path(model_path) if model_path is not None else nfl_model_file()
    bundle = joblib.load(dest)
    conn = store.connect(db_path or nfl_store_file())
    try:
        games = store.load_games(conn)
        team_weeks = store.load_team_week_index(conn)
        qb_weeks = store.load_qb_week_index(conn)
        injuries = store.load_injury_index(conn)
    finally:
        conn.close()
    row = features.features_for_matchup(
        games,
        team_weeks,
        home_team=home_team,
        away_team=away_team,
        home_rest=home_rest,
        away_rest=away_rest,
        qb_weeks=qb_weeks,
        injuries=injuries,
        home_qb_id=str((scheduled or {}).get("home_qb_id") or ""),
        away_qb_id=str((scheduled or {}).get("away_qb_id") or ""),
        home_qb_name=str((scheduled or {}).get("home_qb_name") or ""),
        away_qb_name=str((scheduled or {}).get("away_qb_name") or ""),
        season=(scheduled or {}).get("season"),
        week=(scheduled or {}).get("week"),
    )
    vector = np.array([[row["features"][name] for name in bundle["feature_names"]]], dtype=float)
    proba = float(bundle["model"].predict_proba(vector)[0, 1])
    return {
        "home_team": home_team,
        "away_team": away_team,
        "prob_home_win": proba,
        "prob_away_win": 1.0 - proba,
        "features": row["features"],
        "home_qb": row.get("home_qb"),
        "away_qb": row.get("away_qb"),
        "home_profile": row.get("home_profile"),
        "away_profile": row.get("away_profile"),
        "season_decay": bundle.get("season_decay", features.SEASON_DECAY),
    }
