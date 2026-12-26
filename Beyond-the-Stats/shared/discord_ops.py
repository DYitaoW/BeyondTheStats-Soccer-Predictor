"""Discord ops notifications for backend lifecycle events.

Posts compact embeds when the backend starts or stops, when a daily /
manual pipeline refresh starts or finishes, and when the companion bot
notices the API is unreachable.

Delivery (first match wins for each configured destination):
- Incoming webhook: ``DISCORD_WEBHOOK_URL``
- Bot REST: ``DISCORD_BOT_TOKEN`` plus ``DISCORD_CHANNEL_ID`` and/or
  ``DISCORD_OPS_USER_ID`` (DM)

Notifications are a no-op when nothing is configured, when
``DISCORD_OPS_ENABLED=0``, or under the unittest runner unless
``BTS_DISCORD_OPS_ALLOW_IN_TESTS=1``. Delivery never raises into the
caller; failures are logged.
"""
from __future__ import annotations

import json
import logging
import os
import queue
import socket
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

LOG = logging.getLogger("discord.ops")

DISCORD_API = "https://discord.com/api/v10"
USER_AGENT = "BeyondTheStats-OpsBot (https://beyondthestatsapp.com, 1.0)"
ET = ZoneInfo("America/New_York")

_LEVEL_COLORS = {
    "info": 0x3498DB,
    "ok": 0x2ECC71,
    "warn": 0xF1C40F,
    "error": 0xE74C3C,
}

_SEND_TIMEOUT_S = 8.0
_QUEUE: queue.Queue[Optional[dict[str, Any]]] = queue.Queue()
_WORKER: Optional[threading.Thread] = None
_WORKER_LOCK = threading.Lock()
_ENV_LOADED = False
_SSL_READY = False
_AIOHTTP_PATCHED = False
_ORIGINAL_CREATE_DEFAULT_CONTEXT = ssl.create_default_context
_ORIGINAL_MAKE_SSL_CONTEXT = None
_ORIGINAL_TCP_CONNECTOR_INIT = None


def _truthy(raw: str, default: bool = False) -> bool:
    text = (raw or "").strip().lower()
    if not text:
        return default
    return text in {"1", "true", "yes", "on"}


def _project_dir() -> Path:
    return Path(__file__).resolve().parent.parent


def _existing_ca_files() -> list[str]:
    """Return readable CA bundles, preferring certifi and then OS stores."""
    candidates: list[str] = []
    try:
        import certifi

        candidates.append(certifi.where())
    except Exception:
        pass
    env_ca = (os.environ.get("SSL_CERT_FILE") or "").strip()
    if env_ca:
        candidates.append(env_ca)
    candidates.extend(
        (
            "/etc/ssl/cert.pem",
            "/private/etc/ssl/cert.pem",
            "/etc/ssl/certs/ca-certificates.crt",
            "/etc/pki/tls/certs/ca-bundle.crt",
        )
    )
    try:
        defaults = ssl.get_default_verify_paths()
        candidates.extend((defaults.cafile or "", defaults.openssl_cafile or ""))
    except Exception:
        pass
    found: list[str] = []
    seen: set[str] = set()
    for raw in candidates:
        path = (raw or "").strip()
        if not path or path in seen or not os.path.isfile(path):
            continue
        seen.add(path)
        found.append(path)
    return found


def _combined_ssl_context() -> ssl.SSLContext:
    files = _existing_ca_files()
    if not files:
        return _ORIGINAL_CREATE_DEFAULT_CONTEXT()
    ctx = _ORIGINAL_CREATE_DEFAULT_CONTEXT(cafile=files[0])
    for extra in files[1:]:
        try:
            ctx.load_verify_locations(cafile=extra)
        except Exception:
            continue
    try:
        ctx.set_alpn_protocols(("http/1.1",))
    except Exception:
        pass
    return ctx


def ensure_ssl_certs() -> str:
    """Point Python SSL at a real CA bundle so macOS can verify Discord HTTPS.

    The python.org macOS builds often have an empty OpenSSL CA store, which
    makes aiohttp raise CERTIFICATE_VERIFY_FAILED for discord.com. aiohttp
    caches that empty context at import time and discord.py opens Gateway
    sockets with ``TCPConnector(limit=0)``, so this also rewrites those
    aiohttp entry points. Fallbacks include the macOS ``/etc/ssl/cert.pem``
    store when certifi is missing from the bot virtualenv.
    """
    global _SSL_READY
    files = _existing_ca_files()
    if not files:
        return ""
    ca_path = files[0]
    current = (os.environ.get("SSL_CERT_FILE") or "").strip()
    if not current or not os.path.isfile(current):
        os.environ["SSL_CERT_FILE"] = ca_path
    os.environ.setdefault("REQUESTS_CA_BUNDLE", ca_path)
    os.environ.setdefault("CURL_CA_BUNDLE", ca_path)

    try:
        ssl._create_default_https_context = _combined_ssl_context
    except Exception:
        pass
    if not _SSL_READY:
        def _create_default_context(
            purpose: ssl.Purpose = ssl.Purpose.SERVER_AUTH,
            *,
            cafile: Optional[str] = None,
            capath: Optional[str] = None,
            cadata: Optional[str] = None,
        ) -> ssl.SSLContext:
            if (
                purpose == ssl.Purpose.SERVER_AUTH
                and cafile is None
                and capath is None
                and cadata is None
            ):
                return _combined_ssl_context()
            return _ORIGINAL_CREATE_DEFAULT_CONTEXT(
                purpose, cafile=cafile, capath=capath, cadata=cadata
            )

        ssl.create_default_context = _create_default_context  # type: ignore[assignment]
        _SSL_READY = True
    _install_aiohttp_ssl()
    return ca_path


def discord_ssl_context() -> ssl.SSLContext:
    """Return an SSL context that can verify Discord on macOS Python builds."""
    ensure_ssl_certs()
    return _combined_ssl_context()


def discord_ssl_status() -> str:
    """One-line TLS diagnostic for the bot log and startbts tail."""
    ca_path = ensure_ssl_certs()
    ctx = _combined_ssl_context()
    aiohttp_certs = "unimported"
    connector = sys.modules.get("aiohttp.connector")
    if connector is not None:
        verified = getattr(connector, "_SSL_CONTEXT_VERIFIED", None)
        try:
            aiohttp_certs = str(len(verified.get_ca_certs())) if verified is not None else "missing"
        except Exception:
            aiohttp_certs = "unreadable"
    return (
        f"ca={ca_path or 'none'} files={len(_existing_ca_files())} "
        f"certs={len(ctx.get_ca_certs())} aiohttp_certs={aiohttp_certs}"
    )


def _install_aiohttp_ssl() -> None:
    """Force aiohttp verified sockets onto the combined CA context."""
    global _AIOHTTP_PATCHED, _ORIGINAL_MAKE_SSL_CONTEXT, _ORIGINAL_TCP_CONNECTOR_INIT
    connector = sys.modules.get("aiohttp.connector")
    if connector is None:
        return
    try:
        connector._SSL_CONTEXT_VERIFIED = _combined_ssl_context()
    except Exception:
        pass
    if _AIOHTTP_PATCHED:
        return
    original_make = getattr(connector, "_make_ssl_context", None)
    original_init = getattr(getattr(connector, "TCPConnector", None), "__init__", None)
    if original_make is None or original_init is None:
        return
    _ORIGINAL_MAKE_SSL_CONTEXT = original_make
    _ORIGINAL_TCP_CONNECTOR_INIT = original_init

    def _make_ssl_context(verified: bool) -> ssl.SSLContext:
        if verified:
            return _combined_ssl_context()
        return original_make(verified)

    def _tcp_init(self, *args, **kwargs):
        if kwargs.get("ssl", True) is True and kwargs.get("ssl_context") is None:
            kwargs["ssl"] = _combined_ssl_context()
        return original_init(self, *args, **kwargs)

    connector._make_ssl_context = _make_ssl_context
    connector.TCPConnector.__init__ = _tcp_init  # type: ignore[method-assign]
    _AIOHTTP_PATCHED = True


def load_ops_env() -> None:
    """Load ``Beyond-the-Stats/.env`` or repo-root ``.env`` without overriding existing vars."""
    global _ENV_LOADED
    ensure_ssl_certs()
    if _ENV_LOADED:
        return
    _ENV_LOADED = True
    candidates = (
        _project_dir() / ".env",
        _project_dir().parent / ".env",
    )
    try:
        from dotenv import load_dotenv  # type: ignore

        for candidate in candidates:
            if candidate.is_file():
                load_dotenv(candidate, override=False)
    except Exception:
        pass
    for candidate in candidates:
        if not candidate.is_file():
            continue
        try:
            for line in candidate.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key = key.strip()
                if key.lower().startswith("export "):
                    key = key[7:].strip()
                value = value.strip().strip("'\"")
                if key and key not in os.environ:
                    os.environ[key] = value
        except Exception:
            LOG.debug("[discord] could not parse %s", candidate, exc_info=True)


def _running_under_test_runner() -> bool:
    try:
        from shared.paths import running_under_test_runner

        return bool(running_under_test_runner())
    except Exception:
        argv0 = os.path.basename(str(sys.argv[0] if sys.argv else ""))
        return argv0.startswith("test_") and argv0.endswith(".py")


def discord_ops_enabled() -> bool:
    """True when a destination is configured and ops posts are allowed."""
    load_ops_env()
    if not _truthy(os.environ.get("DISCORD_OPS_ENABLED", "1"), default=True):
        return False
    if _running_under_test_runner() and not _truthy(
        os.environ.get("BTS_DISCORD_OPS_ALLOW_IN_TESTS", ""), default=False
    ):
        return False
    return bool(_destinations())


def discord_ops_configured() -> bool:
    """True when credentials exist, ignoring the test-runner mute."""
    load_ops_env()
    if not _truthy(os.environ.get("DISCORD_OPS_ENABLED", "1"), default=True):
        return False
    return bool(_destinations())


def _destinations() -> list[tuple[str, str]]:
    """Return ``(kind, target)`` pairs: webhook URL, channel id, or user id."""
    dests: list[tuple[str, str]] = []
    webhook = (os.environ.get("DISCORD_WEBHOOK_URL") or "").strip()
    token = (os.environ.get("DISCORD_BOT_TOKEN") or "").strip()
    channel_id = (os.environ.get("DISCORD_CHANNEL_ID") or "").strip()
    user_id = (os.environ.get("DISCORD_OPS_USER_ID") or "").strip()
    if webhook:
        dests.append(("webhook", webhook))
    if token and channel_id:
        dests.append(("channel", channel_id))
    if token and user_id:
        dests.append(("dm", user_id))
    return dests


def now_et_label() -> str:
    return datetime.now(ET).strftime("%Y-%m-%d %H:%M:%S ET")


def hostname_label() -> str:
    try:
        return socket.gethostname() or "unknown-host"
    except Exception:
        return "unknown-host"


def is_automatic_refresh_trigger(trigger: str) -> bool:
    return (trigger or "").strip().lower() in {"scheduled", "daily"}


def should_notify_pipeline_event(trigger: str, *, phase: str, ok: bool | None = None) -> bool:
    """Daily automatic refreshes stay quiet unless they fail.

    Manual startup, on-demand refresh/retrain, and any asked-for status still notify.
    """
    if not is_automatic_refresh_trigger(trigger):
        return True
    if phase == "started":
        return False
    if phase == "finished" and ok:
        return False
    return True


AUTOMATIC_NFL_TRIGGERS = {"scheduled", "daily", "startup"}


def should_notify_nfl_event(trigger: str, *, phase: str, ok: bool | None = None) -> bool:
    """NFL runs that come with the regular pipeline (daily, backend boot, startbts)
    post only when they fail. Manual refresh and retrain post start and finish."""
    if (trigger or "").strip().lower() not in AUTOMATIC_NFL_TRIGGERS:
        return True
    if phase == "started":
        return False
    if phase == "finished" and ok:
        return False
    return True


def format_refresh_timestamp(raw: object) -> str:
    text = "" if raw is None else str(raw).strip()
    if not text:
        return "unknown"
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(ET).strftime("%Y-%m-%d %H:%M:%S ET")
    except Exception:
        return text


def pipeline_event_label(trigger: str, *, full_retrain: bool = False) -> str:
    trigger = (trigger or "unknown").strip().lower()
    if trigger in {"scheduled", "daily"}:
        return "Daily refresh (full model retrain)" if full_retrain else "Daily refresh"
    if trigger in {"startup"}:
        return "Startup pipeline" if full_retrain else "Startup refresh"
    if trigger in {"api-retrain", "retrain"}:
        return "Manual retrain"
    if trigger in {"api", "manual", "website"}:
        return "Manual refresh" if not full_retrain else "Manual retrain"
    if trigger == "watcher":
        return "Fixture watcher refresh"
    return f"Pipeline ({trigger})"


def _truncate(value: Any, limit: int) -> str:
    text = "" if value is None else str(value)
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


_FAILURE_LOG_MARKERS = (
    "Traceback (most recent call last)",
    "RuntimeError:",
    "HTTPError:",
    "HTTP Error",
    "UnicodeEncodeError:",
    "Error:",
    "Exception:",
    "failed with exit code",
    "[ERROR]",
    "[FAIL]",
)


def excerpt_failure_log(path: str | Path | None, *, limit: int = 900) -> str:
    """Return the last error block from a log file, clipped for Discord."""
    if not path:
        return ""
    file_path = Path(path)
    if not file_path.is_file():
        return ""
    try:
        lines = file_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception:
        return ""
    if not lines:
        return ""
    start = None
    for idx, line in enumerate(lines):
        if any(marker in line for marker in _FAILURE_LOG_MARKERS):
            start = idx
    if start is None:
        chunk = lines[-24:]
    else:
        chunk = lines[max(0, start - 2) :]
    excerpt = "\n".join(line.rstrip() for line in chunk).strip()
    if len(excerpt) <= limit:
        return excerpt
    # Keep the end of the block: the exception type and message sit there.
    return "…" + excerpt[-(limit - 1) :]


def latest_matching_log(directory: str | Path, pattern: str) -> Optional[Path]:
    """Return the newest file in *directory* matching *pattern*, if any."""
    root = Path(directory)
    if not root.is_dir():
        return None
    matches = [path for path in root.glob(pattern) if path.is_file()]
    if not matches:
        return None
    return max(matches, key=lambda path: path.stat().st_mtime)


def build_ops_payload(
    *,
    title: str,
    description: str = "",
    level: str = "info",
    fields: Optional[dict[str, Any]] = None,
    event: str = "",
) -> dict[str, Any]:
    """Build a Discord webhook / channel message body with one embed."""
    embed_fields = []
    for name, value in (fields or {}).items():
        if value is None or value == "":
            continue
        embed_fields.append(
            {
                "name": _truncate(name, 256),
                "value": _truncate(value, 1024),
                "inline": str(name) not in {"Error", "Log", "Failed steps", "Changed"},
            }
        )
    embed: dict[str, Any] = {
        "title": _truncate(title, 256),
        "color": _LEVEL_COLORS.get(level, _LEVEL_COLORS["info"]),
        "timestamp": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "footer": {"text": _truncate(f"Beyond the Stats · {hostname_label()}", 2048)},
    }
    if description:
        embed["description"] = _truncate(description, 4096)
    if embed_fields:
        embed["fields"] = embed_fields[:25]
    payload: dict[str, Any] = {"embeds": [embed]}
    if event:
        payload["content"] = ""
    return payload


def _http_json(
    method: str,
    url: str,
    *,
    payload: Optional[dict[str, Any]] = None,
    headers: Optional[dict[str, str]] = None,
    timeout: float = _SEND_TIMEOUT_S,
) -> tuple[int, Any]:
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    req_headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
    }
    if body is not None:
        req_headers["Content-Type"] = "application/json"
    if headers:
        req_headers.update(headers)
    request = urllib.request.Request(url, data=body, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout, context=discord_ssl_context()) as response:
            raw = response.read()
            parsed: Any = None
            if raw:
                try:
                    parsed = json.loads(raw.decode("utf-8"))
                except Exception:
                    parsed = raw.decode("utf-8", errors="replace")
            return int(response.status), parsed
    except urllib.error.HTTPError as exc:
        raw = b""
        try:
            raw = exc.read()
        except Exception:
            pass
        parsed = None
        if raw:
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except Exception:
                parsed = raw.decode("utf-8", errors="replace")
        return int(exc.code), parsed


def _bot_headers() -> dict[str, str]:
    token = (os.environ.get("DISCORD_BOT_TOKEN") or "").strip()
    return {"Authorization": f"Bot {token}"}


def _open_dm_channel(user_id: str) -> Optional[str]:
    status, data = _http_json(
        "POST",
        f"{DISCORD_API}/users/@me/channels",
        payload={"recipient_id": str(user_id)},
        headers=_bot_headers(),
    )
    if status >= 300 or not isinstance(data, dict):
        LOG.warning("[discord] could not open DM channel status=%s", status)
        return None
    channel_id = str(data.get("id") or "").strip()
    return channel_id or None


def _deliver(payload: dict[str, Any]) -> bool:
    load_ops_env()
    ok_any = False
    token = (os.environ.get("DISCORD_BOT_TOKEN") or "").strip()
    for kind, target in _destinations():
        try:
            if kind == "webhook":
                status, _ = _http_json("POST", target, payload=payload)
            elif kind == "channel":
                status, _ = _http_json(
                    "POST",
                    f"{DISCORD_API}/channels/{target}/messages",
                    payload=payload,
                    headers=_bot_headers() if token else None,
                )
            elif kind == "dm":
                channel_id = _open_dm_channel(target)
                if not channel_id:
                    continue
                status, _ = _http_json(
                    "POST",
                    f"{DISCORD_API}/channels/{channel_id}/messages",
                    payload=payload,
                    headers=_bot_headers(),
                )
            else:
                continue
            if 200 <= status < 300:
                ok_any = True
            else:
                LOG.warning("[discord] post failed kind=%s status=%s", kind, status)
        except Exception:
            LOG.exception("[discord] post failed kind=%s", kind)
    return ok_any


def _ensure_worker() -> None:
    global _WORKER
    with _WORKER_LOCK:
        if _WORKER is not None and _WORKER.is_alive():
            return
        worker = threading.Thread(target=_worker_loop, name="discord-ops", daemon=True)
        _WORKER = worker
        worker.start()


def _worker_loop() -> None:
    while True:
        item = _QUEUE.get()
        try:
            if item is None:
                return
            payload = item.get("payload") or {}
            done = item.get("done")
            try:
                _deliver(payload)
            finally:
                if isinstance(done, threading.Event):
                    done.set()
        except Exception:
            LOG.exception("[discord] worker failed")
        finally:
            _QUEUE.task_done()


def notify_ops_event(
    event: str,
    title: str,
    *,
    description: str = "",
    level: str = "info",
    fields: Optional[dict[str, Any]] = None,
    wait: bool = False,
) -> bool:
    """Queue (or immediately send) one ops notification. Never raises."""
    try:
        if not discord_ops_enabled():
            return False
        payload = build_ops_payload(
            title=title,
            description=description,
            level=level,
            fields=fields,
            event=event,
        )
        if wait:
            return _deliver(payload)
        done = threading.Event()
        _ensure_worker()
        _QUEUE.put({"payload": payload, "done": done})
        return True
    except Exception:
        LOG.exception("[discord] notify_ops_event failed event=%s", event)
        return False


def flush_ops_notifications(timeout_s: float = 8.0) -> None:
    """Wait until queued posts finish (used on shutdown)."""
    deadline = time.monotonic() + max(0.1, timeout_s)
    while time.monotonic() < deadline:
        if _QUEUE.unfinished_tasks == 0:
            return
        time.sleep(0.05)


def mutation_api_token() -> str:
    load_ops_env()
    return (os.environ.get("MUTATION_API_TOKEN") or "").strip()


def post_backend_admin(api_base: str, path: str, timeout_s: float = 15.0) -> tuple[int, Any]:
    """POST a mutation-protected backend route using ``MUTATION_API_TOKEN``."""
    token = mutation_api_token()
    if not token:
        return 0, {"ok": False, "error": "MUTATION_API_TOKEN is not set"}
    base = (api_base or "http://127.0.0.1:8000").rstrip("/")
    url = f"{base}{path if path.startswith('/') else '/' + path}"
    try:
        return _http_json(
            "POST",
            url,
            payload={},
            headers={
                "X-Admin-Token": token,
                "Authorization": f"Bearer {token}",
            },
            timeout=timeout_s,
        )
    except Exception as exc:
        return 0, {"ok": False, "error": str(exc)}


def fetch_backend_text(api_base: str, path: str, timeout_s: float = 6.0) -> tuple[int, str]:
    base = (api_base or "http://127.0.0.1:8000").rstrip("/")
    url = f"{base}{path if path.startswith('/') else '/' + path}"
    try:
        status, payload = _http_json("GET", url, timeout=timeout_s)
    except Exception as exc:
        return 0, str(exc)
    if isinstance(payload, str):
        return status, payload
    if isinstance(payload, dict):
        text = payload.get("text")
        if isinstance(text, str) and text.strip():
            return status, text
        return status, json.dumps(payload, indent=2)
    return status, "" if payload is None else str(payload)


def fetch_backend_snapshot(api_base: str, timeout_s: float = 4.0) -> dict[str, Any]:
    """Read public health / refresh endpoints from the local backend."""
    base = (api_base or "http://127.0.0.1:8000").rstrip("/")
    snapshot: dict[str, Any] = {
        "ok": False,
        "api_base": base,
        "health": None,
        "last_refresh_utc": None,
        "pipeline": None,
        "error": None,
    }
    try:
        status, health = _http_json("GET", f"{base}/api/health", timeout=timeout_s)
        snapshot["health"] = health if isinstance(health, dict) else {"status_code": status}
        if status >= 300 or not (isinstance(health, dict) and health.get("ok")):
            snapshot["error"] = f"health HTTP {status}"
            return snapshot
        snapshot["ok"] = True
        snapshot["last_refresh_utc"] = health.get("last_refresh_utc")
    except Exception as exc:
        snapshot["error"] = str(exc)
        return snapshot
    try:
        status, pipeline = _http_json("GET", f"{base}/api/pipeline/status", timeout=timeout_s)
        if status < 300 and isinstance(pipeline, dict):
            snapshot["pipeline"] = pipeline
            snapshot["last_refresh_utc"] = pipeline.get("last_refresh_utc") or snapshot["last_refresh_utc"]
    except Exception:
        pass
    return snapshot


def format_status_message(snapshot: dict[str, Any]) -> str:
    if not snapshot.get("ok"):
        err = snapshot.get("error") or "unreachable"
        return f"Backend unreachable ({err})."
    health = snapshot.get("health") or {}
    pipeline = snapshot.get("pipeline") or {}
    failed = pipeline.get("failed_steps") or []
    backend = pipeline.get("backend") or {}
    lines = [
        f"Backend **{health.get('status') or 'healthy'}**",
        f"Last refresh: `{format_refresh_timestamp(snapshot.get('last_refresh_utc'))}`",
    ]
    if backend:
        trigger = backend.get("trigger") or "unknown"
        ok = backend.get("ok")
        rc = backend.get("return_code")
        lines.append(f"Last pipeline: trigger=`{trigger}` ok=`{ok}` rc=`{rc}`")
    if failed:
        preview = ", ".join(str(step) for step in failed[:8])
        extra = "" if len(failed) <= 8 else f" (+{len(failed) - 8} more)"
        lines.append(f"Failed steps: {preview}{extra}")
    poller = health.get("poller")
    if isinstance(poller, dict) and poller:
        running = poller.get("running")
        if running is not None:
            lines.append(f"Live poller running: `{running}`")
    return "\n".join(lines)


HEALTH_GRACE_SECONDS = 60.0


class BackendHealthWatch:
    """Turn successive health probes into down / recovered events.

    The backend can take a minute to answer ``/api/health`` after a start or a
    reload, so "unreachable" needs ``fail_threshold`` failed probes in a row
    and at least ``grace_s`` seconds since the first of them.
    """

    def __init__(
        self,
        fail_threshold: int = 2,
        recover_threshold: int = 1,
        grace_s: float = HEALTH_GRACE_SECONDS,
        clock=None,
    ) -> None:
        import time as _time

        self.fail_threshold = max(1, int(fail_threshold))
        self.recover_threshold = max(1, int(recover_threshold))
        self.grace_s = max(0.0, float(grace_s))
        self._clock = clock or _time.monotonic
        self._fails = 0
        self._first_fail: Optional[float] = None
        self._oks = 0
        self._down = False

    def observe(self, healthy: bool) -> Optional[str]:
        if healthy:
            self._fails = 0
            self._first_fail = None
            self._oks += 1
            if self._down and self._oks >= self.recover_threshold:
                self._down = False
                return "backend_recovered"
            return None
        now = self._clock()
        self._oks = 0
        self._fails += 1
        if self._first_fail is None:
            self._first_fail = now
        if (
            not self._down
            and self._fails >= self.fail_threshold
            and now - self._first_fail >= self.grace_s
        ):
            self._down = True
            return "backend_unreachable"
        return None
