"""Discord ops notifications: payload shaping, mute rules, and health watch."""
from __future__ import annotations

import os
import ssl
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
MAIN = ROOT / "main"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(MAIN) not in sys.path:
    sys.path.insert(0, str(MAIN))
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from shared import discord_ops
import discord_ops_bot


class DiscordOpsConfigTests(unittest.TestCase):
    def test_disabled_without_credentials(self):
        with mock.patch.dict(os.environ, {"DISCORD_OPS_ENABLED": "1"}, clear=False):
            os.environ.pop("DISCORD_WEBHOOK_URL", None)
            os.environ.pop("DISCORD_BOT_TOKEN", None)
            os.environ.pop("DISCORD_CHANNEL_ID", None)
            os.environ.pop("DISCORD_OPS_USER_ID", None)
            os.environ.pop("BTS_DISCORD_OPS_ALLOW_IN_TESTS", None)
            self.assertFalse(discord_ops.discord_ops_configured())
            self.assertFalse(discord_ops.notify_ops_event("backend_started", "Backend started"))

    def test_ensure_ssl_certs_sets_ca_bundle(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SSL_CERT_FILE", None)
            ca_path = discord_ops.ensure_ssl_certs()
            self.assertTrue(ca_path)
            self.assertTrue(Path(ca_path).is_file())
            self.assertEqual(os.environ.get("SSL_CERT_FILE"), ca_path)

    def test_default_ssl_context_uses_certifi_when_system_store_is_empty(self):
        original_create = discord_ops._ORIGINAL_CREATE_DEFAULT_CONTEXT
        ssl.create_default_context = original_create
        discord_ops._SSL_READY = False

        def empty_store(_context):
            return None

        with mock.patch.object(ssl.SSLContext, "set_default_verify_paths", empty_store):
            bare = original_create()
            self.assertEqual(bare.get_ca_certs(), [])
            ca_path = discord_ops.ensure_ssl_certs()
            self.assertTrue(ca_path)
            ctx = ssl.create_default_context()
            self.assertGreater(len(ctx.get_ca_certs()), 10)

    def test_ensure_ssl_certs_refreshes_imported_aiohttp_context(self):
        import aiohttp.connector as connector

        empty = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        connector._SSL_CONTEXT_VERIFIED = empty
        self.assertEqual(connector._SSL_CONTEXT_VERIFIED.get_ca_certs(), [])
        ca_path = discord_ops.ensure_ssl_certs()
        self.assertTrue(ca_path)
        self.assertGreater(len(connector._SSL_CONTEXT_VERIFIED.get_ca_certs()), 10)
        self.assertEqual(connector._SSL_CONTEXT_VERIFIED.verify_mode, ssl.CERT_REQUIRED)

    def test_ensure_ssl_certs_overrides_missing_ssl_cert_file(self):
        missing = str(Path(tempfile.gettempdir()) / "bts-missing-ca-bundle.pem")
        with mock.patch.dict(os.environ, {"SSL_CERT_FILE": missing}, clear=False):
            ca_path = discord_ops.ensure_ssl_certs()
            self.assertTrue(ca_path)
            self.assertTrue(Path(ca_path).is_file())
            self.assertEqual(os.environ.get("SSL_CERT_FILE"), ca_path)

    def test_tcp_connector_gets_ca_certs_after_ssl_setup(self):
        import asyncio
        import aiohttp

        discord_ops.ensure_ssl_certs()

        async def _check():
            conn = aiohttp.TCPConnector(limit=0)
            try:
                ssl_context = conn._ssl
                self.assertTrue(hasattr(ssl_context, "get_ca_certs"))
                self.assertGreater(len(ssl_context.get_ca_certs()), 10)
                self.assertEqual(ssl_context.verify_mode, ssl.CERT_REQUIRED)
            finally:
                await conn.close()

        asyncio.run(_check())

    def test_discord_ssl_status_reports_loaded_certs(self):
        status = discord_ops.discord_ssl_status()
        self.assertIn("ca=", status)
        self.assertRegex(status, r"certs=\d+")
        certs = int(status.split("certs=")[1].split()[0])
        self.assertGreater(certs, 10)

    def test_http_json_uses_certifi_ssl_context(self):
        captured = {}

        class _FakeResponse:
            status = 204

            def read(self):
                return b""

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        def fake_urlopen(_request, timeout=8, context=None):
            captured["timeout"] = timeout
            captured["context"] = context
            return _FakeResponse()

        with mock.patch.object(discord_ops.urllib.request, "urlopen", side_effect=fake_urlopen):
            status, _payload = discord_ops._http_json("GET", "https://discord.com/api/v10/gateway")
        self.assertEqual(status, 204)
        self.assertIsNotNone(captured.get("context"))
        self.assertGreater(len(captured["context"].get_ca_certs()), 0)

    def test_load_ops_env_reads_second_file_when_first_lacks_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = root / "Beyond-the-Stats"
            shared = app / "shared"
            shared.mkdir(parents=True)
            (app / ".env").write_text("MUTATION_API_TOKEN=abc\n", encoding="utf-8")
            (root / ".env").write_text("DISCORD_BOT_TOKEN=from-root\n", encoding="utf-8")
            with mock.patch.object(discord_ops, "_project_dir", return_value=app):
                with mock.patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("DISCORD_BOT_TOKEN", None)
                    discord_ops._ENV_LOADED = False
                    discord_ops.load_ops_env()
                    self.assertEqual(os.environ.get("DISCORD_BOT_TOKEN"), "from-root")
                    os.environ.pop("DISCORD_BOT_TOKEN", None)
                    discord_ops._ENV_LOADED = False

    def test_configured_with_webhook(self):
        env = {
            "DISCORD_OPS_ENABLED": "1",
            "DISCORD_WEBHOOK_URL": "https://discord.com/api/webhooks/1/abc",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            self.assertTrue(discord_ops.discord_ops_configured())

    def test_test_runner_mutes_delivery_by_default(self):
        env = {
            "DISCORD_OPS_ENABLED": "1",
            "DISCORD_WEBHOOK_URL": "https://discord.com/api/webhooks/1/abc",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            os.environ.pop("BTS_DISCORD_OPS_ALLOW_IN_TESTS", None)
            self.assertTrue(discord_ops._running_under_test_runner())
            self.assertFalse(discord_ops.discord_ops_enabled())

    def test_explicit_disable_wins(self):
        env = {
            "DISCORD_OPS_ENABLED": "0",
            "DISCORD_WEBHOOK_URL": "https://discord.com/api/webhooks/1/abc",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            self.assertFalse(discord_ops.discord_ops_configured())


class DiscordOpsPayloadTests(unittest.TestCase):
    def test_embed_includes_fields_and_truncates(self):
        payload = discord_ops.build_ops_payload(
            title="Daily refresh finished",
            description="ok",
            level="ok",
            fields={"Trigger": "scheduled", "Failed steps": "x" * 2000, "Empty": ""},
        )
        embed = payload["embeds"][0]
        self.assertEqual(embed["title"], "Daily refresh finished")
        names = [field["name"] for field in embed["fields"]]
        self.assertIn("Trigger", names)
        self.assertNotIn("Empty", names)
        failed = next(field for field in embed["fields"] if field["name"] == "Failed steps")
        self.assertLessEqual(len(failed["value"]), 1024)
        self.assertTrue(failed["value"].endswith("…"))

    def test_pipeline_labels(self):
        self.assertEqual(
            discord_ops.pipeline_event_label("scheduled", full_retrain=False),
            "Daily refresh",
        )
        self.assertEqual(
            discord_ops.pipeline_event_label("scheduled", full_retrain=True),
            "Daily refresh (full model retrain)",
        )
        self.assertEqual(discord_ops.pipeline_event_label("api"), "Manual refresh")
        self.assertEqual(discord_ops.pipeline_event_label("api-retrain", full_retrain=True), "Manual retrain")

    def test_automatic_refresh_is_quiet_unless_it_fails(self):
        self.assertFalse(discord_ops.should_notify_pipeline_event("scheduled", phase="started"))
        self.assertFalse(discord_ops.should_notify_pipeline_event("scheduled", phase="finished", ok=True))
        self.assertTrue(discord_ops.should_notify_pipeline_event("scheduled", phase="finished", ok=False))
        self.assertTrue(discord_ops.should_notify_pipeline_event("api", phase="started"))
        self.assertTrue(discord_ops.should_notify_pipeline_event("api", phase="finished", ok=True))

    def test_refresh_timestamp_converts_to_eastern(self):
        self.assertEqual(
            discord_ops.format_refresh_timestamp("2026-12-22T07:00:00+00:00"),
            "2026-12-22 02:00:00 ET",
        )


class DiscordOpsDeliveryTests(unittest.TestCase):
    def test_webhook_post_when_allowed_in_tests(self):
        env = {
            "DISCORD_OPS_ENABLED": "1",
            "DISCORD_WEBHOOK_URL": "https://discord.com/api/webhooks/1/abc",
            "BTS_DISCORD_OPS_ALLOW_IN_TESTS": "1",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            with mock.patch.object(discord_ops, "_http_json", return_value=(204, None)) as http:
                ok = discord_ops.notify_ops_event(
                    "backend_started",
                    "Backend started",
                    wait=True,
                    fields={"Host": "0.0.0.0:8000"},
                )
        self.assertTrue(ok)
        http.assert_called()
        args, kwargs = http.call_args
        self.assertEqual(args[0], "POST")
        self.assertEqual(args[1], env["DISCORD_WEBHOOK_URL"])
        self.assertEqual(kwargs["payload"]["embeds"][0]["title"], "Backend started")

    def test_bot_channel_post_uses_bot_authorization(self):
        env = {
            "DISCORD_OPS_ENABLED": "1",
            "DISCORD_BOT_TOKEN": "bot-token-value",
            "DISCORD_CHANNEL_ID": "1234567890",
            "BTS_DISCORD_OPS_ALLOW_IN_TESTS": "1",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            os.environ.pop("DISCORD_WEBHOOK_URL", None)
            with mock.patch.object(discord_ops, "_http_json", return_value=(200, {"id": "1"})) as http:
                ok = discord_ops.notify_ops_event("pipeline_finished", "Daily refresh finished", wait=True)
        self.assertTrue(ok)
        args, kwargs = http.call_args
        self.assertIn("/channels/1234567890/messages", args[1])
        self.assertEqual(kwargs["headers"]["Authorization"], "Bot bot-token-value")

    def test_automatic_posts_go_to_the_server_channel(self):
        env = {
            "DISCORD_OPS_ENABLED": "1",
            "DISCORD_BOT_TOKEN": "bot-token-value",
            "DISCORD_CHANNEL_ID": "1234567890",
            "DISCORD_OPS_USER_ID": "222",
            "BTS_DISCORD_OPS_ALLOW_IN_TESTS": "1",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            os.environ.pop("DISCORD_WEBHOOK_URL", None)
            self.assertEqual(discord_ops._destinations(), [("channel", "1234567890")])
            with mock.patch.object(discord_ops, "_http_json", return_value=(200, {"id": "1"})) as http:
                ok = discord_ops.notify_ops_event("backend_started", "Backend started", wait=True)
        self.assertTrue(ok)
        urls = [call.args[1] for call in http.call_args_list]
        self.assertEqual(urls, ["https://discord.com/api/v10/channels/1234567890/messages"])
        self.assertFalse(any("/users/@me/channels" in url for url in urls))

    def test_ops_user_id_alone_does_not_configure_automatic_posts(self):
        env = {
            "DISCORD_OPS_ENABLED": "1",
            "DISCORD_BOT_TOKEN": "bot-token-value",
            "DISCORD_OPS_USER_ID": "222",
            "BTS_DISCORD_OPS_ALLOW_IN_TESTS": "1",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            os.environ.pop("DISCORD_WEBHOOK_URL", None)
            os.environ.pop("DISCORD_CHANNEL_ID", None)
            self.assertFalse(discord_ops.discord_ops_configured())
            with mock.patch.object(discord_ops, "_http_json", return_value=(200, {"id": "1"})) as http:
                ok = discord_ops.notify_ops_event("backend_started", "Backend started", wait=True)
        self.assertFalse(ok)
        http.assert_not_called()


class DiscordHealthWatchTests(unittest.TestCase):
    def test_requires_two_failures_then_one_recovery(self):
        watch = discord_ops.BackendHealthWatch(fail_threshold=2, recover_threshold=1)
        self.assertIsNone(watch.observe(False))
        self.assertEqual(watch.observe(False), "backend_unreachable")
        self.assertIsNone(watch.observe(False))
        self.assertEqual(watch.observe(True), "backend_recovered")
        self.assertIsNone(watch.observe(True))

    def test_status_message_for_healthy_and_down(self):
        down = discord_ops.format_status_message({"ok": False, "error": "timed out"})
        self.assertIn("unreachable", down)
        up = discord_ops.format_status_message(
            {
                "ok": True,
                "health": {"status": "healthy"},
                "last_refresh_utc": "2026-12-22T07:00:00+00:00",
                "pipeline": {
                    "backend": {"trigger": "scheduled", "ok": True, "return_code": 0},
                    "failed_steps": ["cups_refresh"],
                },
            }
        )
        self.assertIn("healthy", up)
        self.assertIn("scheduled", up)
        self.assertIn("cups_refresh", up)


class DiscordBotCommandTests(unittest.TestCase):
    def test_help_and_unknown_command(self):
        with mock.patch.dict(os.environ, {"DISCORD_COMMAND_PREFIX": "!bts"}, clear=False):
            self.assertIsNone(discord_ops_bot.handle_command("hello", "http://127.0.0.1:8000"))
            help_text = discord_ops_bot.handle_command("!bts help", "http://127.0.0.1:8000")
            self.assertIn("!bts status", help_text or "")
            self.assertIn("/bts ping", help_text or "")
            unknown = discord_ops_bot.handle_command("!bts nope", "http://127.0.0.1:8000")
            self.assertIn("Unknown command", unknown or "")
            self.assertIn("/bts restart", help_text or "")
            self.assertIn("!bts lastrefresh", help_text or "")

    def test_mention_and_bare_commands_normalize_to_prefix(self):
        with mock.patch.dict(os.environ, {"DISCORD_COMMAND_PREFIX": "!bts"}, clear=False):
            self.assertEqual(
                discord_ops_bot.normalize_incoming_command("<@123> ping", "123"),
                "!bts ping",
            )
            self.assertEqual(
                discord_ops_bot.normalize_incoming_command("<@!123> !bts lastrefresh", "123"),
                "!bts lastrefresh",
            )
            self.assertEqual(discord_ops_bot.parse_command("!bts ping"), "ping")

    def test_message_content_intent_defaults_off(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DISCORD_MESSAGE_CONTENT_INTENT", None)
            self.assertFalse(discord_ops_bot._want_message_content_intent())
        with mock.patch.dict(os.environ, {"DISCORD_MESSAGE_CONTENT_INTENT": "1"}, clear=False):
            self.assertTrue(discord_ops_bot._want_message_content_intent())

    def test_slash_command_group_registers(self):
        import discord
        from discord import app_commands

        client = discord.Client(intents=discord.Intents.default())
        tree = app_commands.CommandTree(client)
        discord_ops_bot._register_slash_commands(tree, "http://127.0.0.1:8000")
        names = sorted(command.name for command in tree.get_commands())
        self.assertEqual(names, ["bts"])
        group = next(command for command in tree.get_commands() if command.name == "bts")
        child_names = sorted(child.name for child in group.commands)
        self.assertEqual(
            child_names,
            ["help", "lastrefresh", "logs", "nfl", "ping", "pipeline", "refresh", "restart", "retrain", "status"],
        )
        nested = next(child for child in group.commands if child.name == "nfl")
        self.assertEqual(
            sorted(child.name for child in nested.commands),
            ["matchup", "pipeline", "playoffs", "refresh", "retrain", "status", "tables", "team", "train"],
        )
        paths = discord_ops_bot._slash_command_paths(tree)
        self.assertIn("/bts nfl status", paths)
        self.assertIn("/bts nfl matchup", paths)
        self.assertIn("/bts nfl playoffs", paths)
        self.assertNotIn("/nfl playoffs", paths)

    def test_lastrefresh_is_public_and_formats_eastern_time(self):
        snapshot = {
            "ok": True,
            "health": {"status": "healthy"},
            "last_refresh_utc": "2026-12-22T07:00:00+00:00",
        }
        with mock.patch.dict(os.environ, {"DISCORD_COMMAND_PREFIX": "!bts"}, clear=False):
            with mock.patch.object(discord_ops_bot, "fetch_backend_snapshot", return_value=snapshot):
                reply = discord_ops_bot.handle_command("!bts lastrefresh", "http://127.0.0.1:8000")
        self.assertEqual(reply, "Last refresh: `2026-12-22 02:00:00 ET`")

    def test_channel_allowlist(self):
        env = {"DISCORD_CHANNEL_ID": "111", "DISCORD_OPS_USER_ID": "222"}
        with mock.patch.dict(os.environ, env, clear=False):
            self.assertTrue(discord_ops_bot._message_allowed("111", "999", False))
            self.assertFalse(discord_ops_bot._message_allowed("333", "999", False))
            self.assertTrue(discord_ops_bot._message_allowed("dm", "222", True))
            self.assertFalse(discord_ops_bot._message_allowed("dm", "999", True))

    def test_admin_commands_require_ops_user(self):
        env = {"DISCORD_COMMAND_PREFIX": "!bts", "DISCORD_OPS_USER_ID": "222"}
        with mock.patch.dict(os.environ, env, clear=False):
            denied = discord_ops_bot.handle_command("!bts restart", "http://127.0.0.1:8000", author_id="999")
            self.assertIn("limited to the configured Discord ops user", denied or "")
            allowed = discord_ops_bot.handle_command("!bts restart", "http://127.0.0.1:8000", author_id="222")
            self.assertIn("Restarting the backend", allowed or "")

    def test_admin_commands_need_ops_user_configured(self):
        with mock.patch.dict(os.environ, {"DISCORD_COMMAND_PREFIX": "!bts"}, clear=False):
            os.environ.pop("DISCORD_OPS_USER_ID", None)
            reply = discord_ops_bot.handle_command("!bts refresh", "http://127.0.0.1:8000", author_id="222")
            self.assertIn("DISCORD_OPS_USER_ID", reply or "")

    def test_nfl_matchup_command_formats_odds(self):
        payload = {
            "ok": True,
            "home_team": "MIA",
            "away_team": "BUF",
            "scheduled": {"gameday": "2026-09-14"},
            "home": {"probability": 0.4, "decimal": 2.5, "american": 150},
            "away": {"probability": 0.6, "decimal": 1.667, "american": -150},
        }
        with mock.patch.dict(os.environ, {"DISCORD_COMMAND_PREFIX": "!bts"}, clear=False):
            with mock.patch.object(discord_ops_bot, "_fetch_nfl_json", return_value=(200, payload)):
                reply = discord_ops_bot.handle_command("!bts nfl matchup Bills Dolphins", "http://127.0.0.1:8000")
        self.assertIn("BUF at MIA", reply or "")
        self.assertIn("American -150", reply or "")

    def test_nfl_train_requires_ops_user(self):
        env = {"DISCORD_COMMAND_PREFIX": "!bts", "DISCORD_OPS_USER_ID": "222"}
        with mock.patch.dict(os.environ, env, clear=False):
            denied = discord_ops_bot.handle_command(
                "!bts nfl train", "http://127.0.0.1:8000", author_id="999"
            )
            self.assertIn("limited to the configured Discord ops user", denied or "")
            with mock.patch.object(
                discord_ops_bot,
                "post_backend_admin",
                return_value=(200, {"ok": True, "train": {"metrics": {"accuracy": 0.63, "holdout_season": 2026}}}),
            ) as post:
                allowed = discord_ops_bot.handle_command(
                    "!bts nfl train", "http://127.0.0.1:8000", author_id="222"
                )
        post.assert_called_once_with("http://127.0.0.1:8000", "/api/nfl/retrain", timeout_s=180.0)
        self.assertIn("NFL train", allowed or "")

    def test_refresh_posts_admin_route(self):
        env = {"DISCORD_COMMAND_PREFIX": "!bts", "DISCORD_OPS_USER_ID": "222"}
        with mock.patch.dict(os.environ, env, clear=False):
            with mock.patch.object(
                discord_ops_bot,
                "post_backend_admin",
                return_value=(200, {"ok": True, "queued": True}),
            ) as post:
                reply = discord_ops_bot.handle_command("!bts refresh", "http://127.0.0.1:8000", author_id="222")
        post.assert_called_once_with("http://127.0.0.1:8000", "/api/refresh")
        self.assertIn("Refresh accepted", reply or "")

    def test_pipeline_formats_failed_steps(self):
        env = {"DISCORD_COMMAND_PREFIX": "!bts", "DISCORD_OPS_USER_ID": "222"}
        snapshot = {
            "ok": True,
            "health": {"status": "healthy"},
            "last_refresh_utc": "2026-12-22T07:00:00+00:00",
            "pipeline": {
                "backend": {"trigger": "scheduled", "ok": False, "return_code": 1},
                "failed_steps": ["cups_refresh"],
                "pipeline": {"steps": {"cups_refresh": False, "mls": True}},
            },
        }
        with mock.patch.dict(os.environ, env, clear=False):
            with mock.patch.object(discord_ops_bot, "fetch_backend_snapshot", return_value=snapshot):
                reply = discord_ops_bot.handle_command("!bts pipeline", "http://127.0.0.1:8000", author_id="222")
        self.assertIn("cups_refresh", reply or "")
        self.assertIn("1/2", reply or "")


class BackendNotifyHookTests(unittest.TestCase):
    def test_notify_ops_swallows_import_or_send_errors(self):
        from Backend.server import BackendConfig, BackendServer

        server = BackendServer(BackendConfig(serve_website=False, enable_watcher=False))
        with mock.patch("shared.discord_ops.notify_ops_event", side_effect=RuntimeError("boom")):
            with mock.patch("Backend.server.LOG.exception"):
                server._notify_ops("backend_started", "Backend started")

    def test_pipeline_finished_posts_once(self):
        from Backend.server import BackendConfig, BackendServer

        server = BackendServer(BackendConfig(serve_website=False, enable_watcher=False))
        proc = mock.Mock()
        proc.returncode = 0
        proc._bts_trigger = "api"
        proc._bts_full_retrain = False
        with mock.patch.object(server, "_notify_ops") as notify:
            server._notify_pipeline_finished(proc)
            self.assertEqual(notify.call_count, 1)
            self.assertEqual(notify.call_args[0][0], "pipeline_finished")
            self.assertIn("finished", notify.call_args[0][1])

    def test_successful_scheduled_refresh_stays_quiet(self):
        from Backend.server import BackendConfig, BackendServer

        server = BackendServer(BackendConfig(serve_website=False, enable_watcher=False))
        proc = mock.Mock()
        proc.returncode = 0
        proc._bts_trigger = "scheduled"
        proc._bts_full_retrain = False
        with mock.patch.object(server, "_notify_ops") as notify:
            server._notify_pipeline_finished(proc)
            notify.assert_not_called()

    def test_run_forever_starts_discord_bot_before_backend_notify(self):
        from Backend.server import BackendConfig, BackendServer

        server = BackendServer(BackendConfig(serve_website=False, enable_watcher=False))
        order: list[str] = []

        def _ensure():
            order.append("bot")

        def _notify(*_args, **_kwargs):
            order.append("notify")
            server.stop()

        with mock.patch.object(server, "_ensure_discord_ops_bot", side_effect=_ensure):
            with mock.patch.object(server, "_notify_ops", side_effect=_notify):
                with mock.patch.object(server, "_start_memory_monitor"):
                    with mock.patch.object(server, "_log_banner"):
                        with mock.patch.object(server, "_scheduler_loop"):
                            server.run_forever()
        self.assertEqual(order[:2], ["bot", "notify"])

    def test_ensure_discord_bot_is_muted_under_unittest(self):
        from Backend.server import BackendConfig, BackendServer

        server = BackendServer(BackendConfig(serve_website=False, enable_watcher=False))
        with mock.patch("shared.discord_bot_process.ensure_discord_ops_bot") as ensure:
            server._ensure_discord_ops_bot()
            ensure.assert_not_called()


if __name__ == "__main__":
    unittest.main()
