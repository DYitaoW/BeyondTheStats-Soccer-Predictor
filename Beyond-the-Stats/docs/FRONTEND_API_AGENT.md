# Beyond the Stats — Frontend API Agent Spec

Use this file when designing or implementing a web, iOS, or widget UI.
It lists the public queries a frontend should call and the payload shapes
those queries return.

Captured against a live local backend on 2026-12-22. Payload keys are the
source of truth. Sample values can be empty when this environment has no
settled results yet.

Companion docs:

- `docs/API_V2_INTEGRATION_GUIDE.md` — older boot/list/detail migration notes
- `docs/DISCORD_OPS_QUERIES.txt` — Discord ops commands, not the consumer UI
- `GET /api/help` — machine-readable route list

---

## 1. How a frontend agent should use this file

1. Design screens from the screen map in section 3. Do not invent endpoints.
2. Call list endpoints for cards. Call detail endpoints only after a tap.
3. Treat `match_id` and `sync_key` as dual identifiers. A fixture may have
   only `sync_key` until ESPN publishes a numeric id.
4. Render names from `team_id` plus the name fields on the row, or from
   `payload.teams` on league-data. Do not fuzzy-match club names.
5. Check probability scale before formatting. Values may be `0.44` or `44.0`.
6. Dates on cards are Eastern Time. API timestamps are UTC ISO-8601.
7. Keep admin, debug, pipeline mutation, and test routes out of the consumer UI.

Base URL examples:

```text
Local:  http://127.0.0.1:8000
Public: the deployed Beyond the Stats API host
```

Responses at or above 1000 bytes are gzip-compressed. Browsers and
`URLSession` decompress automatically.

---

## 2. Global payload rules

### Identifiers

| Field | Meaning |
|---|---|
| `match_id` | ESPN numeric id when the game is on a scoreboard. May be missing. |
| `sync_key` | Canonical fixture key, for example `2026-12-22\|tigresuanl\|jurez`. Always usable. |
| `team_id` | Stable club id, for example `arsenal` or `arsenal-women`. |
| `competition` | Canonical competition label, for example `England/Premier League`. |

Match detail accepts either identifier:

```http
GET /api/match/401945609
GET /api/match/2026-12-22%7Ctigresuanl%7Cjurez
GET /api/match?sync_key=2026-12-22%7Ctigresuanl%7Cjurez
GET /api/match?match_id=401945609
```

URL-encode `sync_key` because it contains `|`.

### Time

| Field | Zone |
|---|---|
| `match_date`, `match_date_iso`, `date_label`, `time_label`, `today_date` | America/New_York calendar / display |
| `match_datetime_et` | Eastern local timestamp |
| `match_datetime_utc`, `kickoff_utc`, `server_time_utc`, `*_utc` | UTC |

`date=today` means today in Eastern Time.

### Probabilities and odds

- `prob_home`, `prob_draw`, `prob_away` may be fractions or percents.
- If a value is `<= 1`, treat it as a fraction and multiply by 100 for display.
- If a value is `> 1`, it is already a percent.
- Prefer `prob_*_text` when present.
- `odds_*` are decimal odds.
- `predicted_result` is `H`, `D`, or `A`.
- `winner_label` is display text such as `Pred: Arsenal` or `Schedule only`.
- `schedule_only` / `has_prediction=false` means show the fixture with no pick.

### Team display

Rows include both raw and display names:

```text
home_team, home_team_full, home_team_short, home_team_abbr, home_team_id, home_team_logo
away_team, away_team_full, away_team_short, away_team_abbr, away_team_id, away_team_logo
```

Women's clubs have distinct ids (`arsenal-women`). Do not reuse a men's id.

League-data payloads put the shared name registry in `teams`:

```json
{
  "count": 20,
  "by_id": {},
  "by_name": { "Arsenal": "arsenal" },
  "list": [
    {
      "team_id": "arsenal",
      "full_name": "Arsenal",
      "short_name": "Arsenal",
      "abbreviation": "ARS",
      "team_logo": "arsenal.png",
      "team": "Arsenal",
      "aliases": ["Arsenal"]
    }
  ]
}
```

Table rows keep `team` + `team_id`. Look up full/short/abbr/logo in `teams`.

### Live status

| `status` | UI |
|---|---|
| `pre` | Scheduled |
| `in` | Live, show `clock` / `home_score` / `away_score` |
| `post` | Final |

---

## 3. Screen map

| Screen | Primary query | Follow-up query |
|---|---|---|
| App launch | `GET /api/startup` | none |
| Today | `GET /api/today?compact=1` | `GET /api/match/<id\|sync_key>` |
| Live | `GET /api/live-scores?compact=1` or SSE `/api/live-scores/stream` | match detail |
| Schedule | `GET /api/upcoming/global?date=YYYY-MM-DD` | match detail |
| Home cards | `GET /api/home/upcoming?compact=1` | match detail |
| League hub | `GET /api/home/league-sidebar` and `GET /api/league-leaders` | league or cup detail |
| League page | `GET /api/league-data/<competition>` | team page |
| Cup page | `GET /api/cup-data/<competition>` | match detail |
| Team page | `GET /api/team/<team>?overview=true` | next game / match |
| Team picker | `GET /api/teams/catalog` | team page |
| Results | `GET /api/past-games?date=today&compact=1` | match detail |
| H2H | `GET /api/h2h?team1=&team2=` | none |
| Accuracy | `GET /api/accuracy?window=30d` | none |
| Widget | `GET /api/mobile/widget` | none |
| Legal | `GET /api/legal` then `/api/legal/<id>` | none |

Do not boot the app with `/api/league-tables` or `/api/real-tables`. Those
payloads were about 0.8–1.0 MB in the live capture. Use
`/api/league-data/<competition>` for one competition.

---

## 4. Launch and today

### `GET /api/startup`
Alias: `GET /api/bootstrap`

No query parameters. Live size about 4.6 KB.

```json
{
  "ok": true,
  "server_time_utc": "2026-12-22T18:44:34.597774+00:00",
  "today_date": "2026-12-22",
  "poller": {
    "started": true,
    "thread_alive": true,
    "last_cycle_utc": "2026-12-22T18:40:56.640675+00:00",
    "last_cycle_games": 3,
    "competitions_in_memory": ["Portugal/Liga Portugal", "Club Friendlies"],
    "total_games_in_memory": 3,
    "last_polled_utc": "2026-12-22T18:40:56.568501+00:00",
    "effective_poll_date": "2026-12-22",
    "poll_dates": ["2026-12-22", "2026-12-23"]
  },
  "live_scores": {
    "total_games": 3,
    "competitions": {}
  },
  "upcoming_today": {
    "total_games": 0,
    "games": []
  }
}
```

`live_scores.competitions` is keyed by canonical competition name. Each value
has `competition`, `last_polled_utc`, and `games[]`.

### `GET /api/today`
Alias: `GET /api/today/compact`

| Query | Meaning |
|---|---|
| `date` | `YYYY-MM-DD` or `today`. Default today ET. |
| `competition` | Optional competition filter. |
| `compact` | `1` / `true` for card rows. |
| `refresh` | `1` forces a live refresh. |

Live top-level keys:

```text
ok, date, is_today, server_time_utc, summary, matches, by_competition
```

`summary` keys: `total_games`, `live`, `scheduled`, `completed`, `matched`,
`upcoming_only`, `live_only`.

Use `matches` for a single list, or `by_competition` for grouped sections.

---

## 5. Live scores

### `GET /api/live-scores`
### `GET /api/live-scores/compact`

| Query | Meaning |
|---|---|
| `competition` | Optional competition filter. |
| `compact` | Compact card rows. `/compact` implies this. |
| `refresh` | Force poll. |

Top-level keys: `ok`, `competitions`, `poller`, and `compact` on the compact route.

Compact live game keys:

```text
match_id, sync_key, competition, match_date, match_datetime_et, kickoff_utc,
home_team, away_team, home_team_full, home_team_short, home_team_abbr,
home_team_id, home_team_logo, away_team_full, away_team_short, away_team_abbr,
away_team_id, away_team_logo, home_score, away_score, status, status_type,
clock, clock_seconds, period, goalscorers, red_cards, yellow_cards
```

`goalscorers[]` items: `team` (`home`/`away`), `scorer`, `minute`, `type`.
Cards use `team`, `player`, `minute`.

### `GET /api/live-scores/stream`

Server-sent events for in-play refresh. Use this or poll compact live scores.
Do not poll the full live payload on a short interval.

### History

```http
GET /api/live-score-history?date=today&compact=1
GET /api/past-live-scores?from=YYYY-MM-DD&to=YYYY-MM-DD
```

| Query | Meaning |
|---|---|
| `date` | One day |
| `from`, `to` | Inclusive range |
| `league` | Competition filter |
| `match_id` | One match |
| `compact` | Card rows |
| `limit`, `offset` | Pagination |

---

## 6. Upcoming predictions

### `GET /api/upcoming/<mode>`

Modes that returned data in the live capture: `global`, `all`, `mls`,
`friendlies`. `cups`, `womens`, and `extra` are valid modes and can be empty
outside their windows.

| Query | Meaning |
|---|---|
| `date` | `YYYY-MM-DD` or `today` |
| `month` | `YYYY-MM` |
| `window` | `2week` or `4week` (`4week` includes recent past) |
| `match_id` | One fixture |
| `compact` | Smaller card rows |
| `full` | Legacy full rows. Default global rows are already list rows. |
| `limit`, `offset` | Pagination |

Default response:

```json
{
  "ok": true,
  "total": 692,
  "rows": [],
  "stats": {
    "correct_total": 0,
    "total_predictions": 0,
    "pending_total": 0,
    "accuracy_pct": 0.0,
    "settled_total": 0
  },
  "league_stats": [
    {
      "competition": "England/Premier League",
      "correct_total": 0,
      "settled_total": 0,
      "pending_total": 0,
      "total_predictions": 0,
      "accuracy_pct": 0.0
    }
  ],
  "available_leagues": [
    { "name": "England/Premier League", "live_score_tier": "full" }
  ]
}
```

Default list-row keys from the live capture:

```text
competition, match_date, match_date_iso, match_datetime_et, match_datetime_utc,
weekday, date_label, time_label,
home_team, away_team, canonical_home_team, canonical_away_team,
home_team_full, home_team_full_name, home_team_short, home_team_short_name,
home_team_abbr, home_team_abbreviation, home_team_id, home_team_logo,
away_team_full, away_team_full_name, away_team_short, away_team_short_name,
away_team_abbr, away_team_abbreviation, away_team_id, away_team_logo,
sync_key, match_id, predicted_result, winner_label,
prob_home, prob_draw, prob_away, prob_home_text, prob_draw_text, prob_away_text,
pred_home_goals, pred_away_goals, odds_home, odds_draw, odds_away,
actual_home_goals, actual_away_goals, actual_result, is_correct,
has_prediction, prediction_quality, prediction_note, prediction_key,
schedule_only, source, live_status, live_updates, live_updates_eligible,
last_5_home, last_5_away, clean_sheet
```

`?full=1` adds the deeper prediction markets listed in section 8.

Predicted fixtures kicking off today through seven days ahead (ET) also carry
MatchInsights fields on the list row: last-5 form, momentum, H2H, HT/xPTS,
and ratings.

### `GET /api/home/upcoming`

| Query | Meaning |
|---|---|
| `start`, `end` | Date window. Default today ET. |
| `compact` | Card rows |

Top-level keys: `ok`, `start_date`, `end_date`, `window_start`, `window_end`,
`groups`, `rows`.

`groups[]` items: `league`, `matches`.

### `GET /api/mobile/widget`

| Query | Meaning |
|---|---|
| `league` | Optional competition |
| `team` | Optional team |
| `limit` | 1–50, default 10 |
| `mode` | Optional upcoming mode |

```json
{
  "ok": true,
  "count": 10,
  "total": 672,
  "generated_at_utc": "2026-12-22T18:44:36Z",
  "rows": [
    {
      "competition": "England/Premier League",
      "match_date": "2026-12-22",
      "match_datetime_utc": "2026-12-22T20:00:00Z",
      "home_team": "Arsenal",
      "away_team": "Chelsea",
      "predicted_result": "H",
      "prob_home": 44.0,
      "prob_draw": 28.5,
      "prob_away": 27.5
    }
  ]
}
```

---

## 7. Match detail

```http
GET /api/match/<match_id|sync_key>
GET /api/match?match_id=<id>
GET /api/match?sync_key=<key>
```

Live envelope:

```json
{
  "ok": true,
  "source": "upcoming",
  "game": {}
}
```

Always read the match from `game`, not from the top level.

Live pre-match `game` keys included names, ids, logos, probabilities,
expected goals, xPTS, ratings, last-5 form, momentum, H2H, and:

```text
live_status, live_updates, live_updates_eligible, prediction_note,
upcoming_prediction, prematch_prediction
```

A live or finished match can also include lineups, box score, scorers,
cards, shot data, and `live_prediction`.

If the client already has a list card, render that immediately and fill
detail fields when this request returns.

Missing id:

```json
{ "ok": false, "error": "match_id required" }
```

Unknown id returns 404.

Supports `If-None-Match` / ETag.

---

## 8. Full match prediction fields

Use these on match detail and `?full=1` upcoming rows.

| Group | Keys |
|---|---|
| 1X2 | `prob_home`, `prob_draw`, `prob_away`, `prob_*_text`, `predicted_result`, `winner_label`, `odds_*` |
| Goals | `pred_home_goals`, `pred_away_goals`, `correct_score_dist`, `total_goals_dist`, `first_to_score`, `clean_sheet`, `double_chance` |
| xPTS | `xpts_home`, `xpts_away`, `expected_points` |
| Half markets | `pred_*_goals_ht`, `prob_*_ht`, `ht_correct_score_dist`, `htft_prediction`, `predicted_htft`, `prob_highest_scoring_half` |
| Combos | `prob_home_win_and_over_2_5`, `prob_away_win_and_over_2_5`, `prob_home_win_clean_sheet`, `prob_away_win_clean_sheet`, `prob_btts_and_over_2_5` |
| Predicted stats | `pred_*_shots`, `pred_*_sot`, `pred_*_corners`, `pred_*_possession`, `pred_*_fouls`, `pred_*_cards` |
| Form | `last_5_home`, `last_5_away`, `last_5_home_at_home`, `last_5_away_at_away` |
| H2H | `head_to_head`, `h2h_summary` |
| Momentum | `home_momentum`, `away_momentum` |
| Goal markets | `prob_both_score`, `prob_over_1_5`, `prob_over_2_5`, `prob_over_3_5`, `prob_home_goals_0/1plus/2plus`, `prob_away_goals_0/1plus/2plus` |
| Ratings | `home_attack_rating`, `home_defence_rating`, `away_attack_rating`, `away_defence_rating` |

`h2h_summary`: `home_wins`, `away_wins`, `draws`, `avg_total_goals`,
`btts_rate`, `matches_played`.

Momentum objects: `unbeaten_streak`, `win_streak`, `scoring_streak`,
`clean_sheet_streak`, `form_guide`, `points_last_5`, `goal_diff_last_5`,
`clean_sheets_last_5`, `shot_conversion_rate`.

`asian_handicap` is gone. Do not design UI for it.

---

## 9. Results

### `GET /api/past-games`

| Query | Meaning |
|---|---|
| `date` or `week_start` | One day / week |
| `from`, `to` | Range |
| `league` | Competition |
| `match_id` | One match |
| `compact` | Card rows |
| `page` | Week pagination, 1 = latest |
| `limit`, `offset` | Flat pagination |

Empty live response:

```json
{ "ok": true, "total": 0, "limit": 1, "offset": 0, "compact": false, "rows": [] }
```

Settled rows add actual scores and `is_correct` beside the pre-match pick.

---

## 10. Teams

### `GET /api/teams/catalog`

| Query | Meaning |
|---|---|
| `competition` | Optional filter |

Live top-level keys:

```text
ok, generated_at, competition_filter, competitions, competition_count,
teams, teams_detailed, team_count, by_competition, teams_with_competitions
```

- `teams`: string names
- `teams_detailed[]`: `id`, `full_name`, `short_name`, `abbreviation`, `league`, `logo_file`, `aliases`
- `by_competition`: competition → team name list

This payload was about 433 KB. Cache it.

### `GET /api/teams?mode=global|mls|extra`

Smaller mode-specific team list.

### `GET /api/team/<team>`
### `GET /api/team?team=<team>&mode=global`

Live keys:

```text
ok, team, display_team, team_full, team_short, team_abbr, team_id, team_logo,
team_info, mode, form, weighted_form, recent_matches, upcoming_games,
next_game, head_to_head, prediction_accuracy
```

`team_info`: `id`, `full_name`, `short_name`, `abbreviation`, `league`,
`logo_file`, `aliases`.

### `GET /api/team/<team>?overview=true`
### `GET /api/team-overview?team=<team>`
### `GET /api/team/<team>/overview`

Live overview keys:

```text
ok, team, canonical_name, team_full, team_short, team_abbr, team_id,
team_logo, team_info, primary_league, active_competitions, ratings,
season_averages, momentum, last_game_lineup, predicted_season_finishes,
last_5_matches, last_5_home, last_5_away, next_game
```

`ratings`: `attack_rating`, `defence_rating`, `overall_rating`.

`season_averages`: `matches_recorded`, `shots_per_game`,
`shots_on_target_per_game`, `corners_per_game`, `possession_pct`,
`fouls_per_game`, `passes_per_game`, `pass_accuracy_pct`,
`goals_scored_per_game`, `goals_conceded_per_game`.

### `GET /api/team/<team>/next-game`
### `GET /api/team/next-game?team=<team>`

```json
{
  "ok": true,
  "team": "Arsenal",
  "display_team": "Arsenal",
  "has_game": false,
  "status": "none",
  "is_live": false,
  "game": null
}
```

When `has_game` is true, `game` uses the match-detail field set.

### `GET /api/teams/<team_id>/roster?competition=`

Roster / ESPN stats for one club.

### `GET /api/h2h?team1=<team>&team2=<team>&mode=global`

Live keys: `ok`, `team1_form`, `team2_form`, `h2h_data`, `h2h_data_reverse`,
`h2h_total_games`.

The older help text mentions `home` and `away`. The current handler reads
`team1` and `team2`.

---

## 11. Leagues and cups

### Hub

```http
GET /api/home/league-sidebar
GET /api/league-leaders
GET /api/help/all
```

`/api/home/league-sidebar`:

```json
{
  "ok": true,
  "leagues": [
    { "dataset": "europe", "league": "England/Premier League", "winner": "Arsenal", "win_pct": 18.2 }
  ]
}
```

`/api/league-leaders`:

```json
{
  "ok": true,
  "leagues": [
    {
      "competition": "England/Premier League",
      "predicted_winner": "Arsenal",
      "predicted_winner_odds": 18.2,
      "current_leader": "Arsenal",
      "leader_source": "real"
    }
  ],
  "cups": [
    { "competition": "England/FA Cup", "predicted_winner": "Arsenal", "predicted_winner_odds": 12.0 }
  ]
}
```

MLS rows can also include `east_leader`, `west_leader`, `mls_cup_winner`.

### `GET /api/league-data/<competition>`

Competition path must be URL-encoded, for example
`/api/league-data/England/Premier%20League`.

Live top-level keys:

```text
ok, competition, format, predicted, real, bracket, fixtures,
predicted_table, position_odds, winners_odds, real_table,
simulations_run, qualification_zones, form_table, comparison, teams
```

Use:

- `real.standings` or `real_table.groups[].entries` for the current table
- `predicted_table` for the simulated finish
- `qualification_zones` and row `qualification` for colored bands
- `form_table.overall|home|away` for last-5 form tables
- `comparison.biggest_gainers` / `biggest_fallers` for weekly movers
- `teams` for names and logos
- `fixtures` for remaining matches
- `bracket` for cups, MLS, NWSL, and nations leagues

Qualification zone object:

```json
{
  "name": "Champions League",
  "short_name": "UCL",
  "positions": [1, 2, 3, 4],
  "color": "#1976D2",
  "type": "champions_league"
}
```

Predicted table row keys:

```text
position, team, team_id, P, W, D, L, GF, GA, GD, Pts,
PlayedReal, PlayedPred, win_league_pct, top4_pct, bottom3_pct,
most_likely_position, most_likely_position_pct, position_odds,
sim_runs, qualification
```

Real table row keys:

```text
team, team_id, rank, position, P, W, D, L, GF, GA, GD, Pts, qualification
```

Friendlies (`Club Friendlies`, `International/Friendly`) return an
upcoming-only payload:

```text
ok, competition, upcoming_only, format, total, next_match_date,
upcoming_games, generated_at_utc
```

`?compact=1` shrinks those game rows. There is no table.

Nations League payloads add `tiers`, grouped tables, and two-legged
`knockout_ties`.

NWSL payloads add playoff `bracket`, `nwsl_winners_odds`, and
`nwsl_playoffs`.

### Cups

```http
GET /api/cup-data
GET /api/cup-data/<competition>
GET /api/cup-bracket?competition=<competition>
GET /api/real-cup-data?competition=<competition>
GET /api/world-cup
GET /api/tournament/<key>
GET /api/competition-data?competition=<competition>
```

`/api/cup-data` live shape:

```json
{
  "ok": true,
  "count": 11,
  "cups": [
    {
      "competition": "England/FA Cup",
      "format_style": "knockout",
      "position_stages": [],
      "path": "/api/cup-data/England/FA Cup"
    }
  ]
}
```

Unmapped cup clubs stay `schedule_only` with `winner_label = "Schedule only"`.
Do not invent a prediction for those rows.

### Bulk tables

```http
GET /api/league-tables?mode=global
GET /api/real-tables?competition=<optional>&refresh=1
```

Use these for admin or offline jobs. Consumer screens should load one
competition through `/api/league-data`.

---

## 12. Accuracy, stats, help, legal

```http
GET /api/accuracy?window=30d|90d|season&competition=&min_games=1
GET /api/stats
GET /api/scorers
GET /api/help
GET /api/help/all
GET /api/legal
GET /api/legal/privacy
GET /api/legal/terms
GET /api/legal/subscriptions
GET /api/info/changes
GET /api/info/roadmap
GET /api/info/upcoming
GET /api/last-refresh
GET /api/health
```

Accuracy metrics: `n`, `hit_rate`, `brier`, `log_loss`, `rps`, `skill`,
`draw_pred`, `draw_actual`.

`/api/legal` returns `documents[]` with `id`, `title`, `effective_date`,
`url`, `api_url`.

---

## 13. Device notifications and Live Activities

These are client registration APIs, not page content.

Public device routes:

```http
POST /api/notifications/register
POST /api/notifications/unregister
POST /api/notifications/subscribe
POST /api/notifications/unsubscribe
POST /api/notifications/subscribe/team
POST /api/notifications/unsubscribe/team
GET  /api/notifications/preferences?token=
GET  /api/notifications?limit=20&match_id=&sync_key=&team=&type=
POST /api/live-activities/register
POST /api/live-activities/unregister
POST /api/live-activities/settings
GET  /api/live-activities/settings?device_token=
POST /api/live-activities/channel
POST /api/live-activities/push-to-start/register
POST /api/live-activities/push-to-start/unregister
```

Registering a device follows nothing. The UI must subscribe to a match
(`match_id` and/or `sync_key`) or a team (`team` or `team_id`).

`GET /api/notifications` returns the in-app feed. Live capture:

```json
{ "ok": true }
```

Admin broadcast, test pushes, and Live Activity update/end require
`X-Admin-Token` or `Authorization: Bearer <MUTATION_API_TOKEN>`. A consumer
frontend must not call those routes.

---

## 14. Optional write queries

Use only on an explicit prediction tool screen.

```http
POST /api/predict
POST /api/predict/mls
POST /api/predict/extra
```

JSON body: `home_team`, `away_team`, and mode where required.

```http
GET|POST /api/redeem?code=
```

---

## 15. Complete frontend query list

```text
GET  /api/startup
GET  /api/bootstrap
GET  /api/today
GET  /api/today/compact
GET  /api/live-scores
GET  /api/live-scores/compact
GET  /api/live-scores/stream
GET  /api/live-score-history
GET  /api/past-live-scores
GET  /api/match/<match_id|sync_key>
GET  /api/match?match_id=&sync_key=
GET  /api/upcoming/<mode>
GET  /api/home/upcoming
GET  /api/home/league-sidebar
GET  /api/past-games
GET  /api/mobile/widget
GET  /api/teams
GET  /api/teams/catalog
GET  /api/team
GET  /api/team/<team>
GET  /api/team/<team>/overview
GET  /api/team-overview
GET  /api/team/next-game
GET  /api/team/<team>/next-game
GET  /api/teams/<team_id>/roster
GET  /api/h2h
GET  /api/league-data/<competition>
GET  /api/cup-data
GET  /api/cup-data/<competition>
GET  /api/cup-bracket
GET  /api/real-cup-data
GET  /api/world-cup
GET  /api/tournament/<key>
GET  /api/competition-data
GET  /api/league-tables
GET  /api/real-tables
GET  /api/league-leaders
GET  /api/accuracy
GET  /api/stats
GET  /api/scorers
GET  /api/help
GET  /api/help/all
GET  /api/legal
GET  /api/legal/<doc_id>
GET  /api/info/changes
GET  /api/info/roadmap
GET  /api/info/upcoming
GET  /api/health
GET  /api/last-refresh
GET  /api/notifications
POST /api/notifications/register
POST /api/notifications/unregister
POST /api/notifications/subscribe
POST /api/notifications/unsubscribe
POST /api/notifications/subscribe/team
POST /api/notifications/unsubscribe/team
GET  /api/notifications/preferences
POST /api/live-activities/register
POST /api/live-activities/unregister
POST /api/live-activities/settings
GET  /api/live-activities/settings
POST /api/live-activities/channel
POST /api/live-activities/push-to-start/register
POST /api/live-activities/push-to-start/unregister
POST /api/predict
POST /api/predict/mls
POST /api/predict/extra
GET|POST /api/redeem
```

Out of scope for a consumer frontend:

```text
/api/admin/*
/api/debug/*
/api/test/*
/api/refresh
/api/retrain
/api/pipeline/*
/api/notifications POST broadcast
/api/live-activities/update
/api/live-activities/end
/api/team-mappings/*
```

---

## 16. UI design constraints

- Launch from `/api/startup`. Target a small first payload.
- Schedule screens should request one date at a time.
- Match detail is on demand.
- Show live score, clock, scorers, and cards from compact live rows.
- Show 1X2 probabilities and `winner_label` on upcoming cards.
- If `has_prediction` is false, show the fixture as schedule-only.
- League pages need real table, predicted table, qualification colors,
  form table, and weekly movers.
- Cup pages need rounds / ties, including two-legged aggregates when present.
- Team pages need overview ratings, season averages, last 5, and next game.
- Always support lookup by `sync_key` before `match_id` exists.
- Keep women's and men's clubs separate.
- Format percents only after checking whether the number is already scaled.
- Convert UTC timestamps to the user's zone for display. Card dates are ET.
- Handle empty arrays. This capture had upcoming fixtures and live games,
  but no past-games rows and a null last refresh.

---

## 17. Minimal TypeScript shapes

```ts
type Prob = number; // 0-1 or 0-100

interface TeamNames {
  team_id?: string;
  full_name?: string;
  short_name?: string;
  abbreviation?: string;
  team_logo?: string;
}

interface MatchCard {
  competition: string;
  match_id?: string | null;
  sync_key: string;
  match_date_iso: string;
  match_datetime_utc?: string;
  time_label?: string;
  home_team: string;
  away_team: string;
  home_team_id?: string;
  away_team_id?: string;
  home_team_logo?: string;
  away_team_logo?: string;
  home_score?: number | null;
  away_score?: number | null;
  status?: "pre" | "in" | "post" | string;
  clock?: string;
  predicted_result?: "H" | "D" | "A" | string;
  winner_label?: string;
  prob_home?: Prob;
  prob_draw?: Prob;
  prob_away?: Prob;
  has_prediction?: boolean;
  schedule_only?: boolean | string;
}

interface MatchDetailResponse {
  ok: boolean;
  source: string;
  game: MatchCard & Record<string, unknown>;
}

interface StartupResponse {
  ok: boolean;
  server_time_utc: string;
  today_date: string;
  poller: Record<string, unknown>;
  live_scores: { total_games: number; competitions: Record<string, { games: MatchCard[] }> };
  upcoming_today: { total_games: number; games: MatchCard[] };
}
```

When a field is missing, hide that UI block. Do not treat a missing
`match_id` as an error.
