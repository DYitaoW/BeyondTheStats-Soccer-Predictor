"""SQLite store for NFL history. Does not open the soccer ``bts_store.db``."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Iterable, Optional

from nfl.paths import nfl_store_file

_SCHEMA = """
CREATE TABLE IF NOT EXISTS nfl_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS nfl_sources (
    source_key TEXT PRIMARY KEY,
    url TEXT NOT NULL,
    etag TEXT,
    last_modified TEXT,
    sha256 TEXT,
    bytes INTEGER,
    fetched_at TEXT,
    row_count INTEGER
);
CREATE TABLE IF NOT EXISTS nfl_games (
    game_id TEXT PRIMARY KEY,
    season INTEGER NOT NULL,
    week INTEGER,
    game_type TEXT,
    gameday TEXT,
    home_team TEXT NOT NULL,
    away_team TEXT NOT NULL,
    home_score INTEGER,
    away_score INTEGER,
    home_rest INTEGER,
    away_rest INTEGER,
    espn_id TEXT,
    home_qb_id TEXT,
    away_qb_id TEXT,
    home_qb_name TEXT,
    away_qb_name TEXT,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_nfl_games_season ON nfl_games(season, week);
CREATE INDEX IF NOT EXISTS idx_nfl_games_gameday ON nfl_games(gameday);
CREATE TABLE IF NOT EXISTS nfl_team_week (
    game_id TEXT NOT NULL,
    team TEXT NOT NULL,
    season INTEGER NOT NULL,
    week INTEGER,
    season_type TEXT,
    opponent_team TEXT,
    payload_json TEXT NOT NULL,
    PRIMARY KEY (game_id, team)
);
CREATE INDEX IF NOT EXISTS idx_nfl_team_week_season ON nfl_team_week(season, week);
CREATE TABLE IF NOT EXISTS nfl_player_week (
    player_id TEXT NOT NULL,
    game_id TEXT NOT NULL,
    season INTEGER NOT NULL,
    week INTEGER,
    season_type TEXT,
    team TEXT,
    player_name TEXT,
    position TEXT,
    payload_json TEXT NOT NULL,
    PRIMARY KEY (player_id, game_id)
);
CREATE INDEX IF NOT EXISTS idx_nfl_player_week_season ON nfl_player_week(season, week);
CREATE INDEX IF NOT EXISTS idx_nfl_player_week_player ON nfl_player_week(player_id);
CREATE INDEX IF NOT EXISTS idx_nfl_player_week_position ON nfl_player_week(position);
CREATE TABLE IF NOT EXISTS nfl_injuries (
    season INTEGER NOT NULL,
    week INTEGER NOT NULL,
    team TEXT NOT NULL,
    player_id TEXT NOT NULL,
    player_name TEXT,
    position TEXT,
    report_status TEXT,
    practice_status TEXT,
    payload_json TEXT NOT NULL,
    PRIMARY KEY (season, week, team, player_id)
);
CREATE INDEX IF NOT EXISTS idx_nfl_injuries_week ON nfl_injuries(season, week, team);
CREATE TABLE IF NOT EXISTS nfl_table_snapshots (
    season INTEGER NOT NULL,
    runs INTEGER NOT NULL,
    fingerprint TEXT NOT NULL,
    created_at TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    PRIMARY KEY (season, runs)
);
"""


def connect(db_path: Optional[Path] = None) -> sqlite3.Connection:
    path = Path(db_path) if db_path is not None else nfl_store_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(_SCHEMA)
    return conn


def get_meta(conn: sqlite3.Connection, key: str) -> Optional[str]:
    row = conn.execute("SELECT value FROM nfl_meta WHERE key = ?", (key,)).fetchone()
    return None if row is None else str(row["value"])


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO nfl_meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def get_source(conn: sqlite3.Connection, source_key: str) -> Optional[sqlite3.Row]:
    return conn.execute("SELECT * FROM nfl_sources WHERE source_key = ?", (source_key,)).fetchone()


def save_source(conn: sqlite3.Connection, source_key: str, **fields) -> None:
    conn.execute(
        """
        INSERT INTO nfl_sources(source_key, url, etag, last_modified, sha256, bytes, fetched_at, row_count)
        VALUES (:source_key, :url, :etag, :last_modified, :sha256, :bytes, :fetched_at, :row_count)
        ON CONFLICT(source_key) DO UPDATE SET
            url = excluded.url,
            etag = excluded.etag,
            last_modified = excluded.last_modified,
            sha256 = excluded.sha256,
            bytes = excluded.bytes,
            fetched_at = excluded.fetched_at,
            row_count = excluded.row_count
        """,
        {
            "source_key": source_key,
            "url": fields.get("url") or "",
            "etag": fields.get("etag"),
            "last_modified": fields.get("last_modified"),
            "sha256": fields.get("sha256"),
            "bytes": fields.get("bytes"),
            "fetched_at": fields.get("fetched_at"),
            "row_count": fields.get("row_count"),
        },
    )


def _int_or_none(value) -> Optional[int]:
    if value is None:
        return None
    text = str(value).strip()
    if text == "" or text.lower() in {"na", "nan", "none", "null"}:
        return None
    try:
        return int(float(text))
    except ValueError:
        return None


def upsert_games(conn: sqlite3.Connection, rows: Iterable[dict]) -> int:
    payload = []
    for row in rows:
        game_id = str(row.get("game_id") or "").strip()
        if not game_id:
            continue
        payload.append(
            (
                game_id,
                _int_or_none(row.get("season")),
                _int_or_none(row.get("week")),
                str(row.get("game_type") or ""),
                str(row.get("gameday") or ""),
                str(row.get("home_team") or ""),
                str(row.get("away_team") or ""),
                _int_or_none(row.get("home_score")),
                _int_or_none(row.get("away_score")),
                _int_or_none(row.get("home_rest")),
                _int_or_none(row.get("away_rest")),
                str(row.get("espn") or row.get("espn_id") or ""),
                str(row.get("home_qb_id") or ""),
                str(row.get("away_qb_id") or ""),
                str(row.get("home_qb_name") or ""),
                str(row.get("away_qb_name") or ""),
                json.dumps(row, default=str),
            )
        )
    conn.executemany(
        """
        INSERT INTO nfl_games(
            game_id, season, week, game_type, gameday, home_team, away_team,
            home_score, away_score, home_rest, away_rest, espn_id,
            home_qb_id, away_qb_id, home_qb_name, away_qb_name, payload_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(game_id) DO UPDATE SET
            season = excluded.season,
            week = excluded.week,
            game_type = excluded.game_type,
            gameday = excluded.gameday,
            home_team = excluded.home_team,
            away_team = excluded.away_team,
            home_score = excluded.home_score,
            away_score = excluded.away_score,
            home_rest = excluded.home_rest,
            away_rest = excluded.away_rest,
            espn_id = excluded.espn_id,
            home_qb_id = excluded.home_qb_id,
            away_qb_id = excluded.away_qb_id,
            home_qb_name = excluded.home_qb_name,
            away_qb_name = excluded.away_qb_name,
            payload_json = excluded.payload_json
        """,
        payload,
    )
    return len(payload)


def upsert_team_weeks(conn: sqlite3.Connection, rows: Iterable[dict]) -> int:
    payload = []
    for row in rows:
        game_id = str(row.get("game_id") or "").strip()
        team = str(row.get("team") or "").strip()
        if not game_id or not team:
            continue
        payload.append(
            (
                game_id,
                team,
                _int_or_none(row.get("season")),
                _int_or_none(row.get("week")),
                str(row.get("season_type") or ""),
                str(row.get("opponent_team") or ""),
                json.dumps(row, default=str),
            )
        )
    conn.executemany(
        """
        INSERT INTO nfl_team_week(game_id, team, season, week, season_type, opponent_team, payload_json)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(game_id, team) DO UPDATE SET
            season = excluded.season,
            week = excluded.week,
            season_type = excluded.season_type,
            opponent_team = excluded.opponent_team,
            payload_json = excluded.payload_json
        """,
        payload,
    )
    return len(payload)


def upsert_player_weeks(conn: sqlite3.Connection, rows: Iterable[dict]) -> int:
    payload = []
    for row in rows:
        player_id = str(row.get("player_id") or "").strip()
        game_id = str(row.get("game_id") or "").strip()
        if not player_id or not game_id:
            continue
        payload.append(
            (
                player_id,
                game_id,
                _int_or_none(row.get("season")),
                _int_or_none(row.get("week")),
                str(row.get("season_type") or ""),
                str(row.get("team") or ""),
                str(row.get("player_display_name") or row.get("player_name") or ""),
                str(row.get("position") or ""),
                json.dumps(row, default=str),
            )
        )
    conn.executemany(
        """
        INSERT INTO nfl_player_week(
            player_id, game_id, season, week, season_type, team, player_name, position, payload_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(player_id, game_id) DO UPDATE SET
            season = excluded.season,
            week = excluded.week,
            season_type = excluded.season_type,
            team = excluded.team,
            player_name = excluded.player_name,
            position = excluded.position,
            payload_json = excluded.payload_json
        """,
        payload,
    )
    return len(payload)


def upsert_injuries(conn: sqlite3.Connection, rows: Iterable[dict]) -> int:
    payload = []
    for row in rows:
        player_id = str(row.get("gsis_id") or row.get("player_id") or "").strip()
        team = str(row.get("team") or "").strip()
        season = _int_or_none(row.get("season"))
        week = _int_or_none(row.get("week"))
        if not player_id or not team or season is None or week is None:
            continue
        payload.append(
            (
                season,
                week,
                team,
                player_id,
                str(row.get("full_name") or ""),
                str(row.get("position") or ""),
                str(row.get("report_status") or ""),
                str(row.get("practice_status") or ""),
                json.dumps(row, default=str),
            )
        )
    conn.executemany(
        """
        INSERT INTO nfl_injuries(
            season, week, team, player_id, player_name, position, report_status, practice_status, payload_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(season, week, team, player_id) DO UPDATE SET
            player_name = excluded.player_name,
            position = excluded.position,
            report_status = excluded.report_status,
            practice_status = excluded.practice_status,
            payload_json = excluded.payload_json
        """,
        payload,
    )
    return len(payload)


def save_table_snapshot(
    conn: sqlite3.Connection,
    *,
    season: int,
    runs: int,
    fingerprint: str,
    created_at: str,
    payload: dict,
) -> None:
    conn.execute(
        """
        INSERT INTO nfl_table_snapshots(season, runs, fingerprint, created_at, payload_json)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(season, runs) DO UPDATE SET
            fingerprint = excluded.fingerprint,
            created_at = excluded.created_at,
            payload_json = excluded.payload_json
        """,
        (int(season), int(runs), fingerprint, created_at, json.dumps(payload)),
    )
    conn.commit()


def load_latest_table_snapshot(
    conn: sqlite3.Connection,
    *,
    season: int,
    fingerprint: Optional[str] = None,
) -> Optional[dict]:
    if fingerprint:
        row = conn.execute(
            """
            SELECT payload_json FROM nfl_table_snapshots
            WHERE season = ? AND fingerprint = ?
            ORDER BY created_at DESC
            LIMIT 1
            """,
            (int(season), fingerprint),
        ).fetchone()
    else:
        row = conn.execute(
            """
            SELECT payload_json FROM nfl_table_snapshots
            WHERE season = ?
            ORDER BY created_at DESC
            LIMIT 1
            """,
            (int(season),),
        ).fetchone()
    if row is None:
        return None
    try:
        payload = json.loads(row["payload_json"])
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


def load_table_snapshot(conn: sqlite3.Connection, *, season: int, runs: int, fingerprint: str) -> Optional[dict]:
    row = conn.execute(
        """
        SELECT payload_json FROM nfl_table_snapshots
        WHERE season = ? AND runs = ? AND fingerprint = ?
        """,
        (int(season), int(runs), fingerprint),
    ).fetchone()
    if row is None:
        return None
    try:
        payload = json.loads(row["payload_json"])
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


def table_counts(conn: sqlite3.Connection) -> dict:
    counts = {}
    for table in ("nfl_games", "nfl_team_week", "nfl_player_week", "nfl_injuries", "nfl_sources"):
        counts[table] = int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
    return counts


def load_games(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM nfl_games ORDER BY gameday, game_id"
    ).fetchall()
    return [dict(row) for row in rows]


def load_team_week_index(conn: sqlite3.Connection) -> dict[tuple[str, str], dict]:
    index = {}
    for row in conn.execute("SELECT game_id, team, payload_json FROM nfl_team_week"):
        try:
            payload = json.loads(row["payload_json"])
        except json.JSONDecodeError:
            payload = {}
        index[(row["game_id"], row["team"])] = payload
    return index


def load_qb_week_index(conn: sqlite3.Connection) -> dict[tuple[str, str], list[dict]]:
    """QB box scores keyed by (game_id, team)."""
    index: dict[tuple[str, str], list[dict]] = {}
    rows = conn.execute(
        """
        SELECT player_id, game_id, season, week, team, player_name, payload_json
        FROM nfl_player_week
        WHERE position = 'QB'
        """
    )
    for row in rows:
        try:
            payload = json.loads(row["payload_json"])
        except json.JSONDecodeError:
            payload = {}
        index.setdefault((row["game_id"], row["team"]), []).append(
            {
                "player_id": row["player_id"],
                "player_name": row["player_name"],
                "season": row["season"],
                "week": row["week"],
                "attempts": payload.get("attempts"),
                "passing_epa": payload.get("passing_epa"),
                "passing_yards": payload.get("passing_yards"),
            }
        )
    return index


def load_injury_index(conn: sqlite3.Connection) -> dict[tuple[int, int, str, str], str]:
    index = {}
    for row in conn.execute(
        "SELECT season, week, team, player_id, report_status FROM nfl_injuries"
    ):
        index[(int(row["season"]), int(row["week"]), row["team"], row["player_id"])] = str(row["report_status"] or "")
    return index
