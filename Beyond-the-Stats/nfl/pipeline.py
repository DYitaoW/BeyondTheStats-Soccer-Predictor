"""NFL refresh and retrain job. Runs after soccer, never inside the soccer pipeline."""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from nfl.paths import nfl_output_dir
from nfl.service import season_tables, train_on_demand
from shared import paths


def status_path() -> Path:
    if nfl_output_dir() == Path(paths.NFL_OUTPUT_DIR):
        return Path(paths.NFL_PIPELINE_STATUS_FILE)
    return nfl_output_dir() / "pipeline_status.json"


def run_pipeline(*, retrain: bool = False, trigger: str = "manual") -> dict:
    started = datetime.now(timezone.utc)
    result = {
        "ok": False,
        "trigger": trigger,
        "mode": "retrain" if retrain else "refresh",
        "started_utc": started.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    try:
        trained = train_on_demand(force=retrain, refresh=True)
        tables = season_tables(runs=800, force=True)
        result.update(
            {
                "ok": True,
                "train": trained.get("train"),
                "ingest": trained.get("ingest"),
                "season": tables.get("season"),
                "remaining_games": tables.get("remaining_games"),
                "playoff_leader": (tables.get("playoff_odds") or [None])[0],
            }
        )
    except Exception as exc:
        result["error"] = str(exc)
    finished = datetime.now(timezone.utc)
    result["finished_utc"] = finished.strftime("%Y-%m-%dT%H:%M:%SZ")
    result["duration_s"] = round((finished - started).total_seconds(), 1)
    path = status_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(result, indent=2, default=str), encoding="utf-8")
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the NFL refresh or retrain pipeline")
    parser.add_argument("--mode", choices=("refresh", "retrain"), default="refresh")
    parser.add_argument("--trigger", default="manual")
    args = parser.parse_args(argv)
    result = run_pipeline(retrain=args.mode == "retrain", trigger=args.trigger)
    print(json.dumps(result, indent=2, default=str))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
