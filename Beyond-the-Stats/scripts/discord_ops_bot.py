#!/usr/bin/env python3
"""Discord ops bot for Beyond the Stats.

The persistent backend posts lifecycle events (start, stop, daily refresh)
when Discord credentials are set. This process is the interactive half:

- Answers ``!bts ping``, ``!bts status``, and ``!bts help`` in the configured
  channel (or a DM from ``DISCORD_OPS_USER_ID``).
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

from shared.discord_bot_process import acquire_discord_bot_singleton  # noqa: E402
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
PUBLIC_COMMANDS = {"ping", "status", "health", "lastrefresh", "last-refresh", "refreshed", "help", "?"}
KNOWN_COMMANDS = ADMIN_COMMANDS | PUBLIC_COMMANDS
DISCORD_MESSAGE_LIMIT = 1800
SLOW_COMMANDS = {"status", "health", "lastrefresh", "last-refresh", "refreshed", "pipeline", "logs", "refresh", "retrain"}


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
            f"`/bts retrain`, `/bts pipeline`, `/bts logs`.\n"
            "A successful automatic daily refresh stays quiet. Failures and on-demand refreshes still post."
        )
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
        LOG.error("Discord ops is not configured. Set DISCORD_WEBHOOK_URL or DISCORD_BOT_TOKEN + DISCORD_CHANNEL_ID.")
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
    synced = {"value": False}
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
                await _sync_slash_commands(self)
                synced["value"] = True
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

    async def _sync_slash_commands(client: OpsClient) -> None:
        guild = None
        channel_id = _allowed_channel_id()
        if channel_id:
            try:
                channel = client.get_channel(int(channel_id)) or await client.fetch_channel(int(channel_id))
                guild = getattr(channel, "guild", None)
            except Exception:
                LOG.exception("[discord] could not resolve DISCORD_CHANNEL_ID=%s for slash-command sync", channel_id)
        try:
            if guild is not None:
                client.tree.copy_global_to(guild=guild)
                synced_cmds = await client.tree.sync(guild=guild)
                LOG.info("[discord] synced %s guild slash commands to %s", len(synced_cmds), guild.id)
            else:
                synced_cmds = await client.tree.sync()
                LOG.info("[discord] synced %s global slash commands", len(synced_cmds))
        except discord.Forbidden:
            LOG.error(
                "[discord] slash-command sync forbidden. Re-invite the bot with the "
                "applications.commands scope, then restart."
            )
        except Exception:
            LOG.exception("[discord] slash-command sync failed")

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

    tree.add_command(BtsGroup())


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
    if args.poll_only or not (os.environ.get("DISCORD_BOT_TOKEN") or "").strip():
        return run_poll_only(api_base, args.interval)
    return run_gateway_bot(api_base, args.interval)


if __name__ == "__main__":
    raise SystemExit(main())
