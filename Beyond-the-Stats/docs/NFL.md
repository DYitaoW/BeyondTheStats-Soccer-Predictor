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

`GET /api/nfl/team?team=BUF` and `GET /api/nfl/team/BUF` return the NFL team page: standing, regular division table, projected division table, offense and defense ranks, quarterback, leading passer/rusher/receiver, recent games, upcoming games, next-game odds, and playoff odds. `/api/team/Bills`, `/api/team/Bills/overview`, and `/api/team-overview?team=BUF` return that same NFL page instead of an empty soccer team payload.

`GET /api/nfl/standings` and `GET /api/nfl/tables/real` return the live real tables, each team's season profile and quarterback, that team's leading passer, rusher, and receiver, and league leaders in passing, rushing, and receiving yards.

`GET /api/nfl/tables/projected` returns the simulated season tables and odds grouped by division, conference, and overall. It also returns the regular division tables from completed games under `real`, and the projected division tables under `projected.conferences`, `conferences`, and `divisions` (`AFC East`). Each projected row includes `projected_wins`, `projected_losses`, `projected_record`, `current_record`, and `bye_pct`, the chance of the first-round playoff bye.

`GET /api/nfl/playoffs` returns the current and projected playoff seeds, the projected bracket, stage odds, bye odds, and the most likely conference and Super Bowl winners. It also includes the regular division tables and the projected division tables.

`GET /api/nfl/playoffs/bracket` returns the playoff bracket built from the most likely simulation results, through the Super Bowl, plus the regular and projected division tables.

`GET /api/nfl/games` returns regular-season games. Query `week` for one NFL week, `date` or `gameday` for one date, and `team` for one club. With no filter it returns the next week that still has an unplayed game. `week=all` returns the season. Unplayed games include the projected winner from the season simulation when that snapshot is available.

`GET /api/nfl/games/<game_id>` returns one game, the projected winner, and player projections for passing yards, passing touchdowns, rushing yards, rushing touchdowns, receiving yards, and receiving touchdowns.

`GET /api/nfl/players` returns current-season player totals. `GET /api/nfl/players/projections` returns season projections for those same stats. Both accept `team`, `position`, and `limit`.

`GET /api/nfl/tables` returns display tables for the app and website. `real` is the current standing from completed games, ranked with the official NFL division and conference tiebreakers, and grouped by division, conference, and overall. `projected` is the simulated season table, with expected wins and the same groupings. `playoffs` includes the current seeds, a projected bracket, the most likely conference and Super Bowl winners, and each team's chance to win the division, make the playoffs, earn each playoff seed, and reach the wild card, divisional round, conference championship, and Super Bowl. `conference_pct` is the chance to reach the Super Bowl. `super_bowl_pct` is the chance to win it. The pipeline stores the latest snapshot in `nfl_table_snapshots`. A request without `runs` returns that snapshot, including the previous snapshot while a refresh is still rewriting it. The API keeps the NFL history and model in memory so matchup, team, and standings requests do not rescan the player-week table. Optional filters: `conference=AFC|NFC`, `division=East|North|South|West`, `runs=100..5000`.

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
