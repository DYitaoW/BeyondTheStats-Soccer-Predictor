#!/usr/bin/env python3
"""Discord ops bot for Beyond the Stats.

The persistent backend posts lifecycle events (start, stop, daily refresh)
when Discord credentials are set. This process is the interactive half:

- Answers ``!bts ping``, ``!bts status``, and ``!bts help`` in the configured
  channel. A DM reply is sent only when ``DISCORD_OPS_USER_ID`` asks in a DM.
- Admin commands (``restart``, ``refresh``, ``retrain``, ``pipeline``, ``logs``)
  run only for ``DISCORD_OPS_USER_ID``.
- Polls ``/api/health`` and posts when the API goes down or comes back.
  That covers hard crashes the in-process notifier cannot announce.

Usage (from ``Beyond-the-Stats/``)::

    ./.venv2/bin/python scripts/discord_ops_bot.py --test
    ./.venv2/bin/python scripts/discord_ops_bot.py
    ./.venv2/bin/python scripts/discord_ops_bot.py --poll-only
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import subprocess
import sys
import threading
from pathlib import Path

SP_DIR = Path(__file__).resolve().parent.parent
if str(SP_DIR) not in sys.path:
    sys.path.insert(0, str(SP_DIR))

from shared.discord_ops import ensure_ssl_certs  # noqa: E402

ensure_ssl_certs()

from shared.discord_bot_process import (  # noqa: E402
    acquire_discord_bot_singleton,
    write_discord_bot_script_stamp,
)
from shared.discord_ops import (  # noqa: E402
    BackendHealthWatch,
    discord_ops_configured,
    discord_ssl_status,
    ensure_ssl_certs,
    fetch_backend_snapshot,
    fetch_backend_text,
    format_refresh_timestamp,
    format_status_message,
    load_ops_env,
    notify_ops_event,
    now_et_label,
    post_backend_admin,
)

LOG = logging.getLogger("discord.ops.bot")


def _api_base(cli_value: str) -> str:
    return (
        (cli_value or "").strip()
        or os.environ.get("BTS_API_BASE", "").strip()
        or os.environ.get("BTS_DISCORD_API_BASE", "").strip()
        or "http://127.0.0.1:8000"
    )


def _command_prefix() -> str:
    return (os.environ.get("DISCORD_COMMAND_PREFIX") or "!bts").strip() or "!bts"


def _allowed_channel_id() -> str:
    return (os.environ.get("DISCORD_CHANNEL_ID") or "").strip()


def _allowed_user_id() -> str:
    return (os.environ.get("DISCORD_OPS_USER_ID") or "").strip()


def _message_allowed(channel_id: str, author_id: str, is_dm: bool) -> bool:
    allowed_channel = _allowed_channel_id()
    allowed_user = _allowed_user_id()
    if is_dm:
        return bool(allowed_user) and str(author_id) == allowed_user
    if allowed_channel:
        return str(channel_id) == allowed_channel
    return True


ADMIN_COMMANDS = {"restart", "refresh", "retrain", "pipeline", "logs"}
PUBLIC_COMMANDS = {"ping", "status", "health", "lastrefresh", "last-refresh", "refreshed", "help", "?", "nfl"}
KNOWN_COMMANDS = ADMIN_COMMANDS | PUBLIC_COMMANDS
DISCORD_MESSAGE_LIMIT = 1800
SLOW_COMMANDS = {"status", "health", "lastrefresh", "last-refresh", "refreshed", "pipeline", "logs", "refresh", "retrain", "nfl"}


def parse_command(content: str) -> str | None:
    prefix = _command_prefix()
    text = (content or "").strip()
    if not text.lower().startswith(prefix.lower()):
        return None
    rest = text[len(prefix) :].strip()
    return (rest.split() or ["help"])[0].lower()


def normalize_incoming_command(content: str, bot_user_id: str = "") -> str:
    """Turn a mention or bare command into the prefix form handle_command expects.

    Discord delivers message content for DMs and @mentions even when the
    Message Content privileged intent is off. Prefix commands in a guild
    channel arrive with empty content unless that intent is enabled.
    """
    text = (content or "").strip()
    if bot_user_id:
        for token in (f"<@{bot_user_id}>", f"<@!{bot_user_id}>"):
            if text.startswith(token):
                text = text[len(token) :].strip()
                break
    if not text:
        return ""
    if parse_command(text) is not None:
        return text
    first = (text.split() or [""])[0].lower().lstrip("/")
    if first in KNOWN_COMMANDS:
        return f"{_command_prefix()} {text}"
    return text


def _admin_authorized(author_id: str) -> bool:
    allowed = _allowed_user_id()
    return bool(allowed) and str(author_id) == allowed


def _clip(text: str, limit: int = DISCORD_MESSAGE_LIMIT) -> str:
    value = (text or "").strip()
    if len(value) <= limit:
        return value
    return value[: max(0, limit - 20)].rstrip() + "\n…(truncated)"


def _format_admin_http(action: str, status: int, payload: object) -> str:
    if isinstance(payload, dict):
        if payload.get("ok"):
            queued = payload.get("queued")
            extra = " queued" if queued else ""
            return f"{action} accepted{extra}."
        error = payload.get("error") or payload.get("message") or payload
        return f"{action} failed (HTTP {status}): {error}"
    if status == 0:
        return f"{action} failed: {payload}"
    return f"{action} failed (HTTP {status}): {payload}"


def format_pipeline_message(snapshot: dict) -> str:
    pipeline = snapshot.get("pipeline") or {}
    backend = pipeline.get("backend") or {}
    failed = pipeline.get("failed_steps") or []
    lines = [
        f"Last refresh: `{format_refresh_timestamp(snapshot.get('last_refresh_utc') or pipeline.get('last_refresh_utc'))}`",
    ]
    if backend:
        lines.append(
            "Last backend run: "
            f"trigger=`{backend.get('trigger') or 'unknown'}` "
            f"ok=`{backend.get('ok')}` rc=`{backend.get('return_code')}`"
        )
    steps = (pipeline.get("pipeline") or {}).get("steps") or {}
    if steps:
        passed = sum(1 for ok in steps.values() if ok)
        lines.append(f"Steps: {passed}/{len(steps)} passed")
    if failed:
        preview = ", ".join(str(step) for step in failed[:12])
        extra = "" if len(failed) <= 12 else f" (+{len(failed) - 12} more)"
        lines.append(f"Failed steps: {preview}{extra}")
    elif snapshot.get("ok"):
        lines.append("Failed steps: none")
    if not snapshot.get("ok"):
        lines.insert(0, format_status_message(snapshot))
    return "\n".join(lines)


def _tail_log_file(path: Path, lines: int) -> str:
    try:
        content = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception:
        return ""
    if not content:
        return ""
    return "\n".join(content[-max(1, lines) :])


def read_recent_backend_logs(api_base: str, lines: int = 20) -> str:
    from shared.discord_ops import excerpt_failure_log, latest_matching_log

    sections: list[str] = []
    status, text = fetch_backend_text(api_base, f"/api/pipeline/logs?tail={int(lines)}&format=text")
    if status and status < 300 and text.strip():
        sections.append("Pipeline:\n" + text.strip())
    else:
        pipeline_path = SP_DIR / "Output" / "Logs" / "pipeline_latest.log"
        pipeline_tail = _tail_log_file(pipeline_path, lines) if pipeline_path.is_file() else ""
        if pipeline_tail:
            sections.append("Pipeline:\n" + pipeline_tail)

    watcher_path = latest_matching_log(SP_DIR / "Output" / "Logs", "watcher-*.log")
    if watcher_path is not None:
        watcher_excerpt = excerpt_failure_log(watcher_path, limit=1200) or _tail_log_file(watcher_path, lines)
        if watcher_excerpt:
            sections.append(f"Watcher ({watcher_path.name}):\n{watcher_excerpt}")

    if sections:
        return _clip("\n\n".join(sections))

    candidates = (
        SP_DIR / "Output" / "Logs" / "launchd_stderr.log",
        SP_DIR / "Output" / "Logs" / "discord_ops_bot.log",
    )
    for path in candidates:
        if not path.is_file():
            continue
        tail = _tail_log_file(path, lines)
        if tail:
            return _clip(tail)
    if status:
        return f"No recent logs available (HTTP {status})."
    return "No recent logs available."


def startbts_script() -> Path | None:
    for candidate in (SP_DIR / "startbts.py", SP_DIR.parent / "startbts.py"):
        if candidate.is_file():
            return candidate
    return None


def spawn_backend_restart() -> str:
    script = startbts_script()
    if script is None:
        return "Could not find startbts.py to restart the backend."
    log_path = SP_DIR / "Output" / "Logs" / "discord_ops_bot.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_fh = log_path.open("a", encoding="utf-8")
    try:
        subprocess.Popen(
            [sys.executable, str(script)],
            cwd=str(script.parent),
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    except Exception as exc:
        log_fh.close()
        return f"Restart failed to start: {exc}"
    log_fh.close()
    return "Restarting the backend with startbts. The bot will come back if startbts manages it."


def handle_command(content: str, api_base: str, author_id: str = "") -> str | None:
    """Return a reply for a bot command, or None when the text is not a command."""
    prefix = _command_prefix()
    command = parse_command(content)
    if command is None:
        return None
    if command in {"help", "?"}:
        return (
            f"Commands: `/bts ping`, `/bts status`, `/bts lastrefresh`, `/bts help`.\n"
            f"Prefix fallback: `{prefix} ping`, `{prefix} status`, `{prefix} lastrefresh`, `{prefix} help`.\n"
            f"Admin (`DISCORD_OPS_USER_ID` only): `/bts restart`, `/bts refresh`, "
            f"`/bts retrain`, `/bts pipeline`, `/bts logs`, `/bts nfl refresh`, `/bts nfl retrain`.\n"
            f"NFL: `/bts nfl status`, `/bts nfl matchup`, `{prefix} nfl matchup BUF MIA`.\n"
            "A successful automatic daily refresh stays quiet. Failures and on-demand refreshes still post."
        )
    if command == "nfl":
        return _handle_nfl_command(content, api_base, author_id)
    if command == "ping":
        return f"pong · {now_et_label()}"
    if command in {"status", "health"}:
        snapshot = fetch_backend_snapshot(api_base)
        return format_status_message(snapshot)
    if command in {"lastrefresh", "last-refresh", "refreshed"}:
        snapshot = fetch_backend_snapshot(api_base)
        if not snapshot.get("ok"):
            return format_status_message(snapshot)
        return f"Last refresh: `{format_refresh_timestamp(snapshot.get('last_refresh_utc'))}`"
    if command in ADMIN_COMMANDS:
        if not _allowed_user_id():
            return "Admin commands need `DISCORD_OPS_USER_ID` in `.env`."
        if not _admin_authorized(author_id):
            return "Admin commands are limited to the configured Discord ops user."
        if command == "restart":
            return "Restarting the backend now."
        if command == "refresh":
            status, payload = post_backend_admin(api_base, "/api/refresh")
            return _format_admin_http("Refresh", status, payload)
        if command == "retrain":
            status, payload = post_backend_admin(api_base, "/api/retrain")
            return _format_admin_http("Retrain", status, payload)
        if command == "pipeline":
            return format_pipeline_message(fetch_backend_snapshot(api_base))
        if command == "logs":
            return read_recent_backend_logs(api_base)
    return f"Unknown command `{command}`. Try `{prefix} help`."


def _nfl_args(content: str) -> list[str]:
    prefix = _command_prefix()
    text = (content or "").strip()
    if text.lower().startswith(prefix.lower()):
        text = text[len(prefix) :].strip()
    parts = text.split()
    if parts and parts[0].lower() == "nfl":
        return parts[1:]
    return parts


def _handle_nfl_command(content: str, api_base: str, author_id: str = "") -> str:
    args = _nfl_args(content)
    action = (args[0].lower() if args else "status")
    if action in {"help", "?"}:
        return "NFL: `status`, `matchup <team> <team>`, `team <team>`, `tables [AFC|NFC] [East|North|South|West]`, `playoffs`, `pipeline`, `refresh`, `retrain`, `train` (ops user)."
    if action == "status":
        return _format_nfl_status(api_base)
    if action == "team":
        if len(args) < 2:
            return "Usage: `nfl team BUF`"
        return _format_nfl_team(api_base, args[1])
    if action == "matchup":
        if len(args) < 3:
            return "Usage: `nfl matchup BUF MIA`"
        return _format_nfl_matchup(api_base, args[1], args[2])
    if action in {"tables", "table", "standings", "playoffs"}:
        conference = args[1] if len(args) > 1 else ""
        division = args[2] if len(args) > 2 else ""
        if action == "playoffs" and not conference:
            return _format_nfl_tables(api_base, playoffs_only=True)
        return _format_nfl_tables(api_base, conference=conference, division=division)
    if action == "pipeline":
        return _format_nfl_pipeline(api_base)
    if action in {"train", "retrain", "refresh"}:
        if not _allowed_user_id():
            return "Admin commands need `DISCORD_OPS_USER_ID` in `.env`."
        if not _admin_authorized(author_id):
            return "Admin commands are limited to the configured Discord ops user."
        path = "/api/nfl/refresh" if action == "refresh" else "/api/nfl/retrain"
        status, payload = post_backend_admin(api_base, path, timeout_s=180.0)
        if isinstance(payload, dict) and payload.get("ok"):
            if payload.get("queued"):
                return f"NFL {action} queued. Soccer runs first if it is already running."
            metrics = ((payload.get("train") or {}).get("metrics") or {})
            accuracy = metrics.get("accuracy")
            detail = ""
            if accuracy is not None:
                detail = f" Holdout accuracy {float(accuracy):.1%}."
            return f"NFL {action} finished.{detail}"
        return _format_admin_http(f"NFL {action}", status, payload)
    return "Unknown NFL command. Try `nfl help`."


def _fetch_nfl_json(api_base: str, path: str, timeout_s: float = 30.0) -> tuple[int, object]:
    from shared.discord_ops import _http_json

    base = (api_base or "http://127.0.0.1:8000").rstrip("/")
    url = f"{base}{path if path.startswith('/') else '/' + path}"
    try:
        return _http_json("GET", url, timeout=timeout_s)
    except Exception as exc:
        return 0, {"ok": False, "error": str(exc)}


def _format_nfl_pipeline(api_base: str) -> str:
    status, payload = _fetch_nfl_json(api_base, "/api/nfl/pipeline")
    if not isinstance(payload, dict) or payload.get("status") == "idle":
        return "NFL pipeline has not run yet."
    if not payload.get("ok"):
        return _format_admin_http("NFL pipeline", status, payload)
    metrics = ((payload.get("train") or {}).get("metrics") or {})
    accuracy = metrics.get("accuracy")
    leader = payload.get("playoff_leader") or {}
    acc = "n/a" if accuracy is None else f"{float(accuracy):.1%}"
    top = ""
    if leader:
        top = f" · top Super Bowl {leader.get('team')} {float(leader.get('super_bowl_pct') or 0):.0%}"
    return (
        f"NFL {payload.get('mode')} · season {payload.get('season')} · "
        f"{payload.get('remaining_games')} games left · holdout {acc}{top}"
    )


def _format_nfl_status(api_base: str) -> str:
    status, payload = _fetch_nfl_json(api_base, "/api/nfl/status")
    if not isinstance(payload, dict) or not payload.get("ok"):
        return _format_admin_http("NFL status", status, payload)
    counts = payload.get("counts") or {}
    metrics = payload.get("metrics") or {}
    accuracy = metrics.get("accuracy")
    trained = payload.get("trained_at_utc") or "not trained"
    acc_text = "n/a" if accuracy is None else f"{float(accuracy):.1%}"
    return (
        f"NFL season {payload.get('season', '?')} · model {trained}\n"
        f"Games {counts.get('nfl_games', 0)} · player weeks {counts.get('nfl_player_week', 0)} · holdout accuracy {acc_text}"
    )


def _format_nfl_matchup(api_base: str, team_a: str, team_b: str) -> str:
    from urllib.parse import quote

    path = f"/api/nfl/matchup?team_a={quote(team_a)}&team_b={quote(team_b)}"
    status, payload = _fetch_nfl_json(api_base, path)
    if not isinstance(payload, dict) or not payload.get("ok"):
        return _format_admin_http("NFL matchup", status, payload)
    home = payload.get("home") or {}
    away = payload.get("away") or {}
    scheduled = payload.get("scheduled") or {}
    when = scheduled.get("gameday") or "no scheduled game; first team treated as home"
    return _clip(
        f"{payload.get('away_team')} at {payload.get('home_team')} ({when})\n"
        f"{payload.get('home_team')} {home.get('probability', 0):.1%} · decimal {home.get('decimal')} · American {home.get('american')}\n"
        f"{payload.get('away_team')} {away.get('probability', 0):.1%} · decimal {away.get('decimal')} · American {away.get('american')}\n"
        f"{_qb_line(payload.get('home_team'), payload.get('home_qb'), payload.get('home_profile'))}\n"
        f"{_qb_line(payload.get('away_team'), payload.get('away_qb'), payload.get('away_profile'))}"
    )


def _qb_line(team: str, qb: object, profile: object) -> str:
    qb = qb if isinstance(qb, dict) else {}
    profile = profile if isinstance(profile, dict) else {}
    role = "backup" if qb.get("backup") else "starter"
    injury = qb.get("injury_status") or "available"
    name = qb.get("name") or "QB unknown"
    return (
        f"{team} {name} ({role}, {injury}) · "
        f"off rank {profile.get('off_rank', '?')} · def rank {profile.get('def_rank', '?')}"
    )


def _format_nfl_team(api_base: str, team: str) -> str:
    from urllib.parse import quote

    status, payload = _fetch_nfl_json(api_base, f"/api/nfl/team?team={quote(team)}")
    if not isinstance(payload, dict) or not payload.get("ok"):
        return _format_admin_http("NFL team", status, payload)
    profile = payload.get("profile") or {}
    qb = payload.get("qb") or {}
    role = "backup" if qb.get("backup") else "starter"
    return (
        f"{payload.get('team')} · {payload.get('season')}\n"
        f"Offense rank {profile.get('off_rank')} · EPA/game {float(profile.get('off_epa') or 0):.2f} · "
        f"PF/game {float(profile.get('points_for') or 0):.1f}\n"
        f"Defense rank {profile.get('def_rank')} · EPA allowed/game {float(profile.get('def_epa') or 0):.2f} · "
        f"PA/game {float(profile.get('points_against') or 0):.1f}\n"
        f"QB {qb.get('name') or 'unknown'} ({role}, {qb.get('injury_status') or 'available'})"
    )


def _format_nfl_tables(api_base: str, conference: str = "", division: str = "", playoffs_only: bool = False) -> str:
    from urllib.parse import urlencode

    query = {}
    if conference:
        query["conference"] = conference
    if division:
        query["division"] = division
    status, payload = _fetch_nfl_json(api_base, "/api/nfl/tables?" + urlencode(query), timeout_s=60.0)
    if not isinstance(payload, dict) or not payload.get("ok"):
        return _format_admin_http("NFL tables", status, payload)
    lines = [f"NFL {payload.get('season')} · {payload.get('simulation_runs')} sims · {payload.get('remaining_games')} games left"]
    if playoffs_only:
        for row in (payload.get("playoff_odds") or [])[:14]:
            lines.append(
                f"{row['team']} playoffs {row['playoff_pct']:.0%} · conf {row['conference_pct']:.0%} · SB {row['super_bowl_pct']:.0%}"
            )
        return _clip("\n".join(lines))
    for conf, block in (payload.get("conferences") or {}).items():
        lines.append(conf)
        divisions = block.get("divisions") or {}
        for div, rows in divisions.items():
            bits = []
            for row in rows:
                bits.append(f"{row['team']} {row['w']}-{row['l']}-{row['t']} PO {row['playoff_pct']:.0%}")
            lines.append(f"{div}: " + " · ".join(bits))
    return _clip("\n".join(lines))


def _watch_loop(api_base: str, interval_s: float, stop: threading.Event) -> None:
    watch = BackendHealthWatch(fail_threshold=2, recover_threshold=1)
    LOG.info("[discord] watching %s/api/health every %.0fs", api_base, interval_s)
    while not stop.is_set():
        snapshot = fetch_backend_snapshot(api_base)
        event = watch.observe(bool(snapshot.get("ok")))
        if event == "backend_unreachable":
            notify_ops_event(
                event,
                "Backend unreachable",
                description="`/api/health` failed twice in a row. The process may have crashed or the host rebooted.",
                level="error",
                fields={
                    "API": api_base,
                    "Error": snapshot.get("error") or "unreachable",
                    "When": now_et_label(),
                },
                wait=True,
            )
        elif event == "backend_recovered":
            notify_ops_event(
                event,
                "Backend recovered",
                description="`/api/health` is responding again.",
                level="ok",
                fields={
                    "API": api_base,
                    "Last refresh": snapshot.get("last_refresh_utc") or "unknown",
                    "When": now_et_label(),
                },
                wait=True,
            )
        stop.wait(timeout=max(5.0, interval_s))


def run_poll_only(api_base: str, interval_s: float) -> int:
    if not discord_ops_configured():
        LOG.error("Discord ops is not configured. Set DISCORD_WEBHOOK_URL or DISCORD_BOT_TOKEN + DISCORD_CHANNEL_ID for server posts.")
        return 2
    stop = threading.Event()
    notify_ops_event(
        "ops_bot_started",
        "Discord ops watcher started",
        description="Polling backend health. Lifecycle posts from the backend stay enabled.",
        level="info",
        fields={"API": api_base, "When": now_et_label()},
        wait=True,
    )
    try:
        _watch_loop(api_base, interval_s, stop)
    except KeyboardInterrupt:
        LOG.info("[discord] watcher stopped")
    return 0


def _want_message_content_intent() -> bool:
    """Slash commands do not need Message Content. Default off so Gateway stays up.

    Requesting this privileged intent while it is disabled in the Developer
    Portal makes Discord close the socket with 4014. discord.py 2.7 can then
    retry for a long time, and the bot stays offline.
    """
    raw = (os.environ.get("DISCORD_MESSAGE_CONTENT_INTENT") or "0").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def run_gateway_bot(api_base: str, interval_s: float) -> int:
    token = (os.environ.get("DISCORD_BOT_TOKEN") or "").strip()
    if not token:
        LOG.error("DISCORD_BOT_TOKEN is required unless --poll-only is set.")
        return 2
    try:
        import discord
        from discord import app_commands
    except ImportError:
        LOG.error("discord.py is not installed. pip install 'discord.py>=2.3,<3' or pass --poll-only.")
        return 2
    ensure_ssl_certs()
    LOG.info("[discord] TLS %s", discord_ssl_status())

    stop = threading.Event()
    watch_started = {"value": False}
    synced = {"value": False, "retrying": False}
    empty_content_logged = {"value": False}

    class OpsClient(discord.Client):
        def __init__(self, *, intents: discord.Intents) -> None:
            super().__init__(intents=intents)
            self.tree = app_commands.CommandTree(self)

        async def setup_hook(self) -> None:
            try:
                _register_slash_commands(self.tree, api_base)
            except Exception:
                LOG.exception("[discord] slash-command registration failed; Gateway login will continue")

        async def on_ready(self) -> None:
            LOG.info("[discord] logged in as %s", self.user)
            try:
                await self.change_presence(status=discord.Status.online)
            except Exception:
                LOG.exception("[discord] could not set online presence")
            if not synced["value"]:
                synced["value"] = await _sync_slash_commands(self)
                if not synced["value"] and not synced["retrying"]:
                    synced["retrying"] = True
                    asyncio.create_task(_retry_slash_sync(self), name="discord-slash-sync-retry")
            snapshot = fetch_backend_snapshot(api_base)
            notify_ops_event(
                "ops_bot_started",
                "Discord ops bot online",
                description=(
                    f"pong · {now_et_label()}\n"
                    f"Last refresh: `{format_refresh_timestamp(snapshot.get('last_refresh_utc'))}`\n"
                    f"Watching `{api_base}/api/health`. Try `/bts ping` or `{_command_prefix()} ping`."
                ),
                level="ok",
                fields={"When": now_et_label()},
            )
            if not watch_started["value"]:
                watcher = threading.Thread(
                    target=_watch_loop,
                    args=(api_base, interval_s, stop),
                    name="discord-health-watch",
                    daemon=True,
                )
                watcher.start()
                watch_started["value"] = True

        async def on_message(self, message: discord.Message) -> None:
            if message.author.bot:
                return
            bot_id = str(self.user.id) if self.user else ""
            mentioned = bool(self.user and self.user in message.mentions)
            content = normalize_incoming_command(message.content or "", bot_id if mentioned else "")
            if not content.strip():
                if not empty_content_logged["value"]:
                    empty_content_logged["value"] = True
                    LOG.warning(
                        "[discord] guild messages arrived with empty content. "
                        "Discord hides prefix-command text unless Message Content Intent is enabled. "
                        "Use /bts ping, or mention the bot: @Bot ping"
                    )
                return
            is_dm = message.guild is None
            if not _message_allowed(str(message.channel.id), str(message.author.id), is_dm):
                if parse_command(content):
                    LOG.info(
                        "[discord] ignored command %r from channel=%s author=%s",
                        content,
                        message.channel.id,
                        message.author.id,
                    )
                return
            reply = handle_command(content, api_base, author_id=str(message.author.id))
            if reply:
                LOG.info("[discord] command %r -> reply", parse_command(content))
                await message.channel.send(reply)
            elif parse_command(content) is None:
                return
            if parse_command(content) == "restart" and _admin_authorized(str(message.author.id)):
                result = spawn_backend_restart()
                if result.startswith("Could not") or result.startswith("Restart failed"):
                    await message.channel.send(result)

    async def _retry_slash_sync(client: OpsClient) -> None:
        for delay_s in (5, 15, 30):
            await asyncio.sleep(delay_s)
            if synced["value"]:
                return
            synced["value"] = await _sync_slash_commands(client)
            if synced["value"]:
                return
        synced["retrying"] = False

    async def _sync_slash_commands(client: OpsClient) -> bool:
        guilds = []
        channel_id = _allowed_channel_id()
        if channel_id:
            try:
                channel = client.get_channel(int(channel_id)) or await client.fetch_channel(int(channel_id))
                guild = getattr(channel, "guild", None)
                if guild is not None:
                    guilds.append(guild)
            except Exception:
                LOG.exception("[discord] could not resolve DISCORD_CHANNEL_ID=%s for slash-command sync", channel_id)
        if not guilds:
            guilds = list(getattr(client, "guilds", None) or [])
        paths = ", ".join(_slash_command_paths(client.tree)) or "(none)"
        guild_ok = False
        for guild in guilds:
            try:
                client.tree.copy_global_to(guild=guild)
                synced_cmds = await client.tree.sync(guild=guild)
                guild_ok = True
                LOG.info(
                    "[discord] synced %s guild slash commands to %s: %s",
                    len(synced_cmds),
                    guild.id,
                    paths,
                )
            except discord.Forbidden:
                LOG.error(
                    "[discord] slash-command sync forbidden for guild %s. Re-invite the bot with the "
                    "applications.commands scope, then restart.",
                    getattr(guild, "id", guild),
                )
            except Exception:
                LOG.exception("[discord] slash-command sync failed for guild %s", getattr(guild, "id", guild))
        if guild_ok:
            # Guild commands show up immediately. A second global copy makes
            # Discord list /bts and /bts nfl twice, so clear the global set.
            try:
                await client.http.bulk_upsert_global_commands(client.application_id, [])
                LOG.info("[discord] cleared global slash commands so the ops server lists each command once")
                return True
            except Exception:
                LOG.exception("[discord] could not clear duplicate global slash commands")
                return True
        try:
            synced_cmds = await client.tree.sync()
            LOG.info(
                "[discord] synced %s global slash commands: %s",
                len(synced_cmds),
                paths,
            )
            return True
        except discord.Forbidden:
            LOG.error(
                "[discord] slash-command sync forbidden. Re-invite the bot with the "
                "applications.commands scope, then restart."
            )
        except Exception:
            LOG.exception("[discord] slash-command sync failed")
        return False

    def _build_client(message_content: bool) -> OpsClient:
        intents = discord.Intents.default()
        intents.message_content = bool(message_content)
        return OpsClient(intents=intents)

    want_content = _want_message_content_intent()
    try:
        _build_client(want_content).run(token, log_handler=None)
    except discord.PrivilegedIntentsRequired:
        LOG.error(
            "[discord] Discord rejected a privileged intent (close 4014). "
            "Reconnecting without Message Content Intent so the bot can stay online. "
            "Use /bts ping."
        )
        try:
            _build_client(False).run(token, log_handler=None)
        except KeyboardInterrupt:
            pass
        except Exception:
            LOG.exception("[discord] Gateway reconnect without privileged intents failed")
            return 1
    except KeyboardInterrupt:
        pass
    except Exception:
        LOG.exception("[discord] Gateway bot stopped")
        return 1
    finally:
        stop.set()
    return 0


def _slash_command_paths(tree: object) -> list[str]:
    """Return slash paths such as ``/bts nfl status`` for the sync log."""
    paths: list[str] = []

    def walk(command: object, prefix: str) -> None:
        children = list(getattr(command, "commands", None) or [])
        if not children:
            paths.append(prefix)
            return
        for child in children:
            name = str(getattr(child, "name", "") or "").strip()
            if name:
                walk(child, f"{prefix} {name}")

    getter = getattr(tree, "get_commands", None)
    commands = getter() if callable(getter) else []
    for command in commands:
        name = str(getattr(command, "name", "") or "").strip()
        if name:
            walk(command, f"/{name}")
    return paths


def _register_slash_commands(tree: object, api_base: str) -> None:
    from discord import app_commands
    import discord

    class BtsGroup(app_commands.Group):
        def __init__(self) -> None:
            super().__init__(name="bts", description="Beyond the Stats backend ops")

        async def _reply(self, interaction: discord.Interaction, command: str) -> None:
            is_dm = interaction.guild is None
            channel_id = str(interaction.channel_id or "")
            author_id = str(interaction.user.id)
            if not _message_allowed(channel_id, author_id, is_dm):
                await interaction.response.send_message(
                    "This bot only answers in the configured ops channel.",
                    ephemeral=True,
                )
                return
            if command in SLOW_COMMANDS:
                await interaction.response.defer(thinking=True)
            reply = handle_command(f"{_command_prefix()} {command}", api_base, author_id=author_id) or "No response."
            if command in SLOW_COMMANDS:
                await interaction.followup.send(reply)
            else:
                await interaction.response.send_message(reply)
            if command == "restart" and _admin_authorized(author_id):
                result = spawn_backend_restart()
                if result.startswith("Could not") or result.startswith("Restart failed"):
                    await interaction.followup.send(result)

        @app_commands.command(name="ping", description="Check that the ops bot is alive")
        async def ping(self, interaction: discord.Interaction) -> None:
            await self._reply(interaction, "ping")

        @app_commands.command(name="status", description="Backend health and last refresh")
        async def status(self, interaction: discord.Interaction) -> None:
            await self._reply(interaction, "status")

        @app_commands.command(name="lastrefresh", description="Last refresh date and time in ET")
        async def lastrefresh(self, interaction: discord.Interaction) -> None:
            await self._reply(interaction, "lastrefresh")

        @app_commands.command(name="help", description="List ops commands")
        async def help_command(self, interaction: discord.Interaction) -> None:
            await self._reply(interaction, "help")

        @app_commands.command(name="restart", description="Reload the backend")
        async def restart(self, interaction: discord.Interaction) -> None:
            await self._reply(interaction, "restart")

        @app_commands.command(name="refresh", description="Trigger an upcoming-prediction refresh")
        async def refresh(self, interaction: discord.Interaction) -> None:
            await self._reply(interaction, "refresh")

        @app_commands.command(name="retrain", description="Trigger a model retrain")
        async def retrain(self, interaction: discord.Interaction) -> None:
            await self._reply(interaction, "retrain")

        @app_commands.command(name="pipeline", description="Last pipeline step results")
        async def pipeline(self, interaction: discord.Interaction) -> None:
            await self._reply(interaction, "pipeline")

        @app_commands.command(name="logs", description="Recent backend log lines")
        async def logs(self, interaction: discord.Interaction) -> None:
            await self._reply(interaction, "logs")

    class NflGroup(app_commands.Group):
        def __init__(self) -> None:
            super().__init__(name="nfl", description="NFL training, matchup odds, and tables")

        async def _reply(self, interaction: discord.Interaction, command: str) -> None:
            is_dm = interaction.guild is None
            channel_id = str(interaction.channel_id or "")
            author_id = str(interaction.user.id)
            if not _message_allowed(channel_id, author_id, is_dm):
                await interaction.response.send_message(
                    "This bot only answers in the configured ops channel.",
                    ephemeral=True,
                )
                return
            await interaction.response.defer(thinking=True)
            reply = handle_command(f"{_command_prefix()} nfl {command}", api_base, author_id=author_id) or "No response."
            await interaction.followup.send(_clip(reply))

        @app_commands.command(name="status", description="NFL store and model status")
        async def status(self, interaction: discord.Interaction) -> None:
            await self._reply(interaction, "status")

        @app_commands.command(name="refresh", description="Refresh NFL data after soccer is idle")
        async def refresh(self, interaction: discord.Interaction) -> None:
            await self._reply(interaction, "refresh")

        @app_commands.command(name="retrain", description="Force an NFL retrain after soccer is idle")
        async def retrain(self, interaction: discord.Interaction) -> None:
            await self._reply(interaction, "retrain")

        @app_commands.command(name="train", description="Force an NFL retrain after soccer is idle")
        async def train(self, interaction: discord.Interaction) -> None:
            await self._reply(interaction, "train")

        @app_commands.command(name="pipeline", description="Last NFL pipeline result")
        async def pipeline(self, interaction: discord.Interaction) -> None:
            await self._reply(interaction, "pipeline")

        @app_commands.command(name="matchup", description="Head-to-head win odds for two NFL teams")
        @app_commands.describe(team_a="First team, such as BUF or Bills", team_b="Second team, such as MIA or Dolphins")
        async def matchup(self, interaction: discord.Interaction, team_a: str, team_b: str) -> None:
            await self._reply(interaction, f"matchup {team_a} {team_b}")

        @app_commands.command(name="team", description="Team offense, defense, rank, and quarterback")
        @app_commands.describe(team="Team abbreviation or nickname, such as BUF or Bills")
        async def team(self, interaction: discord.Interaction, team: str) -> None:
            await self._reply(interaction, f"team {team}")

        @app_commands.command(name="tables", description="Conference, division, and playoff odds")
        @app_commands.describe(conference="AFC or NFC", division="East, North, South, or West")
        async def tables(
            self,
            interaction: discord.Interaction,
            conference: str = "",
            division: str = "",
        ) -> None:
            extra = " ".join(part for part in (conference, division) if part)
            await self._reply(interaction, f"tables {extra}".strip())

        @app_commands.command(name="playoffs", description="Playoff and Super Bowl odds")
        async def playoffs(self, interaction: discord.Interaction) -> None:
            await self._reply(interaction, "playoffs")

    bts = BtsGroup()
    bts.add_command(NflGroup())
    tree.add_command(bts)


def send_test_message() -> int:
    if not discord_ops_configured():
        LOG.error("Discord ops is not configured.")
        return 2
    ok = notify_ops_event(
        "ops_test",
        "Discord ops test",
        description="If you can read this, backend notifications can reach this destination.",
        level="ok",
        fields={"When": now_et_label(), "Host API": os.environ.get("BTS_API_BASE") or "http://127.0.0.1:8000"},
        wait=True,
    )
    if ok:
        print("Sent Discord ops test message.")
        return 0
    print("Discord ops test message failed. Check credentials and channel permissions.")
    return 1


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Beyond the Stats Discord ops bot")
    parser.add_argument("--test", action="store_true", help="Send one test message and exit.")
    parser.add_argument("--poll-only", action="store_true", help="Watch /api/health without connecting to the Discord Gateway.")
    parser.add_argument("--api-base", default="", help="Backend base URL (default BTS_API_BASE or http://127.0.0.1:8000).")
    parser.add_argument("--interval", type=float, default=30.0, help="Health poll interval in seconds (default 30).")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(line_buffering=True)
        sys.stderr.reconfigure(line_buffering=True)
    except Exception:
        pass
    logging.basicConfig(
        level=logging.INFO,
        format="[%(asctime)s] %(name)s %(levelname)s %(message)s",
        force=True,
    )
    ca_path = ensure_ssl_certs()
    if ca_path:
        LOG.info("[discord] using CA bundle %s", ca_path)
    else:
        LOG.error("[discord] no CA bundle found; Discord HTTPS will fail certificate checks")
    load_ops_env()
    args = parse_args(argv)
    api_base = _api_base(args.api_base)
    if args.test:
        return send_test_message()
    if not acquire_discord_bot_singleton(SP_DIR):
        LOG.error("[discord] another Discord ops bot is already running; exiting to avoid a Gateway conflict")
        return 0
    write_discord_bot_script_stamp(SP_DIR)
    if args.poll_only or not (os.environ.get("DISCORD_BOT_TOKEN") or "").strip():
        return run_poll_only(api_base, args.interval)
    return run_gateway_bot(api_base, args.interval)


if __name__ == "__main__":
    raise SystemExit(main())
