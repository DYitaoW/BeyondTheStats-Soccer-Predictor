# Database cleanup audit

Saved 2026-12-22. Findings for the SQLite store and the code around it. The safe cleanup listed below was applied the same day.

The live database is `Output/Status/bts_store.db`, managed by `shared/sqlite_store.py`. APIs prefer SQLite. JSON files are still written as backups.

## Applied cleanup

These had no production caller. Tests were the only references.

| Item | What changed |
|---|---|
| `sqlite_store.sync_upcoming_predictions_from_csvs` | Removed. Production upcoming sync is `predictions.sync_api_shaped_predictions_to_sqlite`, which calls `upsert_upcoming_games`. The helpers used only by that CSV loader (`_default_upcoming_sources`, `_frame_rows_to_dicts`, `_sanitize_csv_value`) were removed with it. |
| `sqlite_store.replace_live_score_history_snapshot` | Removed. The live poller writes through `upsert_live_score_history`. The old name was misleading: it upserted and never replaced. |
| `sqlite_store.migrate_squad_values_from_json` | Removed. Squad JSON migration already happens inside `migrate_json_archives`. |
| `Website/features/congestion.py` | Removed, along with its exports. `features/recency.py` stays; `compute_weighted_team_form` is used by `/api` team form. |
| Duplicate index `idx_live_hist_away` | `_ensure_schema` now creates the away-team index once. Existing databases keep the index they already have. |

`tests/test_sqlite_store.py` now exercises `upsert_live_score_history` and `upsert_upcoming_games`, and checks that the removed helpers stay absent and that `idx_live_hist_away` is created once.

## Still used, but easy to mistake for dead code

| Item | Why it stays |
|---|---|
| `migrate_json_archives` | Called from `ensure_store` on every open, and does real work only until `json_migrated` is set. |
| `migrate_national_training_archive` | Called from `ensure_store`. |
| `cleanup_canonical_team_names` | Documented maintenance helper. Only the catalog test calls it today, but it is the repair tool for alias-split rows. Do not delete it until a replacement startup repair exists. |
| `dump_points_adjustments_json` | Called after points-adjustment writes so the JSON backup stays current. |
| `live_history_storage_key`, `squad_value_storage_key`, `points_adjustment_storage_key` | Internal helpers, not public API. They are used. |
| JSON fallbacks in `competition_rules.collect_competition_games`, `standings._load_live_score_history`, and past-game archive routes | Used when SQLite has no rows. The poller and nightly archive still dual-write `live_score_history.json` and `past_games.json`. |

## Dual-write leftovers

`sqlite_store.py` still says JSON files are dual-write backups. That is still true:

- `Website/predictions.py` appends settled rows to `past_games.json` and also upserts SQLite.
- `Website/standings.py` writes `live_score_history.json` and also upserts SQLite.
- Readers try SQLite first and fall back to those JSON files.

This is not orphaned code. It is duplicated persistence. Removing the JSON path is a later step, after confirming no reader still depends on the files and after a migration flag shows every install has already imported them.

## Schema notes for sport expansion

Current tables are soccer-oriented:

- `upcoming_games`, `past_games`, `live_score_history`
- `squad_values`
- notification and Live Activity tables
- `team_points_adjustments`
- `league_projection_history`
- `prediction_accuracy_history`

The module docstring lists only the first three tables. The other tables exist and are used.

Before NFL or another sport writes here, decide whether new rows share these tables or get sport-specific tables. The current key is competition plus home/away plus a JSON payload. That can hold an NFL game, but soccer-only readers assume draws, goal markets, and soccer competition names. A cleanup pass should not widen the schema until that choice is made.

## Remaining order

1. Leave JSON dual-write and `cleanup_canonical_team_names` in place until the JSON readers are retired on purpose.
2. Only then design the multi-sport schema.

NFL history is stored separately in `Output/NFL/nfl_store.db`. It does not add tables to `bts_store.db`.
