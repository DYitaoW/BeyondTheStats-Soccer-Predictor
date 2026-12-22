"""In-process cache of NFL history and the trained model.

Matchup odds, team pages, and the season simulation all need the same games,
team weeks, quarterback weeks, and injuries. Reloading those tables on every
request scanned hundreds of thousands of player rows and made the single API
worker miss `/api/health` while the scan ran.
"""
from __future__ import annotations

import threading
from pathlib import Path
from typing import Optional

from nfl import store
from nfl.paths import nfl_model_file, nfl_store_file

_LOCK = threading.Lock()
_CACHE: dict[tuple[str, str], dict] = {}


def clear_history_cache() -> None:
    with _LOCK:
        _CACHE.clear()


def load_history(
    *,
    db_path: Optional[Path] = None,
    model_path: Optional[Path] = None,
    load_model: bool = True,
) -> dict:
    """Return cached games, weekly indexes, injuries, and optionally the model bundle."""
    store_path = Path(db_path) if db_path is not None else Path(nfl_store_file())
    model_file = Path(model_path) if model_path is not None else Path(nfl_model_file())
    key = (str(store_path), str(model_file) if load_model else "")
    conn = store.connect(store_path)
    try:
        from nfl.model import data_fingerprint

        fingerprint = data_fingerprint(conn)
        model_stamp = str(model_file.stat().st_mtime_ns) if load_model and model_file.is_file() else ""
        with _LOCK:
            cached = _CACHE.get(key)
            if (
                cached is not None
                and cached.get("fingerprint") == fingerprint
                and cached.get("model_stamp") == model_stamp
                and (not load_model or cached.get("bundle") is not None)
            ):
                return cached
        games = store.load_games(conn)
        team_weeks = store.load_team_week_index(conn)
        qb_weeks = store.load_qb_week_index(conn)
        injuries = store.load_injury_index(conn)
    finally:
        conn.close()

    bundle = None
    if load_model:
        import joblib

        if not model_file.is_file():
            raise FileNotFoundError(f"NFL model is not trained yet: {model_file}")
        bundle = joblib.load(model_file)

    entry = {
        "fingerprint": fingerprint,
        "model_stamp": model_stamp,
        "games": games,
        "team_weeks": team_weeks,
        "qb_weeks": qb_weeks,
        "injuries": injuries,
        "bundle": bundle,
    }
    with _LOCK:
        _CACHE[key] = entry
    return entry
