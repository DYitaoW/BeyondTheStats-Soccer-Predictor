"""Download nflverse release files with certificate verification."""
from __future__ import annotations

import hashlib
import ssl
import urllib.error
import urllib.request
from pathlib import Path
from typing import Optional

SCHEDULES_URL = "https://github.com/nflverse/nflverse-data/releases/download/schedules/games.csv"
TEAM_WEEK_URL = (
    "https://github.com/nflverse/nflverse-data/releases/download/stats_team/stats_team_week_{season}.csv"
)
PLAYER_WEEK_URL = (
    "https://github.com/nflverse/nflverse-data/releases/download/stats_player/stats_player_week_{season}.csv"
)
INJURY_URL = (
    "https://github.com/nflverse/nflverse-data/releases/download/injuries/injuries_{season}.csv"
)

ROSTER_URL = (
    "https://github.com/nflverse/nflverse-data/releases/download/weekly_rosters/roster_weekly_{season}.csv"
)
# Weekly rosters before 2016 are incomplete and list many players as on reserve
# in weeks they played, so they are not loaded.
ROSTER_FIRST_SEASON = 2016

_USER_AGENT = "BeyondTheStats-NFL/1.0"


def _ssl_context() -> ssl.SSLContext:
    try:
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def _request(url: str, method: str = "GET", headers: Optional[dict] = None) -> urllib.request.Request:
    req = urllib.request.Request(url, method=method, headers={"User-Agent": _USER_AGENT})
    for key, value in (headers or {}).items():
        if value:
            req.add_header(key, value)
    return req


def head_source(url: str, timeout: int = 60) -> dict:
    req = _request(url, method="HEAD")
    with urllib.request.urlopen(req, timeout=timeout, context=_ssl_context()) as resp:
        return {
            "status": getattr(resp, "status", 200),
            "etag": resp.headers.get("ETag"),
            "last_modified": resp.headers.get("Last-Modified"),
            "bytes": _content_length(resp.headers.get("Content-Length")),
        }


def download_source(
    url: str,
    dest: Path,
    *,
    etag: Optional[str] = None,
    timeout: int = 180,
) -> dict:
    """Download ``url`` to ``dest``. Returns metadata. ``unchanged`` is True on HTTP 304."""
    headers = {}
    if etag:
        headers["If-None-Match"] = etag
    req = _request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_ssl_context()) as resp:
            dest.parent.mkdir(parents=True, exist_ok=True)
            digest = hashlib.sha256()
            size = 0
            tmp = dest.with_suffix(dest.suffix + ".part")
            with tmp.open("wb") as handle:
                while True:
                    chunk = resp.read(1024 * 256)
                    if not chunk:
                        break
                    handle.write(chunk)
                    digest.update(chunk)
                    size += len(chunk)
            tmp.replace(dest)
            return {
                "unchanged": False,
                "status": getattr(resp, "status", 200),
                "etag": resp.headers.get("ETag"),
                "last_modified": resp.headers.get("Last-Modified"),
                "sha256": digest.hexdigest(),
                "bytes": size,
                "path": str(dest),
            }
    except urllib.error.HTTPError as exc:
        if exc.code == 304:
            return {"unchanged": True, "status": 304, "etag": etag, "path": str(dest)}
        raise


def _content_length(value: Optional[str]) -> Optional[int]:
    if not value:
        return None
    try:
        return int(value)
    except ValueError:
        return None


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 256)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()
