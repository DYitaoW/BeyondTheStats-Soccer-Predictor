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

## On-demand training and testing API

`POST /api/nfl/train` needs `X-Admin-Token`. It checks nflverse for changed files, retrains the NFL model, and does not start the soccer pipeline.

`GET /api/nfl/matchup?team_a=BUF&team_b=MIA` returns each side's win probability, decimal odds, and American odds. If those teams have a game on the current schedule, the scheduled home team is used.

`GET /api/nfl/tables` returns AFC and NFC division tables, conference tables, and simulated `playoff_pct`, `division_pct`, `conference_pct`, and `super_bowl_pct`. Optional filters: `conference=AFC|NFC`, `division=East|North|South|West`, `runs=100..5000`.

Discord: `/nfl status`, `/nfl matchup`, `/nfl tables`, `/nfl playoffs`, and `/nfl train` (ops user only). Prefix form: `!bts nfl matchup BUF MIA`.

## Model

`python -m nfl train` fits a standardized logistic regression for home win. Features use only earlier games: recent win rate, points for, points against, passing EPA, rushing EPA, and rest. Ties are stored and used in team history, and they are left out of the win/loss training label.

The model file is `Output/NFL/nfl_model.joblib`. Training is skipped when the stored games have not changed.

```bash
cd Beyond-the-Stats
./.venv2/bin/python -m nfl ingest
./.venv2/bin/python -m nfl train
./.venv2/bin/python -m nfl tables
./.venv2/bin/python -m nfl status
./.venv2/bin/python -m nfl predict BUF MIA
```

Live ESPN polling is not part of this step.
