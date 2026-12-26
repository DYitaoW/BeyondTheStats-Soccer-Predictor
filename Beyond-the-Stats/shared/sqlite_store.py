"""SQLite append/upsert store for past games, upcoming predictions, and live history.

JSON files remain as dual-write backups for deploy compatibility; APIs and
in-process readers prefer SQLite when rows exist (auto-migrating from JSON
on first open).

SQLite never deletes rows for date-window limits. Tables:

- ``upcoming_games`` — predicted fixtures synced from upcoming CSVs
- ``past_games`` — settled prediction archive
- ``live_score_history`` — finished live games with full stats
"""
from __future__ import annotations

import csv
import json
import os
import sqlite3
import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

try:
    from shared import paths as _paths
except Exception:  # pragma: no cover - script bootstrap fallback
    _paths = None  # type: ignore

_SCHEMA_VERSION = 4
_WRITE_LOCK = threading.RLock()

_PAST_TABLE = "past_games"
_LIVE_TABLE = "live_score_history"
_UPCOMING_TABLE = "upcoming_games"
_SQUAD_VALUES_TABLE = "squad_values"
_NOTIF_SUBS_TABLE = "notification_subscriptions"
_LA_CHANNELS_TABLE = "live_activity_channels"
_LA_DEVICE_SETTINGS_TABLE = "live_activity_device_settings"
_NOTIF_HIST_TABLE = "notification_history"
_POINTS_ADJ_TABLE = "team_points_adjustments"
_LEAGUE_PROJ_HIST_TABLE = "league_projection_history"
_ACCURACY_HIST_TABLE = "prediction_accuracy_history"
_META_TABLE = "store_meta"


_TEST_DB_DIR: Optional[str] = None
_TEST_DB_LOCK = threading.Lock()


def _running_under_test_runner() -> bool:
    """True when imported by unittest / pytest rather than the backend.

    ``python -m unittest`` sets ``__main__`` to unittest's own ``__main__``;
    ``python tests/test_x.py`` runs a ``test_*.py`` script; pytest registers
    itself in ``sys.modules``.
    """
    import sys as _sys

    if "pytest" in _sys.modules or "_pytest" in _sys.modules:
        return True
    main = _sys.modules.get("__main__")
    main_file = str(getattr(main, "__file__", "") or "")
    main_spec = str(getattr(getattr(main, "__spec__", None), "name", "") or "")
    if main_spec.startswith("unittest") or main_file.replace("\\", "/").endswith("unittest/__main__.py"):
        return True
    argv0 = os.path.basename(str(_sys.argv[0] if _sys.argv else ""))
    return argv0.startswith("test_") and argv0.endswith(".py")


def _test_isolated_db_path() -> Path:
    """Per-process throwaway store used when tests forget to isolate SQLite."""
    global _TEST_DB_DIR
    with _TEST_DB_LOCK:
        if _TEST_DB_DIR is None:
            import atexit
            import shutil
            import tempfile

            _TEST_DB_DIR = tempfile.mkdtemp(prefix="bts-test-store-")
            atexit.register(shutil.rmtree, _TEST_DB_DIR, True)
    return Path(_TEST_DB_DIR) / "bts_store.db"


def _default_db_path() -> Path:
    # Test runs must never write to the production store: unisolated tests
    # previously inserted a fake "Liverpool 1-1 Everton" into past_games
    # (counted in the live Premier League table) plus fake devices and feed
    # events. Tests that need a specific DB set BTS_SQLITE_STORE_PATH or
    # patch this function; BTS_ALLOW_REAL_STORE_IN_TESTS=1 opts out.
    if _running_under_test_runner() and os.environ.get("BTS_ALLOW_REAL_STORE_IN_TESTS", "").strip() != "1":
        return _test_isolated_db_path()
    if _paths is not None:
        return Path(_paths.SQLITE_STORE_FILE)
    base = Path(__file__).resolve().parent.parent
    return base / "Output" / "Status" / "bts_store.db"


def _past_games_json() -> Path:
    if _paths is not None:
        return Path(_paths.PAST_GAMES_FILE)
    return Path(__file__).resolve().parent.parent / "Output" / "Predictions" / "shared" / "past_games.json"


def _past_games_journal() -> Path:
    if _paths is not None:
        return Path(_paths.PAST_GAMES_JOURNAL_FILE)
    return (
        Path(__file__).resolve().parent.parent
        / "Output"
        / "Predictions"
        / "shared"
        / "past_games_journal.jsonl"
    )


def _live_history_json() -> Path:
    if _paths is not None:
        return Path(_paths.LIVE_SCORE_HISTORY_FILE)
    return Path(__file__).resolve().parent.parent / "Output" / "Status" / "live_score_history.json"


def _national_raw_matches_csv() -> Path:
    if _paths is not None:
        return Path(_paths.DATA_NATIONAL_DIR) / "national_team_recent_matches_raw.csv"
    return (
        Path(__file__).resolve().parent.parent
        / "Data"
        / "National_Team_Data"
        / "national_team_recent_matches_raw.csv"
    )


def _mls_squad_values_json() -> Path:
    if _paths is not None:
        return Path(_paths.MLS_DATA_DIR) / "Team_Data" / "mls_squad_values.json"
    return (
        Path(__file__).resolve().parent.parent
        / "pipelines"
        / "mls"
        / "Data"
        / "Team_Data"
        / "mls_squad_values.json"
    )


def _points_adjustments_json() -> Path:
    if _paths is not None and hasattr(_paths, "POINTS_ADJUSTMENTS_FILE"):
        return Path(_paths.POINTS_ADJUSTMENTS_FILE)
    return (
        Path(__file__).resolve().parent.parent
        / "Data"
        / "team_points_adjustments.json"
    )


def _db_path() -> Path:
    """Return the on-disk SQLite path (never ``:memory:`` / RAM-only)."""
    override = os.environ.get("BTS_SQLITE_STORE_PATH", "").strip()
    raw = override if override else str(_default_db_path())
    lowered = raw.strip().lower()
    if (
        not raw
        or lowered in {":memory:", "file::memory:"}
        or lowered.startswith("file:mem")
        or "mode=memory" in lowered
    ):
        raise ValueError(
            f"BTS SQLite store must be an on-disk file path, not in-memory ({raw!r})"
        )
    path = Path(raw).expanduser()
    path = path.resolve() if path.is_absolute() else (Path.cwd() / path).resolve()
    return path


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _connect(db_path: Optional[Path] = None) -> sqlite3.Connection:
    """Open a durable on-disk SQLite connection (WAL + full sync)."""
    path = Path(db_path) if db_path is not None else _db_path()
    if str(path) == ":memory:":
        raise ValueError("refusing to open in-memory SQLite store")
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30, isolation_level=None, uri=False)
    conn.row_factory = sqlite3.Row
    mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()
    if mode and str(mode[0]).lower() == "memory":
        conn.execute("PRAGMA journal_mode=DELETE")
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA temp_store=FILE")
    return conn


def _durable_commit(conn: sqlite3.Connection) -> None:
    """Commit and push WAL frames to the main ``.db`` file on disk."""
    conn.execute("COMMIT")
    try:
        conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
    except sqlite3.Error:
        pass


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {_META_TABLE} (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """
    )
    conn.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {_PAST_TABLE} (
            storage_key TEXT PRIMARY KEY,
            match_date_iso TEXT,
            competition TEXT,
            home_team TEXT,
            away_team TEXT,
            prediction_key TEXT,
            payload_json TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        f"""
        CREATE INDEX IF NOT EXISTS idx_past_games_date
        ON {_PAST_TABLE}(match_date_iso)
        """
    )
    conn.execute(
        f"""
        CREATE INDEX IF NOT EXISTS idx_past_games_comp
        ON {_PAST_TABLE}(competition)
        """
    )
    conn.execute(
        f"""
        CREATE INDEX IF NOT EXISTS idx_past_games_home
        ON {_PAST_TABLE}(home_team)
        """
    )
    conn.execute(
        f"""
        CREATE INDEX IF NOT EXISTS idx_past_games_away
        ON {_PAST_TABLE}(away_team)
        """
    )
    conn.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {_LIVE_TABLE} (
            storage_key TEXT PRIMARY KEY,
            match_id TEXT,
            kickoff_utc TEXT,
            competition TEXT,
            home_team TEXT,
            away_team TEXT,
            game_date TEXT,
            payload_json TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        f"""
        CREATE INDEX IF NOT EXISTS idx_live_hist_kickoff
        ON {_LIVE_TABLE}(kickoff_utc)
        """
    )
    conn.execute(
        f"""
        CREATE INDEX IF NOT EXISTS idx_live_hist_comp
        ON {_LIVE_TABLE}(competition)
        """
    )
    conn.execute(
        f"""
        CREATE INDEX IF NOT EXISTS idx_live_hist_date
        ON {_LIVE_TABLE}(game_date)
        """
    )
    conn.execute(
        f"""
        CREATE INDEX IF NOT EXISTS idx_live_hist_home
        ON {_LIVE_TABLE}(home_team)
        """
    )
    conn.execute(
        f"""
        CREATE INDEX IF NOT EXISTS idx_live_hist_away
        ON {_LIVE_TABLE}(away_team)
        """
    )
    conn.execute(
        f"""
        CREATE INDEX IF NOT EXISTS idx_live_hist_match_id
        ON {_LIVE_TABLE}(match_id)
        """
    )
    conn.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {_UPCOMING_TABLE} (
            storage_key TEXT PRIMARY KEY,
            match_date_iso TEXT,
            competition TEXT,
            home_team TEXT,
            away_team TEXT,
            prediction_key TEXT,
            source TEXT,
            status TEXT,
            payload_json TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        f"""
        CREATE INDEX IF NOT EXISTS idx_upcoming_date
        ON {_UPCOMING_TABLE}(match_date_iso)
        """
    )
    conn.execute(
        f"""
        CREATE INDEX IF NOT EXISTS idx_upcoming_comp
        ON {_UPCOMING_TABLE}(competition)
        """
    )
    conn.execute(
        f"""
        CREATE INDEX IF NOT EXISTS idx_upcoming_status
        ON {_UPCOMING_TABLE}(status)
        """
    )
    conn.execute(
        f"""
        CREATE INDEX IF NOT EXISTS idx_upcoming_home
        ON {_UPCOMING_TABLE}(home_team)
        """
    )
    conn.execute(
        f"""
        CREATE INDEX IF NOT EXISTS idx_upcoming_away
        ON {_UPCOMING_TABLE}(away_team)
        """
    )
    conn.execute(
        f"""
        CREATE INDEX IF NOT EXISTS idx_upcoming_sync_key
        ON {_UPCOMING_TABLE}(json_extract(payload_json, '$.sync_key'))
        """
    )
    conn.execute(
        f"""
        CREATE INDEX IF NOT EXISTS idx_past_sync_key
        ON {_PAST_TABLE}(json_extract(payload_json, '$.sync_key'))
        """
    )
    conn.execute(
        f"""
        CREATE INDEX IF NOT EXISTS idx_live_hist_sync_key
        ON {_LIVE_TABLE}(json_extract(payload_json, '$.sync_key'))
        """
    )
    conn.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {_SQUAD_VALUES_TABLE} (
            storage_key TEXT PRIMARY KEY,
            team_name TEXT NOT NULL,
            competition TEXT NOT NULL,
            squad_value_eur_m REAL NOT NULL,
            team_id TEXT,
            source_url TEXT,
            source TEXT,
            payload_json TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        f"""
        CREATE INDEX IF NOT EXISTS idx_squad_values_comp
        ON {_SQUAD_VALUES_TABLE}(competition)
        """
    )
    conn.execute(
        f"""
        CREATE INDEX IF NOT EXISTS idx_squad_values_team
        ON {_SQUAD_VALUES_TABLE}(team_name)
        """
    )
    conn.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {_NOTIF_SUBS_TABLE} (
            token TEXT NOT NULL,
            sub_type TEXT NOT NULL,
            sub_target TEXT NOT NULL,
            competition TEXT,
            events TEXT,
            created_at TEXT NOT NULL,
            device_token TEXT,
            sync_key TEXT,
            environment TEXT,
            team_id TEXT,
            PRIMARY KEY (token, sub_type, sub_target)
        )
        """
    )
    try:
        cols = {row[1] for row in conn.execute(f"PRAGMA table_info({_NOTIF_SUBS_TABLE})").fetchall()}
        if cols and "events" not in cols:
            conn.execute(f"ALTER TABLE {_NOTIF_SUBS_TABLE} ADD COLUMN events TEXT")
        # device_token: owning device of a Live Activity / push-to-start token
        # sync_key:     canonical fixture key a Live Activity was registered with
        # environment:  "sandbox" | "production" APNs environment of the token
        # team_id:      resolved team identity for team follows (alias-safe matching)
        for col in ("device_token", "sync_key", "environment", "team_id"):
            if cols and col not in cols:
                conn.execute(f"ALTER TABLE {_NOTIF_SUBS_TABLE} ADD COLUMN {col} TEXT")
    except Exception:
        pass
    conn.execute(
        f"""
        CREATE INDEX IF NOT EXISTS idx_notif_subs_target
        ON {_NOTIF_SUBS_TABLE}(sub_type, sub_target)
        """
    )
    # ActivityKit broadcast channels (iOS 18+): one APNs channel per match and
    # APNs environment. Channels can't be shared across sandbox/production.
    conn.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {_LA_CHANNELS_TABLE} (
            match_key TEXT NOT NULL,
            environment TEXT NOT NULL,
            channel_id TEXT NOT NULL,
            match_id TEXT,
            sync_key TEXT,
            competition TEXT,
            created_at TEXT NOT NULL,
            ended_at TEXT,
            PRIMARY KEY (match_key, environment)
        )
        """
    )
    # Per-device Live Activity capabilities/settings reported by the app.
    conn.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {_LA_DEVICE_SETTINGS_TABLE} (
            device_token TEXT PRIMARY KEY,
            frequent_updates INTEGER,
            activities_enabled INTEGER,
            supports_broadcast INTEGER,
            ios_version TEXT,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        f"""
        CREATE INDEX IF NOT EXISTS idx_notif_subs_token
        ON {_NOTIF_SUBS_TABLE}(token)
        """
    )

    conn.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {_NOTIF_HIST_TABLE} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            body TEXT NOT NULL,
            notif_type TEXT NOT NULL,
            match_id TEXT,
            sync_key TEXT,
            competition TEXT,
            home_team TEXT,
            away_team TEXT,
            home_score TEXT,
            away_score TEXT,
            created_at TEXT NOT NULL,
            prob_home REAL,
            prob_draw REAL,
            prob_away REAL
        )
        """
    )
    try:
        cur = conn.execute(f"PRAGMA table_info({_NOTIF_HIST_TABLE})")
        hist_cols = {row[1] for row in cur.fetchall()}
        for col in ("prob_home", "prob_draw", "prob_away"):
            if hist_cols and col not in hist_cols:
                conn.execute(f"ALTER TABLE {_NOTIF_HIST_TABLE} ADD COLUMN {col} REAL")
    except Exception:
        pass
    conn.execute(
        f"""
        CREATE INDEX IF NOT EXISTS idx_notif_hist_created
        ON {_NOTIF_HIST_TABLE}(created_at DESC)
        """
    )
    conn.execute(
        f"""
        CREATE INDEX IF NOT EXISTS idx_notif_hist_match
        ON {_NOTIF_HIST_TABLE}(match_id)
        """
    )
    conn.execute(
        f"""
        CREATE INDEX IF NOT EXISTS idx_notif_hist_sync
        ON {_NOTIF_HIST_TABLE}(sync_key)
        """
    )

    conn.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {_POINTS_ADJ_TABLE} (
            storage_key TEXT PRIMARY KEY,
            competition TEXT NOT NULL,
            team TEXT NOT NULL,
            deduction_points INTEGER NOT NULL DEFAULT 0,
            baseline_points INTEGER NOT NULL DEFAULT 0,
            override_pts INTEGER,
            baseline_p INTEGER NOT NULL DEFAULT 0,
            baseline_w INTEGER NOT NULL DEFAULT 0,
            baseline_d INTEGER NOT NULL DEFAULT 0,
            baseline_l INTEGER NOT NULL DEFAULT 0,
            baseline_gf INTEGER NOT NULL DEFAULT 0,
            baseline_ga INTEGER NOT NULL DEFAULT 0,
            deduction_reason TEXT DEFAULT '',
            notes TEXT DEFAULT '',
            updated_at TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        f"""
        CREATE INDEX IF NOT EXISTS idx_pts_adj_comp
        ON {_POINTS_ADJ_TABLE}(competition)
        """
    )
    conn.execute(
        f"""
        CREATE INDEX IF NOT EXISTS idx_pts_adj_team
        ON {_POINTS_ADJ_TABLE}(team)
        """
    )

    conn.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {_LEAGUE_PROJ_HIST_TABLE} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            competition TEXT NOT NULL,
            season TEXT NOT NULL,
            snapshot_date TEXT NOT NULL,
            snapshot_type TEXT NOT NULL DEFAULT 'refresh',
            matchweek INTEGER,
            winner_odds_json TEXT NOT NULL DEFAULT '[]',
            table_snapshot_json TEXT NOT NULL DEFAULT '[]',
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        f"""
        CREATE INDEX IF NOT EXISTS idx_proj_hist_comp_date
        ON {_LEAGUE_PROJ_HIST_TABLE}(competition, snapshot_date DESC)
        """
    )
    conn.execute(
        f"""
        CREATE INDEX IF NOT EXISTS idx_proj_hist_comp_mw
        ON {_LEAGUE_PROJ_HIST_TABLE}(competition, season, matchweek)
        """
    )
    # Daily prediction-accuracy snapshots (Website/accuracy_metrics.py):
    # one row per (snapshot_date, competition, window); competition "ALL" =
    # every settled prediction in the window.
    conn.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {_ACCURACY_HIST_TABLE} (
            snapshot_date TEXT NOT NULL,
            competition TEXT NOT NULL,
            window TEXT NOT NULL,
            n INTEGER NOT NULL,
            hit_rate REAL,
            brier REAL,
            log_loss REAL,
            rps REAL,
            draw_pred REAL,
            draw_actual REAL,
            metrics_json TEXT NOT NULL DEFAULT '{{}}',
            created_at TEXT NOT NULL,
            PRIMARY KEY (snapshot_date, competition, window)
        )
        """
    )
    conn.execute(
        f"""
        CREATE INDEX IF NOT EXISTS idx_acc_hist_comp_date
        ON {_ACCURACY_HIST_TABLE}(competition, window, snapshot_date DESC)
        """
    )

    conn.execute(
        f"""
        INSERT OR REPLACE INTO {_META_TABLE}(key, value)
        VALUES ('schema_version', ?)
        """,
        (str(_SCHEMA_VERSION),),
    )


def _json_dumps(row: dict) -> str:
    return json.dumps(row, ensure_ascii=False, default=str, separators=(",", ":"))


def _json_loads(raw: str | None) -> Optional[dict]:
    if not raw:
        return None
    try:
        payload = json.loads(raw)
    except Exception:
        return None
    return payload if isinstance(payload, dict) else None


def _resolve_canonical_team(team: str, comp: str = "") -> str:
    raw = str(team or "").strip()
    if not raw:
        return ""
    try:
        import sys as _sys, os as _os
        _website_dir = _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), "Website")
        if _website_dir not in _sys.path:
            _sys.path.insert(0, _website_dir)
        from competition_rules import canonical_team_name
        c = canonical_team_name(raw, comp)
        if c:
            return c
    except Exception:
        pass
    return raw


_NULLISH_KEYS = {"nan", "none", "null", "nat", "<na>"}


def _clean_prediction_key(value: Any) -> str:
    """prediction_key as text, or "" for missing / pandas-NaN values.

    CSV rows without a key arrive as float NaN, which ``str()`` turned into
    "nan" — every such row then shared the storage key ``prediction:nan`` and
    overwrote the previous one.
    """
    text = str(value if value is not None else "").strip()
    return "" if text.lower() in _NULLISH_KEYS else text


def past_game_storage_key(row: dict) -> str:
    """Stable dedupe key for past-games rows (prediction_key preferred)."""
    prediction_key = _clean_prediction_key(row.get("prediction_key"))
    if prediction_key:
        return f"prediction:{prediction_key}"
    date_iso = _row_date_iso(row)
    competition = str(row.get("competition", "") or "").strip()
    home = str(row.get("canonical_home_team") or row.get("home_team", "") or "").strip()
    away = str(row.get("canonical_away_team") or row.get("away_team", "") or "").strip()
    c_home = _resolve_canonical_team(home, competition) or home
    c_away = _resolve_canonical_team(away, competition) or away
    if date_iso and c_home and c_away:
        return f"fixture:{date_iso}|{competition.lower()}|{c_home.lower()}|{c_away.lower()}"
    return ""


def live_history_storage_key(row: dict) -> str:
    """Stable dedupe key for live-score history rows (match_id preferred)."""
    match_id = str(row.get("match_id", "") or "").strip()
    if match_id:
        return f"id:{match_id}"
    game_date = _row_date_iso(row)
    competition = str(row.get("competition", "") or "").strip()
    home = str(row.get("canonical_home_team") or row.get("home_team", "") or "").strip()
    away = str(row.get("canonical_away_team") or row.get("away_team", "") or "").strip()
    c_home = _resolve_canonical_team(home, competition) or home
    c_away = _resolve_canonical_team(away, competition) or away
    if game_date and c_home and c_away:
        return f"fixture:{game_date}|{competition.lower()}|{c_home.lower()}|{c_away.lower()}"
    return ""


def squad_value_storage_key(team_name: str, competition: str = "") -> str:
    """Stable dedupe key for squad value rows."""
    comp = str(competition or "").strip().lower()
    team = str(team_name or "").strip().lower()
    return f"{comp}:{team}"


def _row_date_iso(row: dict) -> str:
    for field in (
        "match_date_iso",
        "match_date",
        "game_date",
        "scoreboard_date",
        "kickoff_utc",
        "kickoff_et",
        "match_datetime_utc",
        "completed_at",
    ):
        raw = str(row.get(field, "") or "").strip()
        if not raw:
            continue
        if len(raw) >= 10 and raw[4] == "-" and raw[7] == "-":
            return raw[:10]
        if len(raw) == 8 and raw.isdigit():
            return f"{raw[:4]}-{raw[4:6]}-{raw[6:8]}"
    return ""


def _open_ready(db_path: Optional[Path] = None) -> sqlite3.Connection:
    conn = _connect(db_path)
    _ensure_schema(conn)
    return conn


def migrate_json_archives(db_path: Optional[Path] = None, *, force: bool = False) -> dict:
    """One-time (or forced) import of existing JSON archives into SQLite."""
    with _WRITE_LOCK:
        conn = _open_ready(db_path)
        try:
            flag = conn.execute(
                f"SELECT value FROM {_META_TABLE} WHERE key = ?",
                ("json_migrated",),
            ).fetchone()
            squad_flag = conn.execute(
                f"SELECT value FROM {_META_TABLE} WHERE key = ?",
                ("squad_values_migrated",),
            ).fetchone()
            pts_flag = conn.execute(
                f"SELECT value FROM {_META_TABLE} WHERE key = ?",
                ("points_adjustments_migrated",),
            ).fetchone()

            past_count = 0
            live_count = 0
            squad_count = 0
            pts_count = 0
            did_work = False

            if not flag or flag["value"] != "1" or force:
                did_work = True
                past_file = _past_games_json()
                if past_file.is_file():
                    try:
                        payload = json.loads(past_file.read_text(encoding="utf-8-sig"))
                        if isinstance(payload, list):
                            past_count = _upsert_past_games_conn(
                                conn, [r for r in payload if isinstance(r, dict)]
                            )["upserted"]
                    except Exception as exc:
                        print(f"[sqlite-store] past_games.json migrate skipped: {exc}")

                live_file = _live_history_json()
                if live_file.is_file():
                    try:
                        payload = json.loads(live_file.read_text(encoding="utf-8"))
                        if isinstance(payload, list):
                            live_count = _upsert_live_history_conn(
                                conn, [r for r in payload if isinstance(r, dict)]
                            )["upserted"]
                    except Exception as exc:
                        print(f"[sqlite-store] live_score_history.json migrate skipped: {exc}")

                journal = _past_games_journal()
                if journal.is_file():
                    try:
                        journal_rows = []
                        with journal.open("r", encoding="utf-8") as fh:
                            for line in fh:
                                line = line.strip()
                                if not line:
                                    continue
                                try:
                                    row = json.loads(line)
                                except Exception:
                                    continue
                                if isinstance(row, dict):
                                    journal_rows.append(row)
                        if journal_rows:
                            past_count += _upsert_past_games_conn(conn, journal_rows)["upserted"]
                    except Exception as exc:
                        print(f"[sqlite-store] past_games journal migrate skipped: {exc}")

                conn.execute(
                    f"INSERT OR REPLACE INTO {_META_TABLE}(key, value) VALUES (?, ?)",
                    ("json_migrated", "1"),
                )

            if not squad_flag or squad_flag["value"] != "1" or force:
                squad_file = _mls_squad_values_json()
                if squad_file.is_file():
                    try:
                        payload = json.loads(squad_file.read_text(encoding="utf-8"))
                        teams_data = payload.get("teams", {}) if isinstance(payload, dict) else {}
                        if teams_data:
                            squad_count = _upsert_squad_values_conn(
                                conn, teams_data, competition="United States/MLS"
                            )["upserted"]
                            did_work = True
                    except Exception as exc:
                        print(f"[sqlite-store] mls_squad_values.json migrate skipped: {exc}")
                conn.execute(
                    f"INSERT OR REPLACE INTO {_META_TABLE}(key, value) VALUES (?, ?)",
                    ("squad_values_migrated", "1"),
                )

            if not pts_flag or pts_flag["value"] != "1" or force:
                pts_file = _points_adjustments_json()
                if pts_file.is_file():
                    try:
                        pts_payload = json.loads(pts_file.read_text(encoding="utf-8"))
                        if isinstance(pts_payload, list):
                            for r in pts_payload:
                                if isinstance(r, dict) and r.get("competition") and r.get("team"):
                                    _save_points_adjustment_conn(
                                        conn,
                                        competition=r["competition"],
                                        team=r["team"],
                                        deduction_points=r.get("deduction_points", 0),
                                        baseline_points=r.get("baseline_points", 0),
                                        override_pts=r.get("override_pts"),
                                        baseline_p=r.get("baseline_p", 0),
                                        baseline_w=r.get("baseline_w", 0),
                                        baseline_d=r.get("baseline_d", 0),
                                        baseline_l=r.get("baseline_l", 0),
                                        baseline_gf=r.get("baseline_gf", 0),
                                        baseline_ga=r.get("baseline_ga", 0),
                                        deduction_reason=r.get("deduction_reason", ""),
                                        notes=r.get("notes", ""),
                                    )
                                    pts_count += 1
                                    did_work = True
                    except Exception as exc:
                        print(f"[sqlite-store] team_points_adjustments.json migrate skipped: {exc}")
                conn.execute(
                    f"INSERT OR REPLACE INTO {_META_TABLE}(key, value) VALUES (?, ?)",
                    ("points_adjustments_migrated", "1"),
                )

            if not did_work:
                return {
                    "past_games": 0,
                    "live_score_history": 0,
                    "squad_values": 0,
                    "skipped": True,
                }

            try:
                conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
            except sqlite3.Error:
                pass
            return {
                "past_games": past_count,
                "live_score_history": live_count,
                "squad_values": squad_count,
                "skipped": False,
            }
        finally:
            conn.close()


def _national_row_from_csv(raw: dict) -> Optional[dict]:
    """Normalize one national training CSV row into a past_games payload."""
    if not isinstance(raw, dict):
        return None
    row = {str(key): (value.strip() if isinstance(value, str) else value) for key, value in raw.items()}
    home = str(row.get("home_team") or "").strip()
    away = str(row.get("away_team") or "").strip()
    if not home or not away:
        return None
    competition = str(row.get("competition") or "").strip()
    match_date = str(row.get("match_date") or row.get("match_datetime_utc") or "").strip()
    date_iso = ""
    if len(match_date) >= 10 and match_date[4] == "-" and match_date[7] == "-":
        date_iso = match_date[:10]
    pair = sorted([home.lower(), away.lower()])
    prediction_key = f"{date_iso or match_date[:10]}|{competition}|{pair[0]}|{pair[1]}"
    payload = dict(row)
    payload["home_team"] = home
    payload["away_team"] = away
    payload["competition"] = competition
    payload["prediction_key"] = prediction_key
    payload["archive_source"] = "national_training"
    if date_iso:
        payload["match_date_iso"] = date_iso
        payload["match_date"] = date_iso
    for src, dest in (
        ("FTHG", "actual_home_goals"),
        ("FTAG", "actual_away_goals"),
        ("FTR", "actual_result"),
    ):
        if payload.get(src) not in (None, "") and payload.get(dest) in (None, ""):
            payload[dest] = payload.get(src)
    return payload


def migrate_national_training_archive(db_path: Optional[Path] = None, *, force: bool = False) -> dict:
    """One-time (or forced) import of national_team_recent_matches_raw.csv into past_games."""
    with _WRITE_LOCK:
        conn = _open_ready(db_path)
        try:
            flag = conn.execute(
                f"SELECT value FROM {_META_TABLE} WHERE key = ?",
                ("national_training_migrated",),
            ).fetchone()
            if flag and flag["value"] == "1" and not force:
                return {"past_games": 0, "skipped": True}

            csv_path = _national_raw_matches_csv()
            upserted = 0
            if csv_path.is_file():
                try:
                    with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
                        reader = csv.DictReader(handle)
                        rows = []
                        for raw in reader:
                            payload = _national_row_from_csv(raw)
                            if payload:
                                rows.append(payload)
                        if rows:
                            upserted = _upsert_past_games_conn(conn, rows)["upserted"]
                except Exception as exc:
                    print(f"[sqlite-store] national training CSV migrate skipped: {exc}")

            conn.execute(
                f"INSERT OR REPLACE INTO {_META_TABLE}(key, value) VALUES (?, ?)",
                ("national_training_migrated", "1"),
            )
            try:
                conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
            except sqlite3.Error:
                pass
            return {"past_games": upserted, "skipped": False, "source": str(csv_path)}
        finally:
            conn.close()


def ensure_store(db_path: Optional[Path] = None) -> Path:
    """Ensure on-disk DB exists, schema is ready, and archives have been migrated once."""
    path = Path(db_path) if db_path is not None else _db_path()
    if str(path) == ":memory:":
        raise ValueError("refusing to use in-memory SQLite store")
    with _WRITE_LOCK:
        conn = _open_ready(path)
        conn.close()
    try:
        migrate_json_archives(path)
    except Exception as exc:
        print(f"[sqlite-store] migrate skipped: {exc}")
    try:
        migrate_national_training_archive(path)
    except Exception as exc:
        print(f"[sqlite-store] national training migrate skipped: {exc}")
    return path


# Pre-match prediction fields carried onto a settled row that arrives without
# them (UEFA / Leagues Cup results come from an ESPN backfill with no odds).
_PAST_PREDICTION_FIELDS = (
    "prob_home", "prob_draw", "prob_away", "prob_home_text", "prob_draw_text", "prob_away_text",
    "predicted_result", "probability_reasoning", "prediction_quality", "winner_label",
    "pred_home_goals", "pred_away_goals", "pred_home_shots", "pred_away_shots",
    "pred_home_sot", "pred_away_sot", "correct_score_dist", "double_chance",
    "total_goals_dist", "first_to_score", "clean_sheet", "odds_home", "odds_draw", "odds_away",
)


def _row_has_prediction(row: dict) -> bool:
    """True when a row carries real H/D/A probabilities."""
    if not isinstance(row, dict):
        return False
    if row.get("has_prediction") in (False, 0, "0", "false", "False"):
        return False
    if str(row.get("schedule_only") or "").strip().lower() in {"1", "true"}:
        return False
    total = 0.0
    for k in ("prob_home", "prob_draw", "prob_away"):
        try:
            v = float(row.get(k))
        except (TypeError, ValueError):
            return False
        if v != v or v < 0:  # NaN / negative
            return False
        total += v
    return total > 0


def _graded_result(row: dict) -> str:
    try:
        h, a = int(float(row.get("actual_home_goals"))), int(float(row.get("actual_away_goals")))
        return "H" if h > a else ("A" if a > h else "D")
    except (TypeError, ValueError):
        res = str(row.get("actual_result") or "").strip().upper()
        return res if res in {"H", "D", "A"} else ""


def _carry_prediction(row: dict, source: dict, *, snapshot: bool) -> dict:
    """Copy pre-match prediction fields from ``source`` onto a settled ``row``."""
    out = dict(row)
    for k in _PAST_PREDICTION_FIELDS:
        v = source.get(k)
        if v not in (None, "", [], {}) and out.get(k) in (None, "", [], {}):
            out[k] = v
    # Not prediction_key: it is part of the storage key, and a re-upsert would fork the row.
    for k in ("match_datetime_utc", "match_datetime_et", "match_id"):
        if out.get(k) in (None, "") and source.get(k) not in (None, ""):
            out[k] = source[k]
    out["has_prediction"] = True
    out["schedule_only"] = "0"
    if snapshot and not isinstance(out.get("prematch_prediction"), dict):
        out["prematch_prediction"] = dict(source)
    elif not snapshot and isinstance(source.get("prematch_prediction"), dict):
        out.setdefault("prematch_prediction", source["prematch_prediction"])
    if not out.get("predicted_result"):
        probs = {k: float(out[f"prob_{n}"]) for k, n in (("H", "home"), ("D", "draw"), ("A", "away"))}
        out["predicted_result"] = max(probs, key=probs.get)
    result = _graded_result(out)
    if result:
        out["is_correct"] = "1" if str(out.get("predicted_result")).strip().upper() == result else "0"
    return out


def _find_upcoming_prediction(conn: sqlite3.Connection, row: dict, cache: dict) -> Optional[dict]:
    """The stored pre-match prediction (``upcoming_games``) for a settled fixture.

    Same date and competition (so men's and women's sides never cross), then
    the ESPN ``match_id`` or the canonical home/away pair.
    """
    date_iso = _row_date_iso(row)
    comp = str(row.get("competition") or "").strip()
    if not date_iso or not comp:
        return None
    ck = (date_iso, comp)
    if ck not in cache:
        found = []
        try:
            for r in conn.execute(
                f"SELECT payload_json FROM {_UPCOMING_TABLE} WHERE match_date_iso = ? AND competition = ?",
                (date_iso, comp),
            ):
                p = _json_loads(r["payload_json"])
                if isinstance(p, dict) and _row_has_prediction(p) and not _graded_result(p):
                    found.append(p)
        except Exception:
            found = []
        cache[ck] = found
    candidates = cache[ck]
    if not candidates:
        return None
    mid = str(row.get("match_id") or "").strip()

    def canon(team) -> str:
        t = str(team or "").strip()
        return (_resolve_canonical_team(t, comp) or t).lower()

    pair = (canon(row.get("home_team")), canon(row.get("away_team")))
    hits = []
    for p in candidates:
        pmid = str(p.get("match_id") or "").strip()
        if mid and pmid and mid == pmid:
            hits.append(p)
            continue
        ph = canon(p.get("canonical_home_team") or p.get("home_team"))
        pa = canon(p.get("canonical_away_team") or p.get("away_team"))
        if (ph, pa) == pair:
            hits.append(p)
    if not hits:
        return None
    # Prefer the API-shaped row (ESPN id, text probabilities) over the bare CSV copy.
    return max(hits, key=lambda p: (bool(str(p.get("match_id") or "").strip()), bool(p.get("prob_home_text"))))


def _attach_missing_prediction(conn: sqlite3.Connection, key: str, row: dict, cache: dict) -> dict:
    """Keep / attach the pre-match prediction of a settled row that has none.

    A result-only write (cup ESPN backfill) used to replace the stored payload
    and leave UEFA / Leagues Cup results without the model's odds.
    """
    if _row_has_prediction(row) or not _graded_result(row):
        return row
    if str(row.get("schedule_only") or "").strip().lower() in {"1", "true"}:
        return row
    try:
        prior_row = conn.execute(
            f"SELECT payload_json FROM {_PAST_TABLE} WHERE storage_key = ?", (key,)
        ).fetchone()
    except Exception:
        prior_row = None
    prior = _json_loads(prior_row["payload_json"]) if prior_row else None
    if isinstance(prior, dict) and _row_has_prediction(prior):
        return _carry_prediction(row, prior, snapshot=False)
    pred = _find_upcoming_prediction(conn, row, cache)
    if pred:
        return _carry_prediction(row, pred, snapshot=True)
    return row


def _upsert_past_games_conn(conn: sqlite3.Connection, rows: Iterable[dict]) -> dict:
    upserted = 0
    skipped = 0
    now = _utc_now()
    prediction_cache: dict = {}
    for row in rows:
        if not isinstance(row, dict):
            skipped += 1
            continue
        key = past_game_storage_key(row)
        if not key:
            skipped += 1
            continue
        row = _attach_missing_prediction(conn, key, row, prediction_cache)
        date_iso = _row_date_iso(row) or None
        if date_iso and not row.get("match_date_iso"):
            row = dict(row)
            row["match_date_iso"] = date_iso
        conn.execute(
            f"""
            INSERT INTO {_PAST_TABLE}(
                storage_key, match_date_iso, competition, home_team, away_team,
                prediction_key, payload_json, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(storage_key) DO UPDATE SET
                match_date_iso = excluded.match_date_iso,
                competition = excluded.competition,
                home_team = excluded.home_team,
                away_team = excluded.away_team,
                prediction_key = excluded.prediction_key,
                payload_json = excluded.payload_json,
                updated_at = excluded.updated_at
            """,
            (
                key,
                date_iso,
                str(row.get("competition", "") or "").strip() or None,
                str(row.get("home_team", "") or "").strip() or None,
                str(row.get("away_team", "") or "").strip() or None,
                _clean_prediction_key(row.get("prediction_key")) or None,
                _json_dumps(row),
                now,
            ),
        )
        upserted += 1
    return {"upserted": upserted, "skipped": skipped}


def backfill_past_game_predictions(from_date: str = "", db_path: Optional[Path] = None) -> dict:
    """Attach stored pre-match predictions to settled rows that have none.

    Re-upserts ``past_games`` rows without probabilities through
    ``_attach_missing_prediction`` (``upcoming_games`` keeps predictions for
    35 days, so older results stay without odds).
    """
    rows = [r for r in load_past_games(from_date=from_date, db_path=db_path)
            if not _row_has_prediction(r) and _graded_result(r)]
    before = len(rows)
    if not rows:
        return {"checked": 0, "attached": 0}
    upsert_past_games(rows, db_path=db_path)
    after = [r for r in load_past_games(from_date=from_date, db_path=db_path)
             if not _row_has_prediction(r) and _graded_result(r)]
    return {"checked": before, "attached": before - len(after)}


def upsert_past_games(rows: Iterable[dict], db_path: Optional[Path] = None) -> dict:
    """Append/update past-games rows. Safe under concurrent writers."""
    rows = list(rows or [])
    if not rows:
        return {"upserted": 0, "skipped": 0}
    with _WRITE_LOCK:
        conn = _open_ready(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            result = _upsert_past_games_conn(conn, rows)
            _durable_commit(conn)
            return result
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


def _deep_merge_payload(prior: dict, incoming: dict) -> dict:
    """Merge live-score payloads without dropping richer nested fields."""
    out = dict(prior or {})
    for key, value in (incoming or {}).items():
        if value in (None, ""):
            continue
        existing = out.get(key)
        if isinstance(value, dict) and isinstance(existing, dict):
            out[key] = _deep_merge_payload(existing, value)
        elif isinstance(value, list):
            # Prefer non-empty newer lists (key_events, lineups lists, etc.).
            if value:
                out[key] = value
            elif existing in (None, [], ""):
                out[key] = value
        else:
            out[key] = value
    return out


def _upsert_live_history_conn(conn: sqlite3.Connection, rows: Iterable[dict]) -> dict:
    upserted = 0
    skipped = 0
    now = _utc_now()
    for row in rows:
        if not isinstance(row, dict):
            skipped += 1
            continue
        key = live_history_storage_key(row)
        if not key:
            # Keep keyless rows under a synthetic key so they are not dropped.
            key = f"keyless:{now}:{upserted + skipped}:{id(row)}"
        existing = conn.execute(
            f"SELECT payload_json FROM {_LIVE_TABLE} WHERE storage_key = ?",
            (key,),
        ).fetchone()
        if existing:
            prior = _json_loads(existing["payload_json"]) or {}
            row = _deep_merge_payload(prior, row)
        game_date = _row_date_iso(row) or None
        conn.execute(
            f"""
            INSERT INTO {_LIVE_TABLE}(
                storage_key, match_id, kickoff_utc, competition, home_team,
                away_team, game_date, payload_json, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(storage_key) DO UPDATE SET
                match_id = excluded.match_id,
                kickoff_utc = COALESCE(excluded.kickoff_utc, {_LIVE_TABLE}.kickoff_utc),
                competition = COALESCE(excluded.competition, {_LIVE_TABLE}.competition),
                home_team = COALESCE(excluded.home_team, {_LIVE_TABLE}.home_team),
                away_team = COALESCE(excluded.away_team, {_LIVE_TABLE}.away_team),
                game_date = COALESCE(excluded.game_date, {_LIVE_TABLE}.game_date),
                payload_json = excluded.payload_json,
                updated_at = excluded.updated_at
            """,
            (
                key,
                str(row.get("match_id", "") or "").strip() or None,
                str(row.get("kickoff_utc", "") or row.get("match_datetime_utc", "") or "").strip()
                or None,
                str(row.get("competition", "") or "").strip() or None,
                str(row.get("home_team", "") or "").strip() or None,
                str(row.get("away_team", "") or "").strip() or None,
                game_date,
                _json_dumps(row),
                now,
            ),
        )
        upserted += 1
    return {"upserted": upserted, "skipped": skipped}


def upsert_live_score_history(rows: Iterable[dict], db_path: Optional[Path] = None) -> dict:
    """Append/update live-score history rows. Never hard-prunes by default."""
    rows = list(rows or [])
    if not rows:
        return {"upserted": 0, "skipped": 0}
    with _WRITE_LOCK:
        conn = _open_ready(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            result = _upsert_live_history_conn(conn, rows)
            _durable_commit(conn)
            return result
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


def _decode_rows(cursor_rows) -> list[dict]:
    out: list[dict] = []
    for row in cursor_rows:
        payload = _json_loads(row["payload_json"])
        if payload is None:
            continue
        match_id = str(payload.get("match_id", "")).strip().lower()
        if match_id.startswith("test-") or "test-past-games" in match_id:
            continue
        out.append(payload)
    return out


def load_past_games(
    *,
    competition_substr: str = "",
    from_date: str = "",
    to_date: str = "",
    limit: Optional[int] = None,
    offset: Optional[int] = None,
    db_path: Optional[Path] = None,
) -> list[dict]:
    """Return past-games payloads, newest first, with optional SQL-level pagination."""
    ensure_store(db_path)
    conn = _open_ready(db_path)
    try:
        clauses = []
        params: list[Any] = []
        if competition_substr:
            clauses.append("LOWER(COALESCE(competition, '')) LIKE ?")
            params.append(f"%{competition_substr.lower()}%")
        if from_date:
            clauses.append("COALESCE(match_date_iso, '') >= ?")
            params.append(from_date[:10])
        if to_date:
            clauses.append("COALESCE(match_date_iso, '') <= ?")
            params.append(to_date[:10])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        limit_clause = ""
        if limit is not None and int(limit) > 0:
            limit_clause = f" LIMIT {int(limit)}"
            if offset is not None and int(offset) > 0:
                limit_clause += f" OFFSET {int(offset)}"
        rows = conn.execute(
            f"""
            SELECT payload_json FROM {_PAST_TABLE}
            {where}
            ORDER BY COALESCE(match_date_iso, '') DESC, updated_at DESC
            {limit_clause}
            """,
            params,
        ).fetchall()
        return _decode_rows(rows)
    finally:
        conn.close()


def load_live_score_history(
    *,
    competition_substr: str = "",
    from_date: str = "",
    to_date: str = "",
    limit: Optional[int] = None,
    offset: Optional[int] = None,
    db_path: Optional[Path] = None,
) -> list[dict]:
    """Return live-score history payloads, newest kickoff first, with optional SQL-level pagination."""
    ensure_store(db_path)
    conn = _open_ready(db_path)
    try:
        clauses = []
        params: list[Any] = []
        if competition_substr:
            clauses.append("LOWER(COALESCE(competition, '')) LIKE ?")
            params.append(f"%{competition_substr.lower()}%")
        if from_date:
            clauses.append(
                "COALESCE(game_date, substr(COALESCE(kickoff_utc, ''), 1, 10), '') >= ?"
            )
            params.append(from_date[:10])
        if to_date:
            clauses.append(
                "COALESCE(game_date, substr(COALESCE(kickoff_utc, ''), 1, 10), '') <= ?"
            )
            params.append(to_date[:10])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        limit_clause = ""
        if limit is not None and int(limit) > 0:
            limit_clause = f" LIMIT {int(limit)}"
            if offset is not None and int(offset) > 0:
                limit_clause += f" OFFSET {int(offset)}"
        rows = conn.execute(
            f"""
            SELECT payload_json FROM {_LIVE_TABLE}
            {where}
            ORDER BY COALESCE(kickoff_utc, game_date, '') DESC, updated_at DESC
            {limit_clause}
            """,
            params,
        ).fetchall()
        return _decode_rows(rows)
    finally:
        conn.close()


_TEAM_ID_MEMO: dict[str, str] = {}
_TEAM_ID_MEMO_LOCK = threading.Lock()


def _latest_completed_date_iso() -> str:
    """Newest calendar date a *completed* match can carry (ET or UTC today).

    Guards readers against pipeline rows dated in the future (e.g. day/month
    swapped dates, placeholder friendlies stored as 0-0)."""
    now_utc = datetime.now(timezone.utc)
    try:
        from zoneinfo import ZoneInfo

        et = now_utc.astimezone(ZoneInfo("America/New_York")).date().isoformat()
    except Exception:
        et = now_utc.date().isoformat()
    return max(et, now_utc.date().isoformat())


def _team_identity_id(name: str) -> str:
    """Resolved team id (``standardized_teams.resolve_team_info``), memoized."""
    key = str(name or "").strip().lower()
    if not key:
        return ""
    with _TEAM_ID_MEMO_LOCK:
        if key in _TEAM_ID_MEMO:
            return _TEAM_ID_MEMO[key]
    tid = ""
    try:
        import sys as _sys, os as _os
        _website_dir = _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), "Website")
        if _website_dir not in _sys.path:
            _sys.path.insert(0, _website_dir)
        from standardized_teams import resolve_team_info

        tid = str((resolve_team_info(str(name).strip()) or {}).get("id") or "").strip()
    except Exception:
        tid = ""
    with _TEAM_ID_MEMO_LOCK:
        if len(_TEAM_ID_MEMO) > 50000:
            _TEAM_ID_MEMO.clear()
        _TEAM_ID_MEMO[key] = tid
    return tid


def _team_alias_names(conn: sqlite3.Connection, team: str) -> set[str]:
    """Lower-cased stored spellings that identify *team*.

    Canonical names depend on competition ("Manchester United" → "Man United"
    only inside England/Premier League), so stored names are grouped by their
    resolved team id instead — the same identity /api/teams/catalog and
    notification follows use.
    """
    raw = str(team or "").strip()
    names = {raw.lower()}
    canon = _resolve_canonical_team(raw)
    if canon:
        names.add(canon.lower())
    tid = _team_identity_id(raw)
    if not tid:
        return names
    try:
        rows = conn.execute(
            f"""
            SELECT home_team AS n FROM {_PAST_TABLE}
            UNION SELECT away_team FROM {_PAST_TABLE}
            UNION SELECT home_team FROM {_LIVE_TABLE}
            UNION SELECT away_team FROM {_LIVE_TABLE}
            """
        ).fetchall()
    except Exception:
        rows = []
    for r in rows:
        stored = str(r[0] or "").strip()
        if stored and stored.lower() not in names and _team_identity_id(stored) == tid:
            names.add(stored.lower())
    return names


def load_team_recent_matches(
    team_name: str,
    limit: int = 10,
    db_path: Optional[Path] = None,
    competition: str = "",
) -> list[dict]:
    """Return the most recent finished matches for a team from past_games and live_score_history.

    Team identity is matched on the raw name *and* its canonical form (so
    "Manchester United" finds rows stored as "Man United"), and duplicates of
    the same fixture stored under different keys (``prediction:`` vs
    ``fixture:``, or a past_games row plus its live-history twin) are
    collapsed by ESPN ``match_id`` or canonical ``date|home|away``.
    """
    t = str(team_name or "").strip()
    if not t:
        return []
    ensure_store(db_path)
    conn = _open_ready(db_path)
    try:
        names = _team_alias_names(conn, t)
    except Exception:
        names = {t.lower()}
    names_list = sorted(names)
    marks = ",".join("?" for _ in names_list)
    fetch_limit = max(1, int(limit)) * 8  # headroom: the other side's rows are dropped below

    def _int_or_none(value):
        try:
            if value is None or str(value).strip() == "":
                return None
            return int(float(value))
        except (TypeError, ValueError):
            return None

    try:
        past_rows = conn.execute(
            f"""
            SELECT payload_json FROM {_PAST_TABLE}
            WHERE LOWER(COALESCE(home_team, '')) IN ({marks})
               OR LOWER(COALESCE(away_team, '')) IN ({marks})
               OR LOWER(COALESCE(json_extract(payload_json, '$.canonical_home_team'), '')) IN ({marks})
               OR LOWER(COALESCE(json_extract(payload_json, '$.canonical_away_team'), '')) IN ({marks})
            ORDER BY COALESCE(match_date_iso, '') DESC
            LIMIT ?
            """,
            (*names_list, *names_list, *names_list, *names_list, fetch_limit),
        ).fetchall()
        live_rows = conn.execute(
            f"""
            SELECT payload_json FROM {_LIVE_TABLE}
            WHERE json_extract(payload_json, '$.status') = 'post'
              AND (LOWER(COALESCE(home_team, '')) IN ({marks})
                   OR LOWER(COALESCE(away_team, '')) IN ({marks})
                   OR LOWER(COALESCE(json_extract(payload_json, '$.canonical_home_team'), '')) IN ({marks})
                   OR LOWER(COALESCE(json_extract(payload_json, '$.canonical_away_team'), '')) IN ({marks}))
            ORDER BY COALESCE(game_date, kickoff_utc, '') DESC
            LIMIT ?
            """,
            (*names_list, *names_list, *names_list, *names_list, fetch_limit),
        ).fetchall()
    finally:
        conn.close()

    from shared.gender import is_womens_competition, is_womens_query

    candidates: list[dict] = []
    for source_rows in (past_rows, live_rows):
        for r in source_rows:
            payload = _json_loads(r["payload_json"])
            if not isinstance(payload, dict):
                continue
            mid = str(payload.get("match_id", "") or "").strip().lower()
            if mid.startswith(("test-", "sim-")) or "test-past-games" in mid:
                continue
            if str(payload.get("competition", "") or "").startswith("Test/"):
                continue
            candidates.append(payload)

    # Men's and women's sides never meet and share bare club names ("Chelsea"
    # in the PL and the WSL): keep one side only. A women's competition or a
    # women's name ("Arsenal Women") asks for the women's side; otherwise the
    # men's rows, unless there are none (NWSL clubs carry no "Women" marker).
    def _row_womens(payload: dict) -> bool:
        return is_womens_competition(payload.get("competition", ""))

    if is_womens_query(t, competition):
        candidates = [p for p in candidates if _row_womens(p)]
    else:
        mens = [p for p in candidates if not _row_womens(p)]
        candidates = mens or candidates

    matches: list[dict] = []
    seen_keys: set[str] = set()
    latest = _latest_completed_date_iso()
    for payload in candidates:
        date_str = _row_date_iso(payload)
        ht = str(payload.get("home_team", "")).strip()
        at = str(payload.get("away_team", "")).strip()
        comp = str(payload.get("competition", "")).strip()
        if not date_str or not ht or not at or date_str > latest:
            continue
        c_ht = str(payload.get("canonical_home_team") or _resolve_canonical_team(ht, comp) or ht).strip()
        c_at = str(payload.get("canonical_away_team") or _resolve_canonical_team(at, comp) or at).strip()
        home_hit = ht.lower() in names or c_ht.lower() in names
        away_hit = at.lower() in names or c_at.lower() in names
        if not home_hit and not away_hit:
            continue
        hs = _int_or_none(
            payload.get("actual_home_goals")
            if payload.get("actual_home_goals") is not None
            else payload.get("home_score")
        )
        aws = _int_or_none(
            payload.get("actual_away_goals")
            if payload.get("actual_away_goals") is not None
            else payload.get("away_score")
        )
        if hs is None or aws is None:
            continue
        mid = str(payload.get("match_id", "") or "").strip()
        fixture_key = f"{date_str}|{c_ht.lower()}|{c_at.lower()}"
        if fixture_key in seen_keys or (mid and f"id:{mid}" in seen_keys):
            continue
        seen_keys.add(fixture_key)
        if mid:
            seen_keys.add(f"id:{mid}")
        res = str(payload.get("actual_result", "")).strip().upper()
        if res not in {"H", "D", "A"}:
            res = "H" if hs > aws else ("A" if aws > hs else "D")
        is_home = home_hit
        matches.append({
            "date": date_str,
            "competition": comp,
            "home_team": ht,
            "away_team": at,
            "home_score": hs,
            "away_score": aws,
            "result": res,
            "is_home": is_home,
            "opponent": at if is_home else ht,
            "match_id": mid,
        })
    matches.sort(key=lambda m: m["date"], reverse=True)
    return matches[: max(0, int(limit))]


def count_rows(table: str, db_path: Optional[Path] = None) -> int:
    if table not in {_PAST_TABLE, _LIVE_TABLE, _UPCOMING_TABLE, _SQUAD_VALUES_TABLE, _NOTIF_SUBS_TABLE, _NOTIF_HIST_TABLE, _POINTS_ADJ_TABLE, _LEAGUE_PROJ_HIST_TABLE, _ACCURACY_HIST_TABLE}:
        raise ValueError(f"unknown table: {table}")
    ensure_store(db_path)
    conn = _open_ready(db_path)
    try:
        row = conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()
        return int(row["n"] if row else 0)
    finally:
        conn.close()


def _row_status(row: dict) -> str:
    actual = str(row.get("actual_result", "") or "").strip().upper()
    if actual in {"H", "D", "A"}:
        return "settled"
    return "upcoming"


def _upsert_upcoming_conn(conn: sqlite3.Connection, rows: Iterable[dict], source: str = "") -> dict:
    upserted = 0
    skipped = 0
    now = _utc_now()
    for row in rows:
        if not isinstance(row, dict):
            skipped += 1
            continue
        payload = dict(row)
        if source and not payload.get("source"):
            payload["source"] = source
        comp = str(payload.get("competition", "") or "").strip()
        home = str(payload.get("home_team", "") or "").strip()
        away = str(payload.get("away_team", "") or "").strip()
        c_home = str(payload.get("canonical_home_team") or "").strip() or _resolve_canonical_team(home, comp) or home
        c_away = str(payload.get("canonical_away_team") or "").strip() or _resolve_canonical_team(away, comp) or away
        payload["canonical_home_team"] = c_home
        payload["canonical_away_team"] = c_away

        key = past_game_storage_key(payload)
        if not key:
            skipped += 1
            continue
        date_iso = _row_date_iso(payload) or None
        if date_iso and not payload.get("match_date_iso"):
            payload["match_date_iso"] = date_iso
        status = _row_status(payload)
        payload["status"] = status

        # Check for existing fixture by sync_key or storage_key to deduplicate aliases
        sync_k = str(payload.get("sync_key") or "").strip().lower()
        if sync_k:
            existing_row = conn.execute(
                f"SELECT storage_key, payload_json FROM {_UPCOMING_TABLE} WHERE json_extract(payload_json, '$.sync_key') = ?",
                (sync_k,),
            ).fetchone()
            if existing_row:
                old_key, old_payload_raw = existing_row
                if old_key != key:
                    conn.execute(f"DELETE FROM {_UPCOMING_TABLE} WHERE storage_key = ?", (old_key,))
                try:
                    old_payload = json.loads(old_payload_raw) if old_payload_raw else {}
                    payload = _deep_merge_payload(old_payload, payload)
                except Exception:
                    pass

        conn.execute(
            f"""
            INSERT INTO {_UPCOMING_TABLE}(
                storage_key, match_date_iso, competition, home_team, away_team,
                prediction_key, source, status, payload_json, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(storage_key) DO UPDATE SET
                match_date_iso = excluded.match_date_iso,
                competition = excluded.competition,
                home_team = excluded.home_team,
                away_team = excluded.away_team,
                prediction_key = excluded.prediction_key,
                source = COALESCE(excluded.source, {_UPCOMING_TABLE}.source),
                status = excluded.status,
                payload_json = excluded.payload_json,
                updated_at = excluded.updated_at
            """,
            (
                key,
                date_iso,
                comp or None,
                str(payload.get("home_team", "") or "").strip() or None,
                str(payload.get("away_team", "") or "").strip() or None,
                _clean_prediction_key(payload.get("prediction_key")) or None,
                str(payload.get("source", "") or source or "").strip() or None,
                status,
                _json_dumps(payload),
                now,
            ),
        )
        upserted += 1
        # Settled rows also land in past_games so /api/past-games has them.
        if status == "settled":
            _upsert_past_games_conn(conn, [payload])
    return {"upserted": upserted, "skipped": skipped}


def upsert_upcoming_games(
    rows: Iterable[dict],
    *,
    source: str = "",
    db_path: Optional[Path] = None,
) -> dict:
    """Append/update predicted upcoming (and settled) fixture rows."""
    rows = list(rows or [])
    if not rows:
        return {"upserted": 0, "skipped": 0}
    with _WRITE_LOCK:
        conn = _open_ready(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            result = _upsert_upcoming_conn(conn, rows, source=source)
            _durable_commit(conn)
            return result
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


def load_upcoming_games(
    *,
    competition_substr: str = "",
    status: str = "",
    from_date: str = "",
    to_date: str = "",
    source: str = "",
    mode: str = "",
    limit: Optional[int] = None,
    offset: Optional[int] = None,
    db_path: Optional[Path] = None,
) -> list[dict]:
    """Return upcoming/predicted game payloads, soonest first, with optional SQL-level pagination."""
    ensure_store(db_path)
    conn = _open_ready(db_path)
    try:
        clauses = []
        params: list[Any] = []
        if competition_substr:
            clauses.append("LOWER(COALESCE(competition, '')) LIKE ?")
            params.append(f"%{competition_substr.lower()}%")
        if status:
            clauses.append("LOWER(COALESCE(status, '')) = ?")
            params.append(status.lower())
        if from_date:
            clauses.append("COALESCE(match_date_iso, '') >= ?")
            params.append(from_date[:10])
        if to_date:
            clauses.append("COALESCE(match_date_iso, '') <= ?")
            params.append(to_date[:10])
        if source or mode:
            src = str(source or mode).strip().lower()
            clauses.append("LOWER(COALESCE(source, '')) = ?")
            params.append(src)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        limit_clause = ""
        if limit is not None and int(limit) > 0:
            limit_clause = f" LIMIT {int(limit)}"
            if offset is not None and int(offset) > 0:
                limit_clause += f" OFFSET {int(offset)}"
        rows = conn.execute(
            f"""
            SELECT payload_json FROM {_UPCOMING_TABLE}
            {where}
            ORDER BY COALESCE(match_date_iso, '') ASC, updated_at DESC
            {limit_clause}
            """,
            params,
        ).fetchall()
        return _decode_rows(rows)
    finally:
        conn.close()


def get_game_by_match_id(match_id: str, db_path: Optional[Path] = None) -> Optional[dict]:
    """Fast, single-row indexed lookup of a game by match_id, sync_key, or storage_key across live, upcoming, and past tables."""
    import urllib.parse

    mid = str(match_id or "").strip()
    if not mid:
        return None
    ensure_store(db_path)
    conn = _open_ready(db_path)

    unquoted_mid = urllib.parse.unquote_plus(mid).strip()
    candidates = [mid]
    if unquoted_mid and unquoted_mid != mid:
        candidates.append(unquoted_mid)

    storage_keys = set()
    for c in candidates:
        storage_keys.add(c)
        storage_keys.add(f"id:{c}")
        storage_keys.add(f"prediction:{c}")
        storage_keys.add(f"fixture:{c}")
        for prefix in ("fixture:", "prediction:", "id:"):
            if c.startswith(prefix):
                storage_keys.add(c[len(prefix):])

    cand_list = list(candidates)
    sk_list = list(storage_keys)
    cand_ph = ",".join("?" for _ in cand_list)
    sk_ph = ",".join("?" for _ in sk_list)

    try:
        # 1. Check live_score_history (indexed on match_id, storage_key, sync_key)
        live_params = cand_list + sk_list + cand_list + cand_list
        row = conn.execute(
            f"""
            SELECT payload_json FROM {_LIVE_TABLE}
            WHERE match_id IN ({cand_ph})
               OR storage_key IN ({sk_ph})
               OR json_extract(payload_json, '$.sync_key') IN ({cand_ph})
               OR json_extract(payload_json, '$.match_id') IN ({cand_ph})
            LIMIT 1
            """,
            live_params,
        ).fetchone()
        if row and row["payload_json"]:
            res = _json_loads(row["payload_json"])
            if res:
                return res

        # 2. Check upcoming_games (by storage_key, prediction_key, sync_key, match_id)
        upcoming_params = sk_list + cand_list + cand_list + cand_list
        row = conn.execute(
            f"""
            SELECT payload_json FROM {_UPCOMING_TABLE}
            WHERE storage_key IN ({sk_ph})
               OR prediction_key IN ({cand_ph})
               OR json_extract(payload_json, '$.sync_key') IN ({cand_ph})
               OR json_extract(payload_json, '$.match_id') IN ({cand_ph})
            LIMIT 1
            """,
            upcoming_params,
        ).fetchone()
        if row and row["payload_json"]:
            res = _json_loads(row["payload_json"])
            if res:
                return res

        # 3. Check past_games (by storage_key, prediction_key, sync_key, match_id)
        past_params = sk_list + cand_list + cand_list + cand_list
        row = conn.execute(
            f"""
            SELECT payload_json FROM {_PAST_TABLE}
            WHERE storage_key IN ({sk_ph})
               OR prediction_key IN ({cand_ph})
               OR json_extract(payload_json, '$.sync_key') IN ({cand_ph})
               OR json_extract(payload_json, '$.match_id') IN ({cand_ph})
            LIMIT 1
            """,
            past_params,
        ).fetchone()
        if row and row["payload_json"]:
            res = _json_loads(row["payload_json"])
            if res:
                return res

        # 4. Fallback: pipe-delimited date|home|away lookup
        for c in candidates:
            parts = [p.strip() for p in c.split("|") if p.strip()]
            if len(parts) in (3, 4):
                dt_iso = parts[0]
                h_name = parts[-2].lower().replace(" ", "")
                a_name = parts[-1].lower().replace(" ", "")
                for tbl in (_UPCOMING_TABLE, _PAST_TABLE, _LIVE_TABLE):
                    dt_col = "match_date_iso" if tbl != _LIVE_TABLE else "game_date"
                    row = conn.execute(
                        f"""
                        SELECT payload_json FROM {tbl}
                        WHERE {dt_col} = ?
                          AND LOWER(REPLACE(home_team, ' ', '')) = ?
                          AND LOWER(REPLACE(away_team, ' ', '')) = ?
                        LIMIT 1
                        """,
                        (dt_iso, h_name, a_name),
                    ).fetchone()
                    if row and row["payload_json"]:
                        res = _json_loads(row["payload_json"])
                        if res:
                            return res

        return None
    except Exception:
        return None
    finally:
        conn.close()


def load_upcoming_fixtures_dataframe(
    competitions: Optional[Iterable[str]] = None,
    reference_date: Optional[Any] = None,
    window_days: Optional[int] = None,
    db_path: Optional[Path] = None,
):
    """Return future unplayed fixtures from SQLite as a DataFrame for prediction fallback.

    Strictly read-only: never deletes, drops, or mutates any rows in SQLite.
    Maps storage payloads to the standard fixture schema:
        ['match_date', 'match_datetime_et', 'match_datetime_utc', 'competition', 'home_team', 'away_team']
    """
    try:
        import pandas as pd
    except ImportError:
        return None

    ref = pd.Timestamp(
        reference_date
        if reference_date is not None
        else datetime.now(timezone.utc).date()
    ).normalize()
    from_date_str = ref.strftime("%Y-%m-%d")
    to_date_str = ""
    if window_days is not None and int(window_days) > 0:
        end_ref = ref + pd.Timedelta(days=int(window_days))
        to_date_str = end_ref.strftime("%Y-%m-%d")

    target_comps = set(str(c).strip() for c in (competitions or []) if str(c).strip())

    # 1) Try uncompleted games (status != 'settled') from today onward.
    all_upcoming = load_upcoming_games(
        status="upcoming",
        from_date=from_date_str,
        to_date=to_date_str,
        db_path=db_path,
    )
    if not all_upcoming:
        # Fallback to querying without status filter in case status was empty
        all_upcoming = load_upcoming_games(
            from_date=from_date_str,
            to_date=to_date_str,
            db_path=db_path,
        )

    rows = []
    seen = set()
    for item in all_upcoming:
        if not isinstance(item, dict):
            continue
        actual = str(item.get("actual_result", "") or "").strip().upper()
        if actual in {"H", "D", "A"}:
            continue
        comp = str(item.get("competition", "") or "").strip()
        if target_comps and comp not in target_comps:
            continue
        match_date = pd.to_datetime(
            item.get("match_date") or item.get("match_date_iso"), errors="coerce"
        )
        if pd.isna(match_date):
            continue
        match_date = match_date.normalize()
        if match_date < ref:
            continue

        home_team = str(item.get("home_team", "") or "").strip()
        away_team = str(item.get("away_team", "") or "").strip()
        if not home_team or not away_team:
            continue

        key = (comp, match_date.strftime("%Y-%m-%d"), home_team, away_team)
        if key in seen:
            continue
        seen.add(key)

        dt_utc = str(
            item.get("match_datetime_utc", "") or item.get("kickoff_utc", "") or ""
        ).strip()
        dt_et = str(item.get("match_datetime_et", "") or "").strip()
        if not dt_utc and match_date is not None:
            dt_utc = match_date.isoformat()
        if not dt_et and match_date is not None:
            dt_et = match_date.isoformat()

        rows.append(
            {
                "match_date": match_date,
                "match_datetime_et": dt_et,
                "match_datetime_utc": dt_utc,
                "competition": comp,
                "home_team": home_team,
                "away_team": away_team,
            }
        )

    cols = [
        "match_date",
        "match_datetime_et",
        "match_datetime_utc",
        "competition",
        "home_team",
        "away_team",
    ]
    if not rows:
        return pd.DataFrame(columns=cols)
    return pd.DataFrame(rows).sort_values(
        ["match_date", "competition", "home_team", "away_team"]
    ).reset_index(drop=True)


def store_info(db_path: Optional[Path] = None) -> dict:
    """Return path + row counts for ops / health checks."""
    path = ensure_store(db_path)
    size = path.stat().st_size if path.is_file() else 0
    wal = Path(str(path) + "-wal")
    shm = Path(str(path) + "-shm")
    return {
        "path": str(path),
        "exists": path.is_file(),
        "on_disk": path.is_file() and str(path) != ":memory:",
        "bytes": size,
        "wal_bytes": wal.stat().st_size if wal.is_file() else 0,
        "shm_present": shm.is_file(),
        "schema_version": _SCHEMA_VERSION,
        "tables": {
            _PAST_TABLE: count_rows(_PAST_TABLE, path),
            _LIVE_TABLE: count_rows(_LIVE_TABLE, path),
            _UPCOMING_TABLE: count_rows(_UPCOMING_TABLE, path),
            _SQUAD_VALUES_TABLE: count_rows(_SQUAD_VALUES_TABLE, path),
            _NOTIF_SUBS_TABLE: count_rows(_NOTIF_SUBS_TABLE, path),
            _POINTS_ADJ_TABLE: count_rows(_POINTS_ADJ_TABLE, path),
            _LEAGUE_PROJ_HIST_TABLE: count_rows(_LEAGUE_PROJ_HIST_TABLE, path),
        },
        "never_deletes": True,
        "persists_across_reboot": True,
        "gitignored": True,  # Output/** — survives git pull; not wiped by checkout
    }


def _upsert_squad_values_conn(
    conn: sqlite3.Connection,
    records: Iterable[dict] | dict[str, dict],
    competition: str = "United States/MLS",
) -> dict:
    upserted = 0
    skipped = 0
    now = _utc_now()

    items = []
    if isinstance(records, dict):
        for t_name, data in records.items():
            if isinstance(data, dict):
                items.append((str(t_name).strip(), competition, dict(data)))
    elif isinstance(records, (list, tuple, set)):
        for item in records:
            if isinstance(item, dict):
                t_name = str(item.get("team_name") or item.get("name") or "").strip()
                comp = str(item.get("competition") or competition).strip()
                items.append((t_name, comp, dict(item)))

    for team_name, comp, payload in items:
        if not team_name:
            skipped += 1
            continue

        key = squad_value_storage_key(team_name, comp)
        try:
            new_val = float(payload.get("squad_value_eur_m", 0.0) or 0.0)
        except (ValueError, TypeError):
            new_val = 0.0

        team_id = str(payload.get("team_id", "") or "").strip() or None
        source_url = str(payload.get("source_url", "") or "").strip() or None
        source = str(payload.get("source", "transfermarkt.com") or "").strip() or None

        existing = conn.execute(
            f"SELECT squad_value_eur_m, team_id, source_url, source, payload_json FROM {_SQUAD_VALUES_TABLE} WHERE storage_key = ?",
            (key,),
        ).fetchone()

        if existing:
            prior_val = float(existing["squad_value_eur_m"] or 0.0)
            prior_payload = _json_loads(existing["payload_json"]) or {}
            if new_val <= 0.0 and prior_val > 0.0:
                # Retain the durable prior positive value
                new_val = prior_val
                team_id = team_id or existing["team_id"]
                source_url = source_url or existing["source_url"]
                source = source or existing["source"]
                payload["squad_value_eur_m"] = prior_val
                if team_id and not payload.get("team_id"):
                    payload["team_id"] = team_id
                if source_url and not payload.get("source_url"):
                    payload["source_url"] = source_url
                payload["status"] = payload.get("status", "cached")
            else:
                merged = dict(prior_payload)
                merged.update(payload)
                payload = merged

        payload["team_name"] = team_name
        payload["competition"] = comp
        payload["updated_at"] = payload.get("updated_at") or now

        conn.execute(
            f"""
            INSERT INTO {_SQUAD_VALUES_TABLE}(
                storage_key, team_name, competition, squad_value_eur_m,
                team_id, source_url, source, payload_json, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(storage_key) DO UPDATE SET
                team_name = excluded.team_name,
                competition = excluded.competition,
                squad_value_eur_m = excluded.squad_value_eur_m,
                team_id = COALESCE(excluded.team_id, {_SQUAD_VALUES_TABLE}.team_id),
                source_url = COALESCE(excluded.source_url, {_SQUAD_VALUES_TABLE}.source_url),
                source = COALESCE(excluded.source, {_SQUAD_VALUES_TABLE}.source),
                payload_json = excluded.payload_json,
                updated_at = excluded.updated_at
            """,
            (
                key,
                team_name,
                comp,
                new_val,
                team_id,
                source_url,
                source,
                _json_dumps(payload),
                now,
            ),
        )
        upserted += 1

    return {"upserted": upserted, "skipped": skipped}


def upsert_squad_values(
    records: Iterable[dict] | dict[str, dict],
    competition: str = "United States/MLS",
    db_path: Optional[Path] = None,
) -> dict:
    """Upsert squad values into SQLite. Never drops prior positive values on scrape failure."""
    if not records:
        return {"upserted": 0, "skipped": 0}
    with _WRITE_LOCK:
        conn = _open_ready(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            result = _upsert_squad_values_conn(conn, records, competition=competition)
            _durable_commit(conn)
            return result
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


def load_squad_values(
    competition: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> dict:
    """Return squad market values as a dict compatible with mls_squad_values.json.

    Returns:
        {
            "source": "sqlite_store",
            "competition": competition or "all",
            "teams": {
                team_name: {
                    "squad_value_eur_m": float,
                    "team_id": str,
                    "source_url": str,
                    "updated_at": str,
                    "status": str,
                    ...
                }
            }
        }
    """
    ensure_store(db_path)
    conn = _open_ready(db_path)
    try:
        clauses = []
        params: list[Any] = []
        if competition:
            clauses.append("LOWER(competition) = ?")
            params.append(competition.strip().lower())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = conn.execute(
            f"""
            SELECT team_name, squad_value_eur_m, payload_json, updated_at
            FROM {_SQUAD_VALUES_TABLE}
            {where}
            ORDER BY team_name ASC
            """,
            params,
        ).fetchall()
        teams = {}
        for r in rows:
            payload = _json_loads(r["payload_json"]) or {}
            payload["squad_value_eur_m"] = float(r["squad_value_eur_m"] or 0.0)
            payload["updated_at"] = payload.get("updated_at") or r["updated_at"]
            teams[r["team_name"]] = payload
        return {
            "source": "sqlite_store",
            "competition": competition or "all",
            "teams": teams,
        }
    finally:
        conn.close()


def save_notification_sub(
    token: str,
    sub_type: str,
    sub_target: str,
    competition: str = "",
    events: Optional[Iterable[str] | str] = None,
    db_path: Optional[Path] = None,
    device_token: str = "",
    sync_key: str = "",
    environment: str = "",
    team_id: str = "",
) -> bool:
    """Persist a notification subscription to SQLite with event filters.

    ``sub_type`` is one of ``device``, ``match``, ``team``, ``live_activity``,
    ``la_push_to_start`` (target = owning device token) or ``la_started``
    (target = match key; dedupes push-to-start sends across restarts).
    ``device_token`` / ``sync_key`` / ``environment`` are optional metadata;
    empty values never overwrite previously stored metadata.
    """
    t = str(token or "").strip()
    st = str(sub_type or "").strip().lower()
    tgt = str(sub_target or "").strip()
    if not t or not st or not tgt:
        return False
    ensure_store(db_path)
    now = _utc_now()
    events_str = None
    if events is not None:
        if isinstance(events, str):
            ev_list = [x.strip().lower() for x in events.split(",") if x.strip()]
        else:
            ev_list = [str(x).strip().lower() for x in events if str(x).strip()]
        if ev_list:
            events_str = ",".join(sorted(set(ev_list)))

    with _WRITE_LOCK:
        conn = _open_ready(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                f"""
                INSERT INTO {_NOTIF_SUBS_TABLE}(
                    token, sub_type, sub_target, competition, events, created_at,
                    device_token, sync_key, environment, team_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(token, sub_type, sub_target) DO UPDATE SET
                    competition = excluded.competition,
                    events = excluded.events,
                    created_at = excluded.created_at,
                    device_token = COALESCE(excluded.device_token, device_token),
                    sync_key = COALESCE(excluded.sync_key, sync_key),
                    environment = COALESCE(excluded.environment, environment),
                    team_id = COALESCE(excluded.team_id, team_id)
                """,
                (
                    t,
                    st,
                    tgt,
                    str(competition or "").strip() or None,
                    events_str,
                    now,
                    str(device_token or "").strip() or None,
                    str(sync_key or "").strip() or None,
                    str(environment or "").strip().lower() or None,
                    str(team_id or "").strip().lower() or None,
                ),
            )
            _durable_commit(conn)
            return True
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


def remove_notification_sub(
    token: str,
    sub_type: str,
    sub_target: str,
    db_path: Optional[Path] = None,
) -> bool:
    """Remove a notification subscription from SQLite."""
    t = str(token or "").strip()
    st = str(sub_type or "").strip().lower()
    tgt = str(sub_target or "").strip()
    if not t or not st or not tgt:
        return False
    ensure_store(db_path)
    with _WRITE_LOCK:
        conn = _open_ready(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                f"DELETE FROM {_NOTIF_SUBS_TABLE} WHERE token = ? AND sub_type = ? AND sub_target = ?",
                (t, st, tgt),
            )
            deleted = cur.rowcount > 0
            _durable_commit(conn)
            return deleted
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


_MATCH_SCOPED_SUB_TYPES = ("match", "live_activity", "la_started", "la_channel")


def remove_match_notification_subs(
    match_id: str,
    competition: str = "",
    db_path: Optional[Path] = None,
    sync_key: str = "",
    sub_types: Optional[Iterable[str]] = None,
) -> int:
    """Remove all match-scoped subscriptions for a match upon completion.

    Covers regular match subscriptions, Live Activity registrations, and
    push-to-start dedupe markers, matched by ESPN ``match_id`` and by
    ``sync_key`` (target or stored sync_key column).
    """
    mid = str(match_id or "").strip()
    skey = str(sync_key or "").strip()
    if not mid and not skey:
        return 0
    types = tuple(sub_types) if sub_types else _MATCH_SCOPED_SUB_TYPES
    ensure_store(db_path)
    clauses: list[str] = []
    params: list[Any] = list(types)
    for ident in (mid, skey):
        if ident:
            clauses.append("sub_target = ? OR sub_target LIKE ? OR sync_key = ?")
            params.extend([ident, f"{ident}|%", ident])
    type_marks = ",".join("?" for _ in types)
    with _WRITE_LOCK:
        conn = _open_ready(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                f"DELETE FROM {_NOTIF_SUBS_TABLE} WHERE sub_type IN ({type_marks}) AND ("
                + " OR ".join(clauses)
                + ")",
                params,
            )
            deleted = cur.rowcount
            _durable_commit(conn)
            return deleted
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


def remove_all_token_subscriptions(
    token: str,
    db_path: Optional[Path] = None,
) -> int:
    """Remove all subscriptions for a specific device token (e.g. after APNs 410 Unregistered)."""
    t = str(token or "").strip()
    if not t:
        return 0
    ensure_store(db_path)
    with _WRITE_LOCK:
        conn = _open_ready(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                f"DELETE FROM {_NOTIF_SUBS_TABLE} WHERE token = ?",
                (t,),
            )
            deleted = cur.rowcount
            _durable_commit(conn)
            return deleted
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


def remove_token_match_subs(
    token: str,
    match_id: str,
    db_path: Optional[Path] = None,
) -> int:
    """Remove one token's regular match subscription(s) for a match, across competition keys."""
    t = str(token or "").strip()
    mid = str(match_id or "").strip()
    if not t or not mid:
        return 0
    ensure_store(db_path)
    with _WRITE_LOCK:
        conn = _open_ready(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                f"DELETE FROM {_NOTIF_SUBS_TABLE} WHERE token = ? AND sub_type = 'match' "
                "AND (sub_target = ? OR sub_target LIKE ?)",
                (t, mid, f"{mid}|%"),
            )
            deleted = cur.rowcount
            _durable_commit(conn)
            return deleted
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


def remove_push_to_start_for_device(
    device_token: str,
    db_path: Optional[Path] = None,
) -> int:
    """Remove push-to-start token rows owned by a device token."""
    d = str(device_token or "").strip()
    if not d:
        return 0
    ensure_store(db_path)
    with _WRITE_LOCK:
        conn = _open_ready(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                f"DELETE FROM {_NOTIF_SUBS_TABLE} WHERE sub_type = 'la_push_to_start' AND sub_target = ?",
                (d,),
            )
            deleted = cur.rowcount
            _durable_commit(conn)
            return deleted
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


def update_notification_token_environment(
    token: str,
    environment: str,
    db_path: Optional[Path] = None,
) -> int:
    """Persist the detected APNs environment ("sandbox"/"production") on every row for a token."""
    t = str(token or "").strip()
    env = str(environment or "").strip().lower()
    if not t or env not in ("sandbox", "production"):
        return 0
    ensure_store(db_path)
    with _WRITE_LOCK:
        conn = _open_ready(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                f"UPDATE {_NOTIF_SUBS_TABLE} SET environment = ? WHERE token = ?",
                (env, t),
            )
            updated = cur.rowcount
            _durable_commit(conn)
            return updated
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


def save_live_activity_channel(
    match_key: str,
    environment: str,
    channel_id: str,
    match_id: str = "",
    sync_key: str = "",
    competition: str = "",
    db_path: Optional[Path] = None,
) -> bool:
    """Persist an APNs broadcast channel for a match + environment."""
    mk = str(match_key or "").strip()
    env = str(environment or "").strip().lower()
    cid = str(channel_id or "").strip()
    if not mk or not env or not cid:
        return False
    ensure_store(db_path)
    with _WRITE_LOCK:
        conn = _open_ready(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                f"""
                INSERT INTO {_LA_CHANNELS_TABLE}(
                    match_key, environment, channel_id, match_id, sync_key, competition, created_at, ended_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL)
                ON CONFLICT(match_key, environment) DO UPDATE SET
                    channel_id = excluded.channel_id,
                    match_id = COALESCE(excluded.match_id, match_id),
                    sync_key = COALESCE(excluded.sync_key, sync_key),
                    competition = COALESCE(excluded.competition, competition),
                    created_at = excluded.created_at,
                    ended_at = NULL
                """,
                (
                    mk, env, cid,
                    str(match_id or "").strip() or None,
                    str(sync_key or "").strip() or None,
                    str(competition or "").strip() or None,
                    _utc_now(),
                ),
            )
            _durable_commit(conn)
            return True
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


def update_live_activity_channel(
    match_key: str,
    environment: str,
    match_id: Optional[str] = None,
    ended_at: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> int:
    """Attach a late-arriving ESPN match_id and/or mark a channel's match as ended."""
    mk = str(match_key or "").strip()
    env = str(environment or "").strip().lower()
    if not mk or not env:
        return 0
    sets, params = [], []
    if match_id:
        sets.append("match_id = ?")
        params.append(str(match_id).strip())
    if ended_at:
        sets.append("ended_at = COALESCE(ended_at, ?)")
        params.append(str(ended_at))
    if not sets:
        return 0
    ensure_store(db_path)
    with _WRITE_LOCK:
        conn = _open_ready(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                f"UPDATE {_LA_CHANNELS_TABLE} SET {', '.join(sets)} WHERE match_key = ? AND environment = ?",
                (*params, mk, env),
            )
            _durable_commit(conn)
            return cur.rowcount
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


def delete_live_activity_channel(match_key: str, environment: str, db_path: Optional[Path] = None) -> int:
    """Remove a channel row (after the APNs channel has been deleted)."""
    mk = str(match_key or "").strip()
    env = str(environment or "").strip().lower()
    if not mk or not env:
        return 0
    ensure_store(db_path)
    with _WRITE_LOCK:
        conn = _open_ready(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                f"DELETE FROM {_LA_CHANNELS_TABLE} WHERE match_key = ? AND environment = ?",
                (mk, env),
            )
            _durable_commit(conn)
            return cur.rowcount
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


def load_live_activity_channels(db_path: Optional[Path] = None) -> list[dict]:
    """Load every stored broadcast channel."""
    ensure_store(db_path)
    conn = _open_ready(db_path)
    try:
        rows = conn.execute(f"SELECT * FROM {_LA_CHANNELS_TABLE}").fetchall()
        return [
            {
                "match_key": r["match_key"],
                "environment": r["environment"],
                "channel_id": r["channel_id"],
                "match_id": r["match_id"] or "",
                "sync_key": r["sync_key"] or "",
                "competition": r["competition"] or "",
                "created_at": r["created_at"],
                "ended_at": r["ended_at"] or "",
            }
            for r in rows
        ]
    finally:
        conn.close()


def save_live_activity_device_settings(
    device_token: str,
    frequent_updates: Optional[bool] = None,
    activities_enabled: Optional[bool] = None,
    supports_broadcast: Optional[bool] = None,
    ios_version: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> bool:
    """Upsert a device's Live Activity settings; ``None`` values keep the stored value."""
    d = str(device_token or "").strip()
    if not d:
        return False

    def _b(v: Optional[bool]) -> Optional[int]:
        return None if v is None else (1 if v else 0)

    ensure_store(db_path)
    with _WRITE_LOCK:
        conn = _open_ready(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                f"""
                INSERT INTO {_LA_DEVICE_SETTINGS_TABLE}(
                    device_token, frequent_updates, activities_enabled, supports_broadcast, ios_version, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(device_token) DO UPDATE SET
                    frequent_updates = COALESCE(excluded.frequent_updates, frequent_updates),
                    activities_enabled = COALESCE(excluded.activities_enabled, activities_enabled),
                    supports_broadcast = COALESCE(excluded.supports_broadcast, supports_broadcast),
                    ios_version = COALESCE(excluded.ios_version, ios_version),
                    updated_at = excluded.updated_at
                """,
                (
                    d, _b(frequent_updates), _b(activities_enabled), _b(supports_broadcast),
                    str(ios_version).strip() if ios_version else None, _utc_now(),
                ),
            )
            _durable_commit(conn)
            return True
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


def delete_live_activity_device_settings(device_token: str, db_path: Optional[Path] = None) -> int:
    """Remove a device's Live Activity settings row."""
    d = str(device_token or "").strip()
    if not d:
        return 0
    ensure_store(db_path)
    with _WRITE_LOCK:
        conn = _open_ready(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(f"DELETE FROM {_LA_DEVICE_SETTINGS_TABLE} WHERE device_token = ?", (d,))
            _durable_commit(conn)
            return cur.rowcount
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


def load_live_activity_device_settings(db_path: Optional[Path] = None) -> list[dict]:
    """Load every device's Live Activity settings."""
    ensure_store(db_path)
    conn = _open_ready(db_path)
    try:
        rows = conn.execute(f"SELECT * FROM {_LA_DEVICE_SETTINGS_TABLE}").fetchall()

        def _o(v):
            return None if v is None else bool(v)

        return [
            {
                "device_token": r["device_token"],
                "frequent_updates": _o(r["frequent_updates"]),
                "activities_enabled": _o(r["activities_enabled"]),
                "supports_broadcast": _o(r["supports_broadcast"]),
                "ios_version": r["ios_version"] or "",
                "updated_at": r["updated_at"],
            }
            for r in rows
        ]
    finally:
        conn.close()


def load_all_notification_subs(db_path: Optional[Path] = None) -> list[dict]:
    """Load all notification subscriptions (with device/sync/environment metadata) from SQLite."""
    ensure_store(db_path)
    conn = _open_ready(db_path)
    try:
        rows = conn.execute(
            f"""
            SELECT *
            FROM {_NOTIF_SUBS_TABLE}
            ORDER BY created_at ASC
            """
        ).fetchall()
        out = []
        for r in rows:
            keys = r.keys()
            out.append({
                "token": r["token"],
                "sub_type": r["sub_type"],
                "sub_target": r["sub_target"],
                "competition": r["competition"] or "",
                "events": (
                    [e.strip() for e in r["events"].split(",") if e.strip()]
                    if "events" in keys and r["events"]
                    else None
                ),
                "created_at": r["created_at"],
                "device_token": (r["device_token"] or "") if "device_token" in keys else "",
                "sync_key": (r["sync_key"] or "") if "sync_key" in keys else "",
                "environment": (r["environment"] or "") if "environment" in keys else "",
                "team_id": (r["team_id"] or "") if "team_id" in keys else "",
            })
        return out
    finally:
        conn.close()


def save_notification_event(
    title: str,
    body: str,
    notif_type: str,
    match_id: str = "",
    sync_key: str = "",
    competition: str = "",
    home_team: str = "",
    away_team: str = "",
    home_score: Any = None,
    away_score: Any = None,
    created_at: Optional[str] = None,
    prob_home: Optional[float] = None,
    prob_draw: Optional[float] = None,
    prob_away: Optional[float] = None,
    db_path: Optional[Path] = None,
) -> int:
    """Persist a live or system notification event to SQLite."""
    t_title = str(title or "").strip()
    t_body = str(body or "").strip()
    if not t_title or not t_body:
        return 0
    ensure_store(db_path)
    now = created_at or _utc_now()
    hs_str = str(home_score) if home_score is not None and home_score != "" else None
    as_str = str(away_score) if away_score is not None and away_score != "" else None

    with _WRITE_LOCK:
        conn = _open_ready(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                f"""
                INSERT INTO {_NOTIF_HIST_TABLE}(
                    title, body, notif_type, match_id, sync_key, competition,
                    home_team, away_team, home_score, away_score, created_at,
                    prob_home, prob_draw, prob_away
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    t_title,
                    t_body,
                    str(notif_type or "alert").strip().lower(),
                    str(match_id or "").strip() or None,
                    str(sync_key or "").strip() or None,
                    str(competition or "").strip() or None,
                    str(home_team or "").strip() or None,
                    str(away_team or "").strip() or None,
                    hs_str,
                    as_str,
                    now,
                    float(prob_home) if prob_home is not None else None,
                    float(prob_draw) if prob_draw is not None else None,
                    float(prob_away) if prob_away is not None else None,
                ),
            )
            event_id = cur.lastrowid or 0
            _durable_commit(conn)
            return event_id
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


def load_recent_notification_events(
    limit: int = 50,
    match_id: Optional[str] = None,
    sync_key: Optional[str] = None,
    team: Optional[str] = None,
    notif_type: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> list[dict]:
    """Load recent notification events from SQLite with optional filtering."""
    ensure_store(db_path)
    conn = _open_ready(db_path)
    try:
        cur_cols = {row[1] for row in conn.execute(f"PRAGMA table_info({_NOTIF_HIST_TABLE})").fetchall()}
        prob_cols = ", prob_home, prob_draw, prob_away" if "prob_home" in cur_cols else ""
        query = (
            f"SELECT id, title, body, notif_type, match_id, sync_key, competition, "
            f"home_team, away_team, home_score, away_score, created_at{prob_cols} "
            f"FROM {_NOTIF_HIST_TABLE}"
        )
        clauses = []
        params = []
        if match_id:
            clauses.append("(match_id = ? OR sync_key = ?)")
            params.extend([str(match_id).strip(), str(match_id).strip()])
        elif sync_key:
            clauses.append("(sync_key = ? OR match_id = ?)")
            params.extend([str(sync_key).strip(), str(sync_key).strip()])
        if team:
            t_norm = str(team).strip().lower()
            clauses.append("(LOWER(home_team) = ? OR LOWER(away_team) = ? OR LOWER(home_team) LIKE ? OR LOWER(away_team) LIKE ?)")
            params.extend([t_norm, t_norm, f"%{t_norm}%", f"%{t_norm}%"])
        if notif_type:
            clauses.append("notif_type = ?")
            params.append(str(notif_type).strip().lower())

        if clauses:
            query += " WHERE " + " AND ".join(clauses)

        query += " ORDER BY id DESC LIMIT ?"
        params.append(max(1, min(int(limit), 200)))

        rows = conn.execute(query, tuple(params)).fetchall()
        return [
            {
                "id": r["id"],
                "title": r["title"],
                "body": r["body"],
                "type": r["notif_type"],
                "match_id": r["match_id"] or "",
                "sync_key": r["sync_key"] or "",
                "competition": r["competition"] or "",
                "home_team": r["home_team"] or "",
                "away_team": r["away_team"] or "",
                "home_score": int(r["home_score"]) if r["home_score"] is not None and str(r["home_score"]).isdigit() else r["home_score"],
                "away_score": int(r["away_score"]) if r["away_score"] is not None and str(r["away_score"]).isdigit() else r["away_score"],
                "created_at": r["created_at"],
                "prob_home": float(r["prob_home"]) if "prob_home" in r.keys() and r["prob_home"] is not None else None,
                "prob_draw": float(r["prob_draw"]) if "prob_draw" in r.keys() and r["prob_draw"] is not None else None,
                "prob_away": float(r["prob_away"]) if "prob_away" in r.keys() and r["prob_away"] is not None else None,
            }
            for r in rows
        ]
    finally:
        conn.close()


# ── Team Points Adjustments & Deductions ─────────────────────────────

def points_adjustment_storage_key(competition: str, team: str) -> str:
    """Stable dedupe key for team points adjustment rows."""
    comp = str(competition or "").strip().lower()
    tm = str(team or "").strip().lower()
    return f"{comp}:{tm}"


def _save_points_adjustment_conn(
    conn: sqlite3.Connection,
    competition: str,
    team: str,
    deduction_points: int = 0,
    baseline_points: int = 0,
    override_pts: Optional[int] = None,
    baseline_p: int = 0,
    baseline_w: int = 0,
    baseline_d: int = 0,
    baseline_l: int = 0,
    baseline_gf: int = 0,
    baseline_ga: int = 0,
    deduction_reason: str = "",
    notes: str = "",
) -> dict:
    comp = str(competition or "").strip()
    tm = str(team or "").strip()
    if not comp or not tm:
        raise ValueError("competition and team must be non-empty strings")
    key = points_adjustment_storage_key(comp, tm)
    now = _utc_now()

    deduction_points = max(0, int(deduction_points or 0))
    baseline_points = int(baseline_points or 0)
    override_val = (
        int(override_pts)
        if override_pts is not None and str(override_pts).strip() != ""
        else None
    )
    baseline_p = int(baseline_p or 0)
    baseline_w = int(baseline_w or 0)
    baseline_d = int(baseline_d or 0)
    baseline_l = int(baseline_l or 0)
    baseline_gf = int(baseline_gf or 0)
    baseline_ga = int(baseline_ga or 0)
    reason = str(deduction_reason or "").strip()
    notes_text = str(notes or "").strip()

    existing = conn.execute(
        f"SELECT created_at FROM {_POINTS_ADJ_TABLE} WHERE storage_key = ?",
        (key,),
    ).fetchone()
    created_at = existing["created_at"] if existing and existing["created_at"] else now

    conn.execute(
        f"""
        INSERT INTO {_POINTS_ADJ_TABLE} (
            storage_key, competition, team,
            deduction_points, baseline_points, override_pts,
            baseline_p, baseline_w, baseline_d, baseline_l, baseline_gf, baseline_ga,
            deduction_reason, notes, updated_at, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(storage_key) DO UPDATE SET
            competition = excluded.competition,
            team = excluded.team,
            deduction_points = excluded.deduction_points,
            baseline_points = excluded.baseline_points,
            override_pts = excluded.override_pts,
            baseline_p = excluded.baseline_p,
            baseline_w = excluded.baseline_w,
            baseline_d = excluded.baseline_d,
            baseline_l = excluded.baseline_l,
            baseline_gf = excluded.baseline_gf,
            baseline_ga = excluded.baseline_ga,
            deduction_reason = excluded.deduction_reason,
            notes = excluded.notes,
            updated_at = excluded.updated_at
        """,
        (
            key,
            comp,
            tm,
            deduction_points,
            baseline_points,
            override_val,
            baseline_p,
            baseline_w,
            baseline_d,
            baseline_l,
            baseline_gf,
            baseline_ga,
            reason,
            notes_text,
            now,
            created_at,
        ),
    )
    return {
        "storage_key": key,
        "competition": comp,
        "team": tm,
        "deduction_points": deduction_points,
        "baseline_points": baseline_points,
        "override_pts": override_val,
        "baseline_p": baseline_p,
        "baseline_w": baseline_w,
        "baseline_d": baseline_d,
        "baseline_l": baseline_l,
        "baseline_gf": baseline_gf,
        "baseline_ga": baseline_ga,
        "deduction_reason": reason,
        "notes": notes_text,
        "updated_at": now,
        "created_at": created_at,
    }


def save_points_adjustment(
    competition: str,
    team: str,
    deduction_points: int = 0,
    baseline_points: int = 0,
    override_pts: Optional[int] = None,
    baseline_p: int = 0,
    baseline_w: int = 0,
    baseline_d: int = 0,
    baseline_l: int = 0,
    baseline_gf: int = 0,
    baseline_ga: int = 0,
    deduction_reason: str = "",
    notes: str = "",
    db_path: Optional[Path] = None,
) -> dict:
    """Upsert a team points adjustment / deduction row into SQLite and sync to JSON backup."""
    ensure_store(db_path)
    with _WRITE_LOCK:
        conn = _open_ready(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            result = _save_points_adjustment_conn(
                conn,
                competition=competition,
                team=team,
                deduction_points=deduction_points,
                baseline_points=baseline_points,
                override_pts=override_pts,
                baseline_p=baseline_p,
                baseline_w=baseline_w,
                baseline_d=baseline_d,
                baseline_l=baseline_l,
                baseline_gf=baseline_gf,
                baseline_ga=baseline_ga,
                deduction_reason=deduction_reason,
                notes=notes,
            )
            _durable_commit(conn)
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
    try:
        dump_points_adjustments_json(db_path)
    except Exception as exc:
        print(f"[sqlite-store] dump points adjustments JSON warning: {exc}")
    return result


def get_points_adjustment(
    competition: str,
    team: str,
    db_path: Optional[Path] = None,
) -> Optional[dict]:
    """Fetch points adjustment for a competition and team if present."""
    comp = str(competition or "").strip()
    tm = str(team or "").strip()
    if not comp or not tm:
        return None
    key = points_adjustment_storage_key(comp, tm)
    ensure_store(db_path)
    conn = _open_ready(db_path)
    try:
        row = conn.execute(
            f"""
            SELECT storage_key, competition, team,
                   deduction_points, baseline_points, override_pts,
                   baseline_p, baseline_w, baseline_d, baseline_l, baseline_gf, baseline_ga,
                   deduction_reason, notes, updated_at, created_at
            FROM {_POINTS_ADJ_TABLE}
            WHERE storage_key = ?
            """,
            (key,),
        ).fetchone()
        if not row:
            return None
        return dict(row)
    finally:
        conn.close()


def load_all_points_adjustments(
    competition: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> list[dict]:
    """Load points adjustments, optionally filtered by competition."""
    ensure_store(db_path)
    conn = _open_ready(db_path)
    try:
        if competition and str(competition).strip():
            c = str(competition).strip()
            rows = conn.execute(
                f"""
                SELECT storage_key, competition, team,
                       deduction_points, baseline_points, override_pts,
                       baseline_p, baseline_w, baseline_d, baseline_l, baseline_gf, baseline_ga,
                       deduction_reason, notes, updated_at, created_at
                FROM {_POINTS_ADJ_TABLE}
                WHERE competition = ? OR LOWER(competition) = LOWER(?)
                ORDER BY competition ASC, team ASC
                """,
                (c, c),
            ).fetchall()
        else:
            rows = conn.execute(
                f"""
                SELECT storage_key, competition, team,
                       deduction_points, baseline_points, override_pts,
                       baseline_p, baseline_w, baseline_d, baseline_l, baseline_gf, baseline_ga,
                       deduction_reason, notes, updated_at, created_at
                FROM {_POINTS_ADJ_TABLE}
                ORDER BY competition ASC, team ASC
                """
            ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def load_untouched_upcoming_rows(source: str, synced_since: str, from_date: str,
                                 db_path: Optional[Path] = None) -> list[dict]:
    """``source`` rows dated ``from_date``+ not rewritten since ``synced_since``.

    Returns ``{storage_key, match_date_iso, competition, home_team, away_team,
    schedule_only}`` for the caller to decide which are superseded.
    """
    ensure_store(db_path)
    conn = _open_ready(db_path)
    try:
        rows = conn.execute(
            f"""
            SELECT storage_key, match_date_iso, competition, home_team, away_team,
                   json_extract(payload_json, '$.schedule_only') AS schedule_only,
                   json_extract(payload_json, '$.has_prediction') AS has_prediction
            FROM {_UPCOMING_TABLE}
            WHERE source = ? AND match_date_iso >= ? AND updated_at < ?
            """,
            (str(source), str(from_date)[:10], str(synced_since)),
        ).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]


def delete_upcoming_rows(storage_keys: Iterable[str], db_path: Optional[Path] = None) -> int:
    """Delete ``upcoming_games`` rows by storage key."""
    keys = [str(k) for k in (storage_keys or []) if k]
    if not keys:
        return 0
    ensure_store(db_path)
    with _WRITE_LOCK:
        conn = _open_ready(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            deleted = 0
            for k in keys:
                deleted += int(conn.execute(f"DELETE FROM {_UPCOMING_TABLE} WHERE storage_key = ?", (k,)).rowcount or 0)
            _durable_commit(conn)
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
    return deleted


UPCOMING_RETENTION_DAYS = 35


def prune_stale_upcoming_games(
    before_date: Optional[str] = None,
    *,
    retention_days: int = UPCOMING_RETENTION_DAYS,
    db_path: Optional[Path] = None,
) -> int:
    """Delete ``upcoming_games`` rows dated before ``before_date``.

    Default cutoff: today (UTC) minus ``retention_days`` (35, so the 30-day
    look-back of ``/api/upcoming/<mode>?window=4week`` keeps its rows).
    Finished games live in ``past_games``; nothing else pruned these, so
    the table kept every fixture ever predicted (1,336 played games were
    still ``status = upcoming``). Returns the number of deleted rows.
    """
    cutoff = str(before_date or "").strip()[:10]
    if not cutoff:
        cutoff = (datetime.now(timezone.utc).date() - timedelta(days=int(retention_days))).isoformat()
    ensure_store(db_path)
    with _WRITE_LOCK:
        conn = _open_ready(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                f"DELETE FROM {_UPCOMING_TABLE} WHERE match_date_iso IS NOT NULL "
                f"AND match_date_iso != '' AND match_date_iso < ?",
                (cutoff,),
            )
            deleted = int(cur.rowcount or 0)
            _durable_commit(conn)
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
    return deleted


def delete_points_adjustment(
    competition: str,
    team: str,
    db_path: Optional[Path] = None,
) -> bool:
    """Delete points adjustment by competition and team name."""
    comp = str(competition or "").strip()
    tm = str(team or "").strip()
    if not comp or not tm:
        return False
    key = points_adjustment_storage_key(comp, tm)
    return delete_points_adjustment_by_key(key, db_path=db_path)


def delete_points_adjustment_by_key(
    storage_key: str,
    db_path: Optional[Path] = None,
) -> bool:
    """Delete points adjustment by storage key."""
    key = str(storage_key or "").strip().lower()
    if not key:
        return False
    ensure_store(db_path)
    with _WRITE_LOCK:
        conn = _open_ready(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                f"DELETE FROM {_POINTS_ADJ_TABLE} WHERE storage_key = ?",
                (key,),
            )
            deleted = cur.rowcount > 0
            _durable_commit(conn)
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
    if deleted:
        try:
            dump_points_adjustments_json(db_path)
        except Exception:
            pass
    return deleted


def dump_points_adjustments_json(db_path: Optional[Path] = None) -> None:
    """Persist all active adjustments from SQLite to backup JSON."""
    rows = load_all_points_adjustments(db_path=db_path)
    path = _points_adjustments_json()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(".tmp")
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(rows, f, indent=2, ensure_ascii=False)
    tmp_path.replace(path)


def cleanup_canonical_team_names(db_path: Optional[Path] = None) -> dict:
    """Normalize and re-canonicalize home_team/away_team in upcoming_games, past_games, live_score_history.

    Deduplicates fixtures where raw aliases (e.g. 'Derby County' or 'Newcastle United')
    caused split rows instead of resolving to canonical names ('Derby', 'Newcastle').
    """
    import sys as _sys, os as _os
    _website_dir = _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), "Website")
    if _website_dir not in _sys.path:
        _sys.path.insert(0, _website_dir)
    from competition_rules import canonical_team_name, make_match_sync_key

    ensure_store(db_path)
    totals = {"upcoming_updated": 0, "past_updated": 0, "live_updated": 0}
    with _WRITE_LOCK:
        conn = _open_ready(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            # 1. Clean upcoming_games
            rows = conn.execute(
                f"SELECT storage_key, match_date_iso, competition, home_team, away_team, prediction_key, source, status, payload_json FROM {_UPCOMING_TABLE}"
            ).fetchall()
            for key, date_iso, comp, home, away, pred_key, src, status, payload_raw in rows:
                c_home = canonical_team_name(home, comp) or home
                c_away = canonical_team_name(away, comp) or away
                if c_home == home and c_away == away:
                    continue
                try:
                    payload = json.loads(payload_raw) if payload_raw else {}
                except Exception:
                    payload = {}
                payload["home_team"] = c_home
                payload["away_team"] = c_away
                payload["canonical_home_team"] = c_home
                payload["canonical_away_team"] = c_away
                if "display_home_team" in payload and payload["display_home_team"] == home:
                    payload["display_home_team"] = c_home
                if "display_away_team" in payload and payload["display_away_team"] == away:
                    payload["display_away_team"] = c_away
                date_for_sync = payload.get("match_datetime_et") or payload.get("match_datetime_utc") or payload.get("match_date_iso") or date_iso or ""
                payload["sync_key"] = make_match_sync_key(date_for_sync, comp, c_home, c_away)
                new_key = past_game_storage_key(payload) or key
                new_payload_json = _json_dumps(payload)

                if new_key == key:
                    conn.execute(
                        f"UPDATE {_UPCOMING_TABLE} SET home_team = ?, away_team = ?, payload_json = ? WHERE storage_key = ?",
                        (c_home, c_away, new_payload_json, key),
                    )
                else:
                    existing = conn.execute(
                        f"SELECT 1 FROM {_UPCOMING_TABLE} WHERE storage_key = ?",
                        (new_key,),
                    ).fetchone()
                    if existing:
                        conn.execute(
                            f"DELETE FROM {_UPCOMING_TABLE} WHERE storage_key = ?",
                            (key,),
                        )
                    else:
                        conn.execute(
                            f"UPDATE {_UPCOMING_TABLE} SET storage_key = ?, home_team = ?, away_team = ?, payload_json = ? WHERE storage_key = ?",
                            (new_key, c_home, c_away, new_payload_json, key),
                        )
                totals["upcoming_updated"] += 1

            # 2. Clean past_games
            past_rows = conn.execute(
                f"SELECT storage_key, match_date_iso, competition, home_team, away_team, payload_json FROM {_PAST_TABLE}"
            ).fetchall()
            for key, date_iso, comp, home, away, payload_raw in past_rows:
                c_home = canonical_team_name(home, comp) or home
                c_away = canonical_team_name(away, comp) or away
                if c_home == home and c_away == away:
                    continue
                try:
                    payload = json.loads(payload_raw) if payload_raw else {}
                except Exception:
                    payload = {}
                payload["home_team"] = c_home
                payload["away_team"] = c_away
                payload["canonical_home_team"] = c_home
                payload["canonical_away_team"] = c_away
                new_key = past_game_storage_key(payload) or key
                new_payload_json = _json_dumps(payload)
                if new_key == key:
                    conn.execute(
                        f"UPDATE {_PAST_TABLE} SET home_team = ?, away_team = ?, payload_json = ? WHERE storage_key = ?",
                        (c_home, c_away, new_payload_json, key),
                    )
                else:
                    existing = conn.execute(
                        f"SELECT 1 FROM {_PAST_TABLE} WHERE storage_key = ?",
                        (new_key,),
                    ).fetchone()
                    if existing:
                        conn.execute(
                            f"DELETE FROM {_PAST_TABLE} WHERE storage_key = ?",
                            (key,),
                        )
                    else:
                        conn.execute(
                            f"UPDATE {_PAST_TABLE} SET storage_key = ?, home_team = ?, away_team = ?, payload_json = ? WHERE storage_key = ?",
                            (new_key, c_home, c_away, new_payload_json, key),
                        )
                totals["past_updated"] += 1

            # 3. Clean live_score_history
            live_rows = conn.execute(
                f"SELECT storage_key, game_date, competition, home_team, away_team, payload_json FROM {_LIVE_TABLE}"
            ).fetchall()
            for key, date_iso, comp, home, away, payload_raw in live_rows:
                c_home = canonical_team_name(home, comp) or home
                c_away = canonical_team_name(away, comp) or away
                if c_home == home and c_away == away:
                    continue
                try:
                    payload = json.loads(payload_raw) if payload_raw else {}
                except Exception:
                    payload = {}
                payload["home_team"] = c_home
                payload["away_team"] = c_away
                payload["canonical_home_team"] = c_home
                payload["canonical_away_team"] = c_away
                new_payload_json = _json_dumps(payload)
                conn.execute(
                    f"UPDATE {_LIVE_TABLE} SET home_team = ?, away_team = ?, payload_json = ? WHERE storage_key = ?",
                    (c_home, c_away, new_payload_json, key),
                )
                totals["live_updated"] += 1

            _durable_commit(conn)
            return totals
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# League Projection History & Weekly Snapshot Storage
# ---------------------------------------------------------------------------

def save_league_projection_snapshot(
    competition: str,
    season: str = "",
    winner_odds: Optional[list | dict] = None,
    table_rows: Optional[list] = None,
    matchweek: Optional[int] = None,
    snapshot_date: Optional[str] = None,
    snapshot_type: str = "refresh",
    db_path: Optional[Path] = None,
) -> bool:
    """Save a weekly or pipeline refresh snapshot of projected standings and winner odds.

    Idempotent per (competition, season, snapshot_date): updates existing row
    if a snapshot already exists for that calendar date.
    """
    comp = str(competition or "").strip()
    if not comp:
        return False

    if not snapshot_date:
        snapshot_date = date.today().isoformat()
    else:
        snapshot_date = str(snapshot_date)[:10]

    season_str = str(season or "").strip() or "active"
    odds_json = json.dumps(winner_odds or [], ensure_ascii=False, default=str, separators=(",", ":"))
    table_json = json.dumps(table_rows or [], ensure_ascii=False, default=str, separators=(",", ":"))
    now_utc = _utc_now()

    ensure_store(db_path)
    with _WRITE_LOCK:
        conn = _open_ready(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                f"""
                SELECT id FROM {_LEAGUE_PROJ_HIST_TABLE}
                WHERE competition = ? AND season = ? AND snapshot_date = ?
                LIMIT 1
                """,
                (comp, season_str, snapshot_date),
            )
            existing = cur.fetchone()
            if existing:
                conn.execute(
                    f"""
                    UPDATE {_LEAGUE_PROJ_HIST_TABLE}
                    SET snapshot_type = ?, matchweek = ?, winner_odds_json = ?, table_snapshot_json = ?, created_at = ?
                    WHERE id = ?
                    """,
                    (snapshot_type, matchweek, odds_json, table_json, now_utc, existing[0]),
                )
            else:
                conn.execute(
                    f"""
                    INSERT INTO {_LEAGUE_PROJ_HIST_TABLE} (
                        competition, season, snapshot_date, snapshot_type, matchweek,
                        winner_odds_json, table_snapshot_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (comp, season_str, snapshot_date, snapshot_type, matchweek, odds_json, table_json, now_utc),
                )
            _durable_commit(conn)
            return True
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            return False
        finally:
            conn.close()


def load_previous_projection_snapshot(
    competition: str,
    before_date: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> Optional[dict]:
    """Return the most recent league projection snapshot strictly before before_date (default: today)."""
    comp = str(competition or "").strip()
    if not comp:
        return None
    cutoff = str(before_date)[:10] if before_date else date.today().isoformat()

    ensure_store(db_path)
    conn = _open_ready(db_path)
    try:
        row = conn.execute(
            f"""
            SELECT id, competition, season, snapshot_date, snapshot_type, matchweek,
                   winner_odds_json, table_snapshot_json, created_at
            FROM {_LEAGUE_PROJ_HIST_TABLE}
            WHERE competition = ? AND snapshot_date < ?
            ORDER BY snapshot_date DESC, id DESC
            LIMIT 1
            """,
            (comp, cutoff),
        ).fetchone()

        if not row:
            alt_comp = comp.split("/")[-1] if "/" in comp else comp
            if alt_comp != comp:
                row = conn.execute(
                    f"""
                    SELECT id, competition, season, snapshot_date, snapshot_type, matchweek,
                           winner_odds_json, table_snapshot_json, created_at
                    FROM {_LEAGUE_PROJ_HIST_TABLE}
                    WHERE competition LIKE ? AND snapshot_date < ?
                    ORDER BY snapshot_date DESC, id DESC
                    LIMIT 1
                    """,
                    (f"%{alt_comp}%", cutoff),
                ).fetchone()

        if not row:
            return None

        winner_odds = []
        try:
            winner_odds = json.loads(row["winner_odds_json"])
        except Exception:
            pass

        table_rows = []
        try:
            table_rows = json.loads(row["table_snapshot_json"])
        except Exception:
            pass

        return {
            "id": row["id"],
            "competition": row["competition"],
            "season": row["season"],
            "snapshot_date": row["snapshot_date"],
            "snapshot_type": row["snapshot_type"],
            "matchweek": row["matchweek"],
            "winner_odds": winner_odds,
            "table": table_rows,
            "created_at": row["created_at"],
        }
    except Exception:
        return None
    finally:
        conn.close()


def load_projection_history_series(
    competition: str,
    limit: int = 10,
    db_path: Optional[Path] = None,
) -> list[dict]:
    """Return chronological series of projection snapshots for a competition."""
    comp = str(competition or "").strip()
    if not comp:
        return []
    ensure_store(db_path)
    conn = _open_ready(db_path)
    try:
        rows = conn.execute(
            f"""
            SELECT id, competition, season, snapshot_date, snapshot_type, matchweek,
                   winner_odds_json, table_snapshot_json, created_at
            FROM {_LEAGUE_PROJ_HIST_TABLE}
            WHERE competition = ?
            ORDER BY snapshot_date DESC, id DESC
            LIMIT ?
            """,
            (comp, max(1, int(limit))),
        ).fetchall()
        result = []
        for row in reversed(rows):
            w = []
            try:
                w = json.loads(row["winner_odds_json"])
            except Exception:
                pass
            t = []
            try:
                t = json.loads(row["table_snapshot_json"])
            except Exception:
                pass
            result.append({
                "id": row["id"],
                "competition": row["competition"],
                "season": row["season"],
                "snapshot_date": row["snapshot_date"],
                "snapshot_type": row["snapshot_type"],
                "matchweek": row["matchweek"],
                "winner_odds": w,
                "table": t,
                "created_at": row["created_at"],
            })
        return result
    except Exception:
        return []
    finally:
        conn.close()



def save_accuracy_snapshot(snapshot_date: str, rows: list[dict], db_path: Optional[Path] = None) -> int:
    """Upsert accuracy rows (``competition``, ``window``, ``n``, metrics) for one date."""
    if not rows:
        return 0
    ensure_store(db_path)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with _WRITE_LOCK:
        conn = _open_ready(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            for r in rows:
                conn.execute(
                    f"""
                    INSERT INTO {_ACCURACY_HIST_TABLE}
                        (snapshot_date, competition, window, n, hit_rate, brier, log_loss, rps,
                         draw_pred, draw_actual, metrics_json, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(snapshot_date, competition, window) DO UPDATE SET
                        n = excluded.n, hit_rate = excluded.hit_rate, brier = excluded.brier,
                        log_loss = excluded.log_loss, rps = excluded.rps,
                        draw_pred = excluded.draw_pred, draw_actual = excluded.draw_actual,
                        metrics_json = excluded.metrics_json, created_at = excluded.created_at
                    """,
                    (
                        str(snapshot_date)[:10], str(r.get("competition") or "ALL"), str(r.get("window") or ""),
                        int(r.get("n") or 0), r.get("hit_rate"), r.get("brier"), r.get("log_loss"), r.get("rps"),
                        r.get("draw_pred"), r.get("draw_actual"),
                        json.dumps({k: v for k, v in r.items() if k not in {"competition", "window"}}, default=str),
                        now,
                    ),
                )
            _durable_commit(conn)
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
    return len(rows)


def load_accuracy_history(
    competition: str = "ALL",
    window: str = "30d",
    *,
    limit: int = 120,
    db_path: Optional[Path] = None,
) -> list[dict]:
    """Accuracy snapshots for one competition / window, oldest first."""
    ensure_store(db_path)
    conn = _open_ready(db_path)
    try:
        rows = conn.execute(
            f"""
            SELECT snapshot_date, competition, window, n, hit_rate, brier, log_loss, rps, draw_pred, draw_actual
            FROM {_ACCURACY_HIST_TABLE}
            WHERE competition = ? AND window = ?
            ORDER BY snapshot_date DESC
            LIMIT ?
            """,
            (str(competition or "ALL"), str(window or "30d"), int(limit)),
        ).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in reversed(rows)]
