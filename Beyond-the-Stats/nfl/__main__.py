"""CLI: python -m nfl ingest|train|status|predict."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from nfl import ingest, model, store
from nfl.paths import nfl_store_file


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="NFL historical store and simple model")
    sub = parser.add_subparsers(dest="command", required=True)

    ingest_p = sub.add_parser("ingest", help="Download nflverse history when the files changed")
    ingest_p.add_argument("--force", action="store_true")
    ingest_p.add_argument("--skip-players", action="store_true")
    ingest_p.add_argument("--start-season", type=int, default=ingest.FIRST_SEASON)
    ingest_p.add_argument("--end-season", type=int, default=None)

    train_p = sub.add_parser("train", help="Refresh changed NFL files and train the home-win model")
    train_p.add_argument("--force", action="store_true", default=True)
    train_p.add_argument("--no-refresh", action="store_true")
    train_p.add_argument("--holdout-season", type=int, default=None)

    tables_p = sub.add_parser("tables", help="Print conference, division, and playoff odds")
    tables_p.add_argument("--runs", type=int, default=1500)

    pipeline_p = sub.add_parser("pipeline", help="Refresh or retrain NFL after the soccer pipeline")
    pipeline_p.add_argument("--mode", choices=("refresh", "retrain"), default="refresh")
    pipeline_p.add_argument("--trigger", default="manual")

    sub.add_parser("status", help="Show NFL store counts")

    predict_p = sub.add_parser("predict", help="Predict a home win from stored history")
    predict_p.add_argument("home_team")
    predict_p.add_argument("away_team")

    args = parser.parse_args(argv)
    if args.command == "ingest":
        seasons = ingest.season_range(args.start_season, args.end_season)
        result = ingest.ensure_historical_data(
            seasons=seasons,
            include_players=not args.skip_players,
            force=args.force,
        )
        print(json.dumps(result, indent=2, default=str))
        return 0
    if args.command == "train":
        from nfl.service import train_on_demand

        if args.holdout_season is not None:
            result = model.train_model(force=True, holdout_season=args.holdout_season)
        else:
            result = train_on_demand(force=True, refresh=not args.no_refresh)
        print(json.dumps(result, indent=2, default=str))
        return 0
    if args.command == "tables":
        from nfl.service import season_tables

        print(json.dumps(season_tables(runs=args.runs), indent=2))
        return 0
    if args.command == "pipeline":
        from nfl.pipeline import run_pipeline

        result = run_pipeline(retrain=args.mode == "retrain", trigger=args.trigger)
        print(json.dumps(result, indent=2, default=str))
        return 0 if result.get("ok") else 1
    if args.command == "status":
        conn = store.connect(nfl_store_file())
        try:
            payload = {
                "store": str(nfl_store_file()),
                "counts": store.table_counts(conn),
                "last_ingest_utc": store.get_meta(conn, "last_ingest_utc"),
                "seasons": store.get_meta(conn, "seasons"),
            }
        finally:
            conn.close()
        print(json.dumps(payload, indent=2))
        return 0
    if args.command == "predict":
        print(json.dumps(model.predict_home_win(args.home_team, args.away_team), indent=2))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
