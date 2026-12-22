# NFL historical store and simple model

NFL code lives in `Beyond-the-Stats/nfl/`. It does not read or write the soccer database `Output/Status/bts_store.db`, the soccer pipelines, or the live soccer poller.

## What is stored

`python -m nfl ingest` downloads nflverse files only when the local copy is missing or the remote file changed, then upserts:

| Table | Source | Contents |
|---|---|---|
| `nfl_games` | `schedules/games.csv` | Seasons, scores, rest, ESPN id, starting quarterbacks |
| `nfl_team_week` | `stats_team_week_<season>.csv` | Team box score and EPA for each game |
| `nfl_player_week` | `stats_player_week_<season>.csv` | Player box score for each game |

The SQLite file is `Output/NFL/nfl_store.db`. Raw downloads are cached under `Output/NFL/cache/`. Both are gitignored with the rest of `Output/`.

Override the directory with `BTS_NFL_OUTPUT_DIR` or the database with `BTS_NFL_STORE_PATH`.

Play-by-play files are not loaded in this first pass. The weekly player file already has player-level game stats.

## Model

`python -m nfl train` fits a standardized logistic regression for home win. Features use only earlier games: recent win rate, points for, points against, passing EPA, rushing EPA, and rest. Ties are stored and used in team history, and they are left out of the win/loss training label.

The model file is `Output/NFL/nfl_model.joblib`. Training is skipped when the stored games have not changed.

```bash
cd Beyond-the-Stats
./.venv2/bin/python -m nfl ingest
./.venv2/bin/python -m nfl train
./.venv2/bin/python -m nfl status
./.venv2/bin/python -m nfl predict BUF MIA
```

Live ESPN polling is not part of this step.
