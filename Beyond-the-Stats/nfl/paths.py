"""Filesystem locations for the NFL store, download cache, and model."""
from __future__ import annotations

import os
from pathlib import Path

from shared import paths


def nfl_output_dir() -> Path:
    override = os.environ.get("BTS_NFL_OUTPUT_DIR", "").strip()
    if override:
        return Path(override)
    return Path(paths.NFL_OUTPUT_DIR)


def nfl_store_file() -> Path:
    override = os.environ.get("BTS_NFL_STORE_PATH", "").strip()
    if override:
        return Path(override)
    return nfl_output_dir() / "nfl_store.db" if os.environ.get("BTS_NFL_OUTPUT_DIR", "").strip() else Path(paths.NFL_STORE_FILE)


def nfl_cache_dir() -> Path:
    if os.environ.get("BTS_NFL_OUTPUT_DIR", "").strip() or os.environ.get("BTS_NFL_STORE_PATH", "").strip():
        return nfl_output_dir() / "cache"
    return Path(paths.NFL_CACHE_DIR)


def nfl_model_file() -> Path:
    if os.environ.get("BTS_NFL_OUTPUT_DIR", "").strip():
        return nfl_output_dir() / "nfl_model.joblib"
    return Path(paths.NFL_MODEL_FILE)


def nfl_player_model_file() -> Path:
    if os.environ.get("BTS_NFL_OUTPUT_DIR", "").strip():
        return nfl_output_dir() / "nfl_player_model.joblib"
    return Path(paths.NFL_MODEL_FILE).with_name("nfl_player_model.joblib")
