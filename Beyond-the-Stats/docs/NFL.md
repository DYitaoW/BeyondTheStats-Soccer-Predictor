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

`GET /api/nfl` lists these routes and returns the same status payload as `GET /api/nfl/status`.

`POST /api/nfl/train` needs `X-Admin-Token`. It checks nflverse for changed files, retrains the NFL model, and does not start the soccer pipeline.

`GET /api/nfl/matchup?team_a=BUF&team_b=MIA` returns each side's win probability, decimal odds, and American odds. If those teams have a game on the current schedule, the scheduled home team is used. The reply also includes each team's season offense and defense ranks and the listed quarterback, including whether that quarterback is a backup or ruled out.

`GET /api/nfl/team?team=BUF` returns that team's offense and defense rates, season ranks, and quarterback status.

`GET /api/nfl/tables` returns AFC and NFC division tables, conference tables, and simulated `playoff_pct`, `division_pct`, `conference_pct`, and `super_bowl_pct`. Optional filters: `conference=AFC|NFC`, `division=East|North|South|West`, `runs=100..5000`.

Discord: `/bts nfl status`, `/bts nfl matchup`, `/bts nfl team`, `/bts nfl tables`, `/bts nfl playoffs`, and `/bts nfl train` (ops user only). Prefix form: `!bts nfl matchup BUF MIA`. Restart the bot after updating so the slash commands register once under `/bts`.

## Model

`python -m nfl train` fits a standardized logistic regression for home win. Features use only earlier games: recent results, season offense and defense EPA, season ranks, takeaways, the listed quarterback's earlier passing EPA, and whether that quarterback is a backup or unavailable. Training weight is 1.0 for the newest season and multiplies by 0.75 for each older season. Ties are stored and used in team history, and they are left out of the win/loss training label. Injury reports from nflverse are stored in `nfl_injuries`.

The model file is `Output/NFL/nfl_model.joblib`. Training is skipped when the stored games have not changed.

```bash
cd Beyond-the-Stats
./.venv2/bin/python -m nfl ingest
./.venv2/bin/python -m nfl train
./.venv2/bin/python -m nfl tables
./.venv2/bin/python -m nfl status
./.venv2/bin/python -m nfl predict BUF MIA
```

## Pipeline order

The NFL job runs after the soccer pipeline. Soccer keeps the higher process priority. If soccer is already running, NFL waits and starts when soccer finishes.

`python startbts` queues an NFL refresh after the backend is healthy. The backend does the same on boot, including launchd restarts. A daily soccer run is followed by an NFL refresh, or an NFL retrain on soccer model days.

Manual controls:

- `POST /api/nfl/refresh` and `POST /api/nfl/retrain` (admin token)
- `python startbts nfl-refresh` and `python startbts nfl-retrain`
- Discord `/bts nfl refresh`, `/bts nfl retrain`, and `/bts nfl pipeline`

The backend posts NFL start and finish results to Discord, including holdout accuracy and the current Super Bowl leader.

Live ESPN polling is not part of this step.
