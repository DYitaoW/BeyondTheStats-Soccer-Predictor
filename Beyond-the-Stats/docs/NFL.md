# NFL historical store and simple model

NFL code lives in `Beyond-the-Stats/nfl/`. It does not read or write the soccer database `Output/Status/bts_store.db`, the soccer pipelines, or the live soccer poller.

## What is stored

`python -m nfl ingest` downloads nflverse files only when the local copy is missing or the remote file changed, then upserts:

| Table | Source | Contents |
|---|---|---|
| `nfl_games` | `schedules/games.csv` | Seasons, scores, rest, ESPN id, starting quarterbacks |
| `nfl_team_week` | `stats_team_week_<season>.csv` | Team box score and EPA for each game |
| `nfl_player_week` | `stats_player_week_<season>.csv` | Player box score for each game |
| `nfl_injuries` | `injuries_<season>.csv` (2009 on) | Weekly injury report status |
| `nfl_rosters` | `roster_weekly_<season>.csv` (2016 on) | Weekly roster status (active, reserve, practice squad) for QB, RB, FB, WR, TE |

The SQLite file is `Output/NFL/nfl_store.db`. Raw downloads are cached under `Output/NFL/cache/`. Both are gitignored with the rest of `Output/`.

Override the directory with `BTS_NFL_OUTPUT_DIR` or the database with `BTS_NFL_STORE_PATH`.

Play-by-play files are not loaded in this first pass. The weekly player file already has player-level game stats.

Weekly rosters before 2016 are not loaded. In those files about 15% of players who played are missing and 5-9% are listed on reserve in a week they played. From 2016 on, more than 99% of players who played are listed as active.

## On-demand training and testing API

`GET /api/nfl` lists these routes and returns the same status payload as `GET /api/nfl/status`.

`POST /api/nfl/train` needs `X-Admin-Token`. It checks nflverse for changed files, retrains the NFL model, and does not start the soccer pipeline.

`GET /api/nfl/matchup?team_a=BUF&team_b=MIA` returns each side's win probability, decimal odds, and American odds. If those teams have a game on the current schedule, the scheduled home team is used. The reply also includes each team's season offense and defense ranks and the expected quarterback, including whether that quarterback is a backup and why the usual starter is out. `home_skill_out` and `away_skill_out` list skill players expected to miss the game, with position, status, and recent EPA per game.

`GET /api/nfl/team?team=BUF` returns that team's offense and defense rates, season ranks, quarterback status, and `skill_out` for its next game.

`GET /api/nfl/players?team_a=BUF&team_b=MIA` returns projected stat lines for each side's expected quarterback and top skill players (up to 3 RB, 5 WR, and 2 TE). `GET /api/nfl/players?team=BUF` does the same for that team's next game. See [Player stat projections](#player-stat-projections).

`GET /api/nfl/tables` returns AFC and NFC division tables, conference tables, and simulated `playoff_pct`, `division_pct`, `conference_pct`, and `super_bowl_pct`. Optional filters: `conference=AFC|NFC`, `division=East|North|South|West`, `runs=100..5000`.

Discord: `/nfl status`, `/nfl matchup`, `/nfl team`, `/nfl tables`, `/nfl playoffs`, and `/nfl train` (ops user only). Prefix form: `!bts nfl matchup BUF MIA`. Restart the bot after updating so the new slash commands register.

## Model

`python -m nfl train` fits two logistic regressions for home win and saves them together in `Output/NFL/nfl_model.joblib`:

- **Market model**, used when the game has a betting line: no-vig moneyline probability, spread, and total from the nflverse schedule.
- **Stats model**, used when there is no line yet (for example week 18 before lines open, or hypothetical playoff games). Inputs: margin-aware Elo, opponent-adjusted offense and defense EPA per play, starting quarterback value, quarterback drop from the usual starter, recent point-margin form, rest, home field (0 at neutral sites), and missing skill-player production.

Betting lines are model inputs only. They never appear in API, Discord, or pipeline-status output, and market comparisons are removed from the API metrics. `python -m nfl train` prints the full metrics.

How the features work (`nfl/features.py`):

- Elo moves more for bigger wins and reverts a third of the way to the mean each offseason.
- Season stats are blended with last season regressed halfway to the league average. That prior counts as 10 games, so it fades as the season goes on. Recent form is an exponentially weighted average weighted toward the last few games, and half of it carries into a new season.
- A quarterback's value is shrunk EPA per play over passes, sacks, and his own runs, with older seasons discounted. For a game not yet played, the listed starter (or the usual starter, if none is listed) is replaced by the team's next quarterback when he is ruled out, on reserve, or off the roster. The replacement must be on the roster and not ruled out. A listed starter on the practice squad is kept, because he is usually promoted for the game. Finished games use the starter who actually played.
- Skill players (RB, FB, WR, TE) are valued by recent receiving plus rushing EPA per game, weighted toward recent games and shrunk for players with few games. A player counts for a team for 4 of its games after his last appearance for it, and moves to his new team when he plays for it. `skill_missing_diff` is the production of players expected to miss the game: ruled out on the injury report, on reserve, or no longer on the weekly roster. Questionable players count 30%. When a team's report for a week is not out yet, its report from the previous two weeks is used.
- Skill-player efficiency alone (EPA per target or carry) did not help, even when the model knew who actually played. Missing production helped every season from 2019 to 2026 but not 2009-2018. Adding it to the market model did not help consistently, so the market model is unchanged.
- Missing rest is computed from the team's previous game date.
- Games on the same date are featured before any of them is recorded.
- `altitude` is 1 for Denver home games. Team-by-team home edges were tested and dropped: a team's home edge in 2010-2017 did not predict its edge in 2018-2025 (correlation -0.12). Denver's edge (+2.6 points against a league +2.1) was the one venue effect that held up. Travel distance, time-zone changes, early body-clock kickoffs, dome teams playing in the cold, and prime time did not help held-out seasons either.
- Division, wind, temperature, passing EPA, point margin, win rate, and takeaways are computed and shown, but are not model inputs. They did not improve held-out seasons, and weather is only filled in after a game.

Parameters were tuned on 2009-2018 walk-forward log loss. Older seasons get training weight 0.85 per year of age.

Each retrain scores the last 8 seasons walk-forward. Each season is predicted by models fitted only on earlier seasons. Results are saved under `metrics.backtest`, with a calibration table. `accuracy`, `brier`, and `log_loss` at the top level are for the newest season. Ties are stored and used in team history, and they are left out of the win/loss label.

Training is skipped when the stored games, feature set, and parameters have not changed. A model file from an older feature set is refused until it is retrained.

Old `OAK`, `SD`, and `STL` codes in schedules and injury reports are stored as `LV`, `LAC`, and `LA`, so each franchise keeps one history. Rows stored earlier are rewritten once when the store is opened.

## Player stat projections

`nfl/players.py` projects a player's line for one game. Quarterbacks get attempts, completions, passing yards, passing TDs, interceptions, carries, rushing yards, and rushing TDs, plus the chance of 2+ passing TDs. Running backs get rushing and receiving lines, and receivers and tight ends get targets, receptions, receiving yards, and receiving TDs. Every skill player also gets an anytime-TD chance (Poisson from his projected rushing plus receiving TDs).

There is one gradient-boosted regression (Poisson loss) for each position group (QB, RB/FB, WR/TE) and stat. The inputs are:

- the player's recent games (weighted average), season so far, and last season;
- his share of the team's targets, carries, or pass attempts;
- the team's pass attempts, carries, and yards; its adjusted offense; the opponent's adjusted defense and its passing and rushing yards, TDs, interceptions, and sacks allowed, plus receiving yards allowed to the player's position;
- home, dome, wind, cold, rest, week, expected margin and total, the expected quarterback's value, and whether he is a backup;
- the target and carry shares of teammates expected to miss the game (the same injury report and roster rules as the game model), and whether the player himself is questionable.

The expected margin and total come from the betting lines when a game has them, and from Elo and points per game otherwise. They are inputs only. The reply lists player projections and nothing derived from a line.

Training rows are built from 2009 on, the first season with injury reports. Quarterback rows use the starter who played. Skill rows include every player who played for the team in its last 4 games and was not ruled out, so a game he then missed counts as zeros, as it would for anyone betting on that line. Serving uses the expected starter and the players with the most expected targets plus carries who are not ruled out.

The model is saved in `Output/NFL/nfl_player_model.joblib`. It is retrained with the game model (`train_on_demand`, the NFL pipeline, `POST /api/nfl/retrain`) and skipped when the data has not changed. If it fails, the game model is still saved. Each retrain scores the last 3 seasons walk-forward; `python -m nfl players-backtest --seasons 8` scores more.

Walk-forward results, 2019-2026 (mean absolute error per player-game; recent = the player's weighted recent average, season = his season-to-date average):

| Group | Stat | Mean | Model | Recent | Season |
|---|---|---|---|---|---|
| QB | Attempts | 32.0 | 7.25 | 8.24 | 8.51 |
| QB | Completions | 20.7 | 5.03 | 5.70 | 5.87 |
| QB | Passing yards | 229.0 | 61.9 | 69.2 | 71.3 |
| QB | Passing TDs | 1.45 | 0.92 | 0.96 | 0.98 |
| QB | Interceptions | 0.70 | 0.71 | 0.74 | 0.74 |
| QB | Rushing yards | 16.8 | 11.9 | 12.3 | 12.4 |
| RB | Carries | 6.2 | 2.97 | 3.23 | 3.25 |
| RB | Rushing yards | 26.5 | 16.5 | 17.7 | 17.6 |
| RB | Receiving yards | 10.0 | 9.2 | 9.7 | 9.8 |
| WR/TE | Targets | 3.3 | 1.72 | 1.83 | 1.83 |
| WR/TE | Receptions | 2.1 | 1.27 | 1.35 | 1.36 |
| WR/TE | Receiving yards | 25.6 | 17.8 | 18.9 | 19.0 |
| WR/TE | Receiving TDs | 0.17 | 0.25 | 0.26 | 0.26 |

The model beats both baselines on every stat, by MAE and by RMSE. Quarterback volume and yards gain the most (about 10%), because team pace, opponent, and game script matter there. Touchdowns and interceptions stay close to the baselines; single-game scoring is mostly noise.

## Standings and playoff simulation

`nfl/tiebreak.py` applies the NFL division and wild-card tiebreakers: head-to-head (a sweep for three or more wild-card clubs), division record, common games (at least four for wild cards), conference record, strength of victory, strength of schedule, net points, then a coin toss. The points-ranking steps and net touchdowns are not modelled.

`nfl/season.py` plays the remaining regular season week by week. Each run first draws how far each team's true strength may be from its rating: 0.5 log-odds before the season, shrinking as sqrt(4 / (4 + games played)). Each simulated result then moves both teams' strength for their later games (0.2 log-odds per unit of surprise). Margins are drawn so that rare ties and the net-points tiebreakers can happen. Playoff games use the current season's team state, and the Super Bowl is played at a neutral site.

### Playoff-odds backtest

`python -m nfl sim-backtest` replays each finished season since 2006 to before week 1 and after weeks 4, 8, and 12. It predicts the rest of that season with a stats model fitted on earlier seasons only, and with no lines, listed starters, injury reports, or rosters for future weeks. It simulates the season with the pre-2020 six-team format where needed, and scores playoff and division odds against what happened. It also scores two base-rate forecasts: every team at the league playoff rate, and last season's playoff teams at the historical return rate (about 53%).

Historical facts from the store (1999-2025): 52% of playoff teams make it again the next season (48% in 1999-2009, 57% since 2020). Next-season win% keeps only a third of this season's distance from .500. Teams whose record beat their points-based expectation by 8+ points fell from .664 to .516 the next year.

Results, 2006-2025, playoff Brier score (lower is better):

| Checkpoint | Before the uncertainty settings | Now | Same rate for all | Last season's playoff teams at 53% |
|---|---|---|---|---|
| Preseason | 0.2191 | 0.2126 | 0.2379 | 0.2256 |
| After week 4 | 0.1629 | 0.1610 | | |
| After week 8 | 0.1333 | 0.1320 | | |
| After week 12 | 0.0994 | 0.0990 | | |

Before the uncertainty settings, last season's playoff teams were given a 59% preseason chance to return, against 54% that did. Now it is 54%. The settings were tuned on 2006-2015 and checked on 2016-2025, where they improved every checkpoint.

Tested and not used:

- A direct penalty for last season's playoff teams: it hurt 2006-2015 and helped 2016-2025 only after week 4.
- Game-level momentum and luck features (win streak, last-3 margin, faster form averages, form minus season baseline, win% minus points-based expectation, close-game record, last-season playoff status): none improved both 2009-2018 and 2019-2026. The model rates teams on margins and EPA rather than wins, and its smoothed form input already carries recent results.

```bash
cd Beyond-the-Stats
./.venv2/bin/python -m nfl ingest
./.venv2/bin/python -m nfl train
./.venv2/bin/python -m nfl tables
./.venv2/bin/python -m nfl status
./.venv2/bin/python -m nfl predict BUF MIA
./.venv2/bin/python -m nfl players BUF MIA
./.venv2/bin/python -m nfl players-backtest --seasons 8
```

## Pipeline order

The NFL job runs after the soccer pipeline. Soccer keeps the higher process priority. If soccer is already running, NFL waits and starts when soccer finishes.

`python startbts` queues an NFL refresh after the backend is healthy. The backend does the same on boot, including launchd restarts. A daily soccer run is followed by an NFL refresh, or an NFL retrain on soccer model days.

Manual controls:

- `POST /api/nfl/refresh` and `POST /api/nfl/retrain` (admin token)
- `python startbts nfl-refresh` and `python startbts nfl-retrain`
- Discord `/nfl refresh`, `/nfl retrain`, and `/nfl pipeline`

Discord posts follow the soccer rules. Automatic NFL runs (the daily run after soccer, backend boot, and the refresh `python startbts` queues with `?trigger=startup`) post only when they fail. Manual runs (`POST /api/nfl/refresh|retrain`, `python startbts nfl-refresh|nfl-retrain`, Discord `/nfl refresh|retrain`) post when they start and when they finish, including holdout accuracy and the current Super Bowl leader.

Live ESPN polling is not part of this step.
