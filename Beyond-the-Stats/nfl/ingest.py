"""Load nflverse schedules, team weeks, and player weeks into the NFL store.

A source is downloaded again only when it is missing locally or the remote
file changed. Completed seasons are not rewritten when the cached hash matches.
"""
from __future__ import annotations

import csv
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Optional
from zoneinfo import ZoneInfo

from nfl import download, store
from nfl.paths import nfl_cache_dir, nfl_store_file

FIRST_SEASON = 1999
_ET = ZoneInfo("America/New_York")

Downloader = Callable[..., dict]
HeadFn = Callable[[str], dict]


def current_nfl_season(now: Optional[datetime] = None) -> int:
    """NFL season year. January and February still belong to the previous season."""
    stamp = now or datetime.now(_ET)
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=_ET)
    local = stamp.astimezone(_ET)
    return local.year - 1 if local.month < 3 else local.year


def season_range(start: int = FIRST_SEASON, end: Optional[int] = None) -> list[int]:
    last = current_nfl_season() if end is None else int(end)
    return list(range(int(start), last + 1))


def _read_csv(path: Path) -> list[dict]:
    with path.open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def _now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _cache_path(source_key: str) -> Path:
    return nfl_cache_dir() / f"{source_key}.csv"


def refresh_source(
    conn,
    source_key: str,
    url: str,
    *,
    force: bool = False,
    downloader: Downloader = download.download_source,
    head: Optional[HeadFn] = download.head_source,
) -> dict:
    """Fetch one nflverse file when the store does not already have this version."""
    dest = _cache_path(source_key)
    previous = store.get_source(conn, source_key)
    remote = {}
    if head is not None and not force:
        try:
            remote = head(url) or {}
        except Exception as exc:
            remote = {"error": str(exc)}

    if (
        not force
        and previous is not None
        and dest.is_file()
        and previous["sha256"]
        and download.sha256_file(dest) == previous["sha256"]
        and remote
        and "error" not in remote
        and _remote_matches(previous, remote)
    ):
        return {
            "source_key": source_key,
            "action": "skipped",
            "rows": previous["row_count"],
            "path": str(dest),
        }

    etag = None if force or previous is None else previous["etag"]
    fetched = downloader(url, dest, etag=etag)
    if fetched.get("unchanged") and dest.is_file():
        return {
            "source_key": source_key,
            "action": "unchanged",
            "rows": None if previous is None else previous["row_count"],
            "path": str(dest),
        }
    if not dest.is_file():
        raise FileNotFoundError(f"NFL source {source_key} was not downloaded")
    digest = fetched.get("sha256") or download.sha256_file(dest)
    if (
        not force
        and previous is not None
        and previous["sha256"] == digest
        and previous["row_count"]
    ):
        store.save_source(
            conn,
            source_key,
            url=url,
            etag=fetched.get("etag") or (None if previous is None else previous["etag"]),
            last_modified=fetched.get("last_modified") or (None if previous is None else previous["last_modified"]),
            sha256=digest,
            bytes=fetched.get("bytes") or dest.stat().st_size,
            fetched_at=_now_utc(),
            row_count=previous["row_count"],
        )
        return {"source_key": source_key, "action": "unchanged", "rows": previous["row_count"], "path": str(dest)}

    rows = _read_csv(dest)
    return {
        "source_key": source_key,
        "action": "downloaded",
        "rows": rows,
        "path": str(dest),
        "meta": {
            "url": url,
            "etag": fetched.get("etag"),
            "last_modified": fetched.get("last_modified"),
            "sha256": digest,
            "bytes": fetched.get("bytes") or dest.stat().st_size,
            "fetched_at": _now_utc(),
            "row_count": len(rows),
        },
    }


def _remote_matches(previous, remote: dict) -> bool:
    if previous["etag"] and remote.get("etag") and previous["etag"] == remote.get("etag"):
        return True
    if (
        previous["last_modified"]
        and remote.get("last_modified")
        and previous["last_modified"] == remote.get("last_modified")
        and previous["bytes"]
        and remote.get("bytes")
        and int(previous["bytes"]) == int(remote["bytes"])
    ):
        return True
    return False


def ensure_historical_data(
    *,
    db_path: Optional[Path] = None,
    seasons: Optional[Iterable[int]] = None,
    include_players: bool = True,
    force: bool = False,
    downloader: Downloader = download.download_source,
    head: Optional[HeadFn] = download.head_source,
) -> dict:
    """Download missing or changed nflverse files and upsert them into SQLite."""
    season_list = list(seasons) if seasons is not None else season_range()
    conn = store.connect(db_path or nfl_store_file())
    summary = {"downloaded": [], "skipped": [], "unchanged": [], "rows": {}}
    try:
        schedule = refresh_source(
            conn,
            "schedules",
            download.SCHEDULES_URL,
            force=force,
            downloader=downloader,
            head=head,
        )
        _apply_refresh(conn, summary, schedule, kind="games")

        for season in season_list:
            team = refresh_source(
                conn,
                f"team_week_{season}",
                download.TEAM_WEEK_URL.format(season=season),
                force=force,
                downloader=downloader,
                head=head,
            )
            _apply_refresh(conn, summary, team, kind="team")
            if include_players:
                players = refresh_source(
                    conn,
                    f"player_week_{season}",
                    download.PLAYER_WEEK_URL.format(season=season),
                    force=force,
                    downloader=downloader,
                    head=head,
                )
                _apply_refresh(conn, summary, players, kind="player")
            try:
                injuries = refresh_source(
                    conn,
                    f"injuries_{season}",
                    download.INJURY_URL.format(season=season),
                    force=force,
                    downloader=downloader,
                    head=head,
                )
            except Exception as exc:
                summary.setdefault("missing", []).append(f"injuries_{season}")
                summary.setdefault("errors", {})[f"injuries_{season}"] = str(exc)
            else:
                _apply_refresh(conn, summary, injuries, kind="injury")
            if include_players and season >= download.ROSTER_FIRST_SEASON:
                try:
                    roster = refresh_source(
                        conn,
                        f"roster_{season}",
                        download.ROSTER_URL.format(season=season),
                        force=force,
                        downloader=downloader,
                        head=head,
                    )
                except Exception as exc:
                    summary.setdefault("missing", []).append(f"roster_{season}")
                    summary.setdefault("errors", {})[f"roster_{season}"] = str(exc)
                else:
                    _apply_refresh(conn, summary, roster, kind="roster")
        store.set_meta(conn, "last_ingest_utc", _now_utc())
        store.set_meta(conn, "seasons", ",".join(str(s) for s in season_list))
        conn.commit()
        summary["counts"] = store.table_counts(conn)
        summary["store"] = str(db_path or nfl_store_file())
        return summary
    finally:
        conn.close()


def _apply_refresh(conn, summary: dict, result: dict, *, kind: str) -> None:
    action = result["action"]
    summary[action if action in summary else "skipped"].append(result["source_key"])
    rows = result.get("rows")
    if not isinstance(rows, list):
        return
    if kind == "games":
        written = store.upsert_games(conn, rows)
    elif kind == "team":
        written = store.upsert_team_weeks(conn, rows)
    elif kind == "injury":
        written = store.upsert_injuries(conn, rows)
    elif kind == "roster":
        written = store.upsert_rosters(conn, rows)
    else:
        written = store.upsert_player_weeks(conn, rows)
    summary["rows"][result["source_key"]] = written
    meta = result.get("meta") or {}
    if meta:
        store.save_source(conn, result["source_key"], **meta)
        conn.commit()
