# Sports expansion archive

Saved 2026-12-22 so the NFL and other-sport investigation can be reused for an implementation draft. This is research only. No sport other than soccer is implemented.

## Scope already reviewed

Sports considered: NFL, NBA, college football, college basketball, MLB.

Current product constraints:

- Live scores already come from ESPN's undocumented `site.api.espn.com` soccer feeds.
- Predictions assume soccer: draws, Poisson goals, 1X2, league tables.
- Training on macOS is CPU-only. `predict_match_core.py` sets `_FORCE_CPU` on Darwin and only tries CUDA elsewhere.
- The live poller checks a hot competition every 60 seconds and an idle competition about every 30 minutes. Per-game ESPN summaries are the expensive call.
- The backend memory ceiling is 60% of machine RAM, bounded between 4 GB and 24 GB. The pipeline drops to one worker when the memory budget is under 16 GB.

## Feasibility

Scores, schedules, and standings are feasible from free sources. Predictions, live clocks, and season simulations need a separate model for each sport.

Suggested order: NFL, NBA, college football (FBS first), MLB, college basketball.

College basketball is the polling risk: a January Saturday returned 145 games and a 2.6 MB scoreboard. NFL, NBA, and MLB slates are much smaller.

## Free and open sources

| Sport | Historical | Live / current | License note |
|---|---|---|---|
| NFL | nflverse schedules, play-by-play, team stats, injuries, weekly rosters | ESPN NFL scoreboard, summary, standings, injuries, roster, depth chart | nflverse data is mostly CC BY 4.0. FTN charting is CC BY-SA. ESPN is undocumented. |
| NBA | SportsDataverse season files; `nba_api` | ESPN NBA scoreboard and summary | `nba_api` is MIT, but `stats.nba.com` throttles and often blocks cloud IPs. NBA.com terms still apply. |
| College football | SportsDataverse / cfbfastR play-by-play; CollegeFootballData | ESPN `football/college-football` with `groups=80` | SportsDataverse files are CC BY 4.0. CollegeFootballData free tier is 1,000 calls/month, shared with basketball. Live scoreboard on that API is paid. Commercial use of CFBD is allowed. |
| College basketball | SportsDataverse / hoopR; CollegeBasketballData | ESPN `basketball/mens-college-basketball` with `groups=50` | Same CFBD/CBBD quota. Hundreds of Division I teams. |
| MLB | Retrosheet; Lahman / SABR | ESPN `baseball/mlb` | Retrosheet allows commercial use with a required credit line. Lahman is CC BY-SA 3.0. `statsapi.mlb.com` is reachable without a key, but MLB's notice allows only individual, non-commercial, non-bulk use. |

## Resource notes

Measured ESPN payloads, not production RAM:

| Sport | Busy slate observed | Scoreboard | One summary |
|---|---|---|---|
| NFL | 12 games on 2026-12-20; 16 games in week 15 | 210–253 KB | about 625 KB |
| NBA | 10 games on 2026-12-20 | about 230 KB | about 130 KB |
| MLB | 15 games on 2026-07-04 | about 290 KB | about 950 KB |
| College football | 47 games on 2026-12-22 | about 790 KB | about 290 KB |
| College basketball | 87 games on 2026-12-22; 145 on 2026-01-17 | 1.5–2.6 MB | about 340 KB |

Training tree models for these sports should stay on CPU and should be smaller than the soccer pipeline unless full play-by-play is kept in memory. A GPU is not required.

## NFL detail

Checked 2026-12-22.

### nflverse files downloaded

- Schedules: `https://github.com/nflverse/nfldata/raw/master/data/games.csv`. Seasons 1999–2026, 7,548 games, 46 columns including `espn`, scores, rest, quarterbacks, coaches, weather, spread, total, and moneylines. 2026 had 272 scheduled games and 224 with scores.
- Play-by-play: `play_by_play_2026.csv`, 75 MB, 224 games, 38,996 plays, 372 columns, weeks 1–15. Includes `epa`, `wp`, `wpa`, down, distance, yard line, and player names. The 1999 and 2025 release files also exist.
- Team week stats: `stats_team_week_2026.csv`, 448 rows, 138 columns, through week 15.
- Injuries: `injuries_2026.csv`, 4,865 rows, through week 15.
- Weekly rosters: `roster_weekly_2026.csv`, includes `espn_id`.

Update timing from nflverse status:

- Cleaned play-by-play and player/team stats rebuild after Thursday, Sunday, and Monday game windows.
- Raw play-by-play is usually available within about 15 minutes after a game ends.
- Thursday's play-by-play is the corrected file after NFL stat revisions.
- Schedules update every few minutes on game days.
- Injuries and rosters update daily during the season, with a second injury pass around noon ET.
- These files are postgame archives, not a live score feed.

### ESPN NFL endpoints that returned data

- `https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard`
- `...?seasontype=2&week=16` — 16 scheduled games. First game: Houston at Philadelphia, Thursday 2026-12-24 8:15 PM ET, Houston -7, total 36.5, DraftKings moneylines.
- `...?dates=20261221` — Patriots at Chiefs, final 23–20, quarter linescores present.
- `https://site.api.espn.com/apis/v2/sports/football/nfl/standings` — AFC and NFC. Buffalo 12–2, seed 1, clinched division and playoffs.
- `https://site.api.espn.com/apis/site/v2/sports/football/nfl/summary?event=401873124` — 49ers 31, Chargers 21. Includes 25 drives, play text, 8 scoring plays, 195 win-probability points, team and player box scores, injuries, and against-the-spread.
- `https://site.api.espn.com/apis/site/v2/sports/football/nfl/injuries` — 32 teams, 800 rows.
- Team roster and depth chart endpoints for Buffalo.

Week 15 scoreboard games were all final. A finished game had an empty `situation` block. Live down, distance, possession, and field position still need to be confirmed on an in-progress game.

### NFL implementation split

1. nflverse schedules and play-by-play for history, features, and corrected stats.
2. ESPN scoreboard polling for kickoff, score, quarter, and clock.
3. ESPN summary polling only while a game is live, for drives, box score, and win probability.
4. ESPN standings and injuries for league pages.
5. nflverse again the next morning for EPA, player stats, and stat corrections.

Do not poll nflverse for live scores. Do not use MLB Stats API as the live source for a public app without permission.

## Database cleanup before expansion

See `docs/DATABASE_CLEANUP_AUDIT.md`. The store is still soccer-shaped: competition, home team, away team, and a JSON payload. Cleanup of unused store helpers and the dual JSON archives should happen before new sports write into the same tables.
