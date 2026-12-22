# Database cleanup audit

Saved 2026-12-22. This is a findings list for the SQLite store and the code around it. Nothing in this audit has been deleted yet.

The live database is `Output/Status/bts_store.db`, managed by `shared/sqlite_store.py`. APIs prefer SQLite. JSON files are still written as backups.

## Safe cleanup candidates

These have no production caller. Tests are the only references.

| Item | Why it looks unused | Risk if removed |
|---|---|---|
| `sqlite_store.sync_upcoming_predictions_from_csvs` | Pipeline sync goes through `predictions.sync_api_shaped_predictions_to_sqlite`, not this helper. Only `tests/test_sqlite_store.py` calls it. | Low, after updating that test. |
| `sqlite_store.replace_live_score_history_snapshot` | Live poller writes through `upsert_live_score_history`. Only `tests/test_sqlite_store.py` calls the snapshot helper. The name is also misleading: it upserts and never replaces. | Low, after updating that test. |
| `sqlite_store.migrate_squad_values_from_json` | Never called. Squad JSON migration already happens inside `migrate_json_archives`. | Low. |
| `Website/features/congestion.py` | `build_team_schedule_index` and `calculate_team_rest_and_congestion` are exported and never called. No test imports them. | Low. Keep `features/recency.py`; `compute_weighted_team_form` is used by `/api` team form. |
| Duplicate index `idx_live_hist_away` | `_ensure_schema` creates the same away-team index twice, at lines 291 and 305. | None. Drop the second `CREATE INDEX`. |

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

## Recommended order

1. Remove the duplicate `idx_live_hist_away` create.
2. Delete or stop exporting the unused congestion helpers.
3. Remove the three test-only store functions, and point their tests at the functions production actually calls.
4. Leave JSON dual-write and `cleanup_canonical_team_names` in place until the JSON readers are retired on purpose.
5. Only then design the multi-sport schema.

## Not changed in this audit

No database rows, schema, or Python files were modified. The findings above are the cleanup list.
