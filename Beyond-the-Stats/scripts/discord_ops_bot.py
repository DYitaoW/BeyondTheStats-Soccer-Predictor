#!/usr/bin/env python3
"""Discord ops bot for Beyond the Stats.

The persistent backend posts lifecycle events (start, stop, daily refresh)
when Discord credentials are set. This process is the interactive half:

- Answers ``!bts ping``, ``!bts status``, and ``!bts help`` in the configured
  channel (or a DM from ``DISCORD_OPS_USER_ID``).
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
import sys
import threading
from pathlib import Path

SP_DIR = Path(__file__).resolve().parent.parent
if str(SP_DIR) not in sys.path:
    sys.path.insert(0, str(SP_DIR))

from shared.discord_ops import (  # noqa: E402
    BackendHealthWatch,
    discord_ops_configured,
    fetch_backend_snapshot,
    format_status_message,
    load_ops_env,
    notify_ops_event,
    now_et_label,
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


def handle_command(content: str, api_base: str) -> str | None:
    """Return a reply for a bot command, or None when the text is not a command."""
    prefix = _command_prefix()
    text = (content or "").strip()
    if not text.lower().startswith(prefix.lower()):
        return None
    rest = text[len(prefix) :].strip()
    command = (rest.split() or ["help"])[0].lower()
    if command in {"help", "?"}:
        return (
            f"Commands: `{prefix} ping`, `{prefix} status`, `{prefix} help`.\n"
            "The backend also posts when it starts, stops, or finishes a refresh."
        )
    if command == "ping":
        return f"pong · {now_et_label()}"
    if command in {"status", "health"}:
        snapshot = fetch_backend_snapshot(api_base)
        return format_status_message(snapshot)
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


def run_gateway_bot(api_base: str, interval_s: float) -> int:
    token = (os.environ.get("DISCORD_BOT_TOKEN") or "").strip()
    if not token:
        LOG.error("DISCORD_BOT_TOKEN is required unless --poll-only is set.")
        return 2
    try:
        import discord
    except ImportError:
        LOG.error("discord.py is not installed. pip install 'discord.py>=2.3,<3' or pass --poll-only.")
        return 2

    intents = discord.Intents.default()
    intents.message_content = True
    client = discord.Client(intents=intents)
    stop = threading.Event()

    @client.event
    async def on_ready() -> None:
        LOG.info("[discord] logged in as %s", client.user)
        notify_ops_event(
            "ops_bot_started",
            "Discord ops bot online",
            description=f"Watching `{api_base}/api/health`. Try `{_command_prefix()} status`.",
            level="ok",
            fields={"When": now_et_label()},
        )
        watcher = threading.Thread(
            target=_watch_loop,
            args=(api_base, interval_s, stop),
            name="discord-health-watch",
            daemon=True,
        )
        watcher.start()

    @client.event
    async def on_message(message: discord.Message) -> None:
        if message.author.bot:
            return
        is_dm = message.guild is None
        if not _message_allowed(str(message.channel.id), str(message.author.id), is_dm):
            return
        reply = handle_command(message.content, api_base)
        if reply:
            await message.channel.send(reply)

    try:
        client.run(token, log_handler=None)
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
    return 0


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
    logging.basicConfig(level=logging.INFO, format="[%(asctime)s] %(name)s %(levelname)s %(message)s")
    load_ops_env()
    args = parse_args(argv)
    api_base = _api_base(args.api_base)
    if args.test:
        return send_test_message()
    if args.poll_only or not (os.environ.get("DISCORD_BOT_TOKEN") or "").strip():
        return run_poll_only(api_base, args.interval)
    return run_gateway_bot(api_base, args.interval)


if __name__ == "__main__":
    raise SystemExit(main())
