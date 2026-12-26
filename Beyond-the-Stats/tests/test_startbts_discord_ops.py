"""startbts starts and stops the Discord ops bot with the backend."""
from __future__ import annotations

import os
import plistlib
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
APP = Path(__file__).resolve().parents[1]
for path in (ROOT, APP):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import startbts
from shared import discord_bot_process


class StartbtsDiscordModeTests(unittest.TestCase):
    def test_bot_token_selects_full_bot(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp)
            (app / ".env").write_text("DISCORD_BOT_TOKEN=abc\nDISCORD_CHANNEL_ID=1\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("DISCORD_BOT_TOKEN", None)
                os.environ.pop("DISCORD_WEBHOOK_URL", None)
                os.environ.pop("DISCORD_OPS_ENABLED", None)
                self.assertEqual(startbts.discord_ops_bot_mode(app), "bot")

    def test_export_prefix_and_split_env_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = root / "Beyond-the-Stats"
            app.mkdir()
            (app / ".env").write_text("MUTATION_API_TOKEN=abc\n", encoding="utf-8")
            (root / ".env").write_text("export DISCORD_BOT_TOKEN=xyz\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("DISCORD_BOT_TOKEN", None)
                os.environ.pop("DISCORD_WEBHOOK_URL", None)
                os.environ.pop("DISCORD_OPS_ENABLED", None)
                self.assertEqual(startbts.discord_ops_bot_mode(app), "bot")

    def test_skipped_start_still_writes_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp)
            with mock.patch.object(startbts, "discord_ops_bot_mode", return_value=None):
                # startbts.start_discord_ops_bot delegates to the shared module,
                # which reads credentials itself. Force the skip path there.
                with mock.patch.object(discord_bot_process, "discord_ops_bot_mode", return_value=None):
                    self.assertIsNone(startbts.start_discord_ops_bot(app))
            log_path = app / "Output" / "Logs" / "discord_ops_bot.log"
            self.assertTrue(log_path.is_file())
            self.assertIn("skipped", log_path.read_text(encoding="utf-8"))

    def test_repo_root_env_starts_full_bot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = root / "Beyond-the-Stats"
            app.mkdir()
            (root / ".env").write_text("DISCORD_BOT_TOKEN=abc\nDISCORD_CHANNEL_ID=1\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("DISCORD_BOT_TOKEN", None)
                os.environ.pop("DISCORD_WEBHOOK_URL", None)
                os.environ.pop("DISCORD_OPS_ENABLED", None)
                self.assertEqual(startbts.discord_ops_bot_mode(app), "bot")

    def test_webhook_only_selects_poll_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp)
            (app / ".env").write_text(
                "DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/1/abc\n",
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("DISCORD_BOT_TOKEN", None)
                os.environ.pop("DISCORD_WEBHOOK_URL", None)
                os.environ.pop("DISCORD_OPS_ENABLED", None)
                self.assertEqual(startbts.discord_ops_bot_mode(app), "poll")

    def test_disabled_or_missing_credentials_skips_bot(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp)
            (app / ".env").write_text(
                "DISCORD_BOT_TOKEN=abc\nDISCORD_OPS_ENABLED=0\n",
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("DISCORD_BOT_TOKEN", None)
                os.environ.pop("DISCORD_OPS_ENABLED", None)
                self.assertIsNone(startbts.discord_ops_bot_mode(app))
            (app / ".env").write_text("# empty\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("DISCORD_BOT_TOKEN", None)
                os.environ.pop("DISCORD_WEBHOOK_URL", None)
                self.assertIsNone(startbts.discord_ops_bot_mode(app))

    def test_extensionless_startbts_delegates_to_py(self):
        launcher = (ROOT / "startbts").read_text(encoding="utf-8")
        app_launcher = (APP / "startbts").read_text(encoding="utf-8")
        self.assertIn("startbts.py", launcher)
        self.assertIn("runpy.run_path", launcher)
        self.assertEqual(launcher, app_launcher)
        self.assertEqual(
            (ROOT / "startbts.py").read_text(encoding="utf-8"),
            (APP / "startbts.py").read_text(encoding="utf-8"),
        )

    def test_restart_starts_bot_before_launchd(self):
        order: list[str] = []

        def _start(_app):
            order.append("bot")
            return 1

        def _run(*_args, **_kwargs):
            order.append("launchd")
            result = mock.Mock()
            result.returncode = 0
            result.stdout = ""
            result.stderr = ""
            return result

        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp)
            with mock.patch.object(startbts, "start_discord_ops_bot", side_effect=_start):
                with mock.patch.object(startbts.subprocess, "run", side_effect=_run):
                    with mock.patch.object(startbts, "check_health", return_value=(True, '{"ok": true}')):
                        with mock.patch.object(startbts, "report_nfl_ready", return_value=True) as nfl_ready:
                            with mock.patch.object(startbts, "queue_nfl_after_soccer") as queue_nfl:
                                with mock.patch.object(startbts.time, "sleep"):
                                    startbts.restart_launchd_service(app)
        self.assertGreaterEqual(len(order), 2)
        self.assertEqual(order[0], "bot")
        self.assertIn("launchd", order)
        self.assertGreaterEqual(nfl_ready.call_count, 1)
        nfl_ready.assert_called_with(app)
        queue_nfl.assert_called_once_with(app, automatic=True)

    def test_resolve_app_dir_uses_launchd_install(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            install = home / "Soccer-Result-Predictor" / "Beyond-the-Stats"
            (install / "main").mkdir(parents=True)
            (install / "main" / "run_backend.py").write_text("# backend\n", encoding="utf-8")
            plist_dir = home / "Library" / "LaunchAgents"
            plist_dir.mkdir(parents=True)
            (plist_dir / "com.beyondthestats.backend.plist").write_bytes(
                plistlib.dumps({"WorkingDirectory": str(install)})
            )
            with mock.patch.object(startbts.Path, "home", return_value=home):
                with mock.patch.object(startbts, "find_directories", return_value=(home, home / "other")):
                    self.assertEqual(startbts.resolve_app_dir(), install)

    def test_nfl_runtime_check_imports_from_app_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp)
            (app / "nfl").mkdir()
            (app / "nfl" / "__init__.py").write_text("", encoding="utf-8")
            py_bin = APP / ".venv2" / "bin" / "python"
            with mock.patch.object(startbts, "backend_python", return_value=py_bin):
                ok, detail = startbts.check_nfl_runtime(app)
            self.assertTrue(ok, detail)


class StartbtsDiscordProcessTests(unittest.TestCase):
    def test_start_skipped_when_not_configured(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp)
            (app / "scripts").mkdir()
            (app / "scripts" / "discord_ops_bot.py").write_text("print('bot')\n", encoding="utf-8")
            with mock.patch.object(discord_bot_process, "discord_ops_bot_mode", return_value=None):
                with mock.patch.object(discord_bot_process.subprocess, "Popen") as popen:
                    self.assertIsNone(startbts.start_discord_ops_bot(app))
                    popen.assert_not_called()

    def test_start_spawns_bot_and_writes_pid(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp)
            (app / "scripts").mkdir()
            (app / "scripts" / "discord_ops_bot.py").write_text("print('bot')\n", encoding="utf-8")
            fake = mock.Mock()
            fake.pid = 4242
            fake.poll.return_value = None
            with mock.patch.object(discord_bot_process, "discord_ops_bot_mode", return_value="bot"):
                with mock.patch.object(discord_bot_process, "find_python_bin", return_value=Path("/usr/bin/python3")):
                    with mock.patch.object(discord_bot_process, "_python_can_import", return_value=True):
                        with mock.patch.object(discord_bot_process, "_wait_for_bot_ready", return_value=True):
                            with mock.patch.object(discord_bot_process, "_wait_for_slash_sync", return_value=True):
                                with mock.patch.object(discord_bot_process, "stop_discord_ops_bot"):
                                    with mock.patch.object(discord_bot_process.subprocess, "Popen", return_value=fake) as popen:
                                        pid = startbts.start_discord_ops_bot(app)
            self.assertEqual(pid, 4242)
            self.assertEqual((app / "Output" / "Logs" / "discord_ops_bot.pid").read_text(encoding="utf-8"), "4242")
            stamp = (app / "Output" / "Logs" / "discord_ops_bot.script").read_text(encoding="utf-8").strip()
            self.assertEqual(stamp, discord_bot_process.discord_ops_bot_script_fingerprint(app))
            cmd = popen.call_args[0][0]
            self.assertEqual(cmd[1], "-u")
            self.assertTrue(str(cmd[2]).endswith("discord_ops_bot.py"))
            self.assertNotIn("--poll-only", cmd)
            child_env = popen.call_args.kwargs.get("env") or {}
            self.assertTrue(child_env.get("SSL_CERT_FILE"))
            self.assertEqual(child_env.get("PYTHONUNBUFFERED"), "1")

    def test_webhook_mode_passes_poll_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp)
            (app / "scripts").mkdir()
            (app / "scripts" / "discord_ops_bot.py").write_text("print('bot')\n", encoding="utf-8")
            fake = mock.Mock()
            fake.pid = 7
            fake.poll.return_value = None
            with mock.patch.object(discord_bot_process, "discord_ops_bot_mode", return_value="poll"):
                with mock.patch.object(discord_bot_process, "find_python_bin", return_value=Path("/usr/bin/python3")):
                    with mock.patch.object(discord_bot_process, "_wait_for_bot_ready", return_value=True):
                        with mock.patch.object(discord_bot_process, "stop_discord_ops_bot"):
                            with mock.patch.object(discord_bot_process.subprocess, "Popen", return_value=fake) as popen:
                                startbts.start_discord_ops_bot(app)
            cmd = popen.call_args[0][0]
            self.assertEqual(cmd[1], "-u")
            self.assertIn("--poll-only", cmd)

    def test_ensure_leaves_running_bot(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp)
            with mock.patch.object(discord_bot_process, "_keep_one_discord_bot", return_value=99):
                with mock.patch.object(discord_bot_process.subprocess, "Popen") as popen:
                    pid = discord_bot_process.ensure_discord_ops_bot(app, printer=lambda _msg: None)
            self.assertEqual(pid, 99)
            popen.assert_not_called()

    def test_ensure_restarts_bot_when_script_hash_changed(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp)
            (app / "scripts").mkdir()
            script = app / "scripts" / "discord_ops_bot.py"
            script.write_text("print('old')\n", encoding="utf-8")
            log_dir = app / "Output" / "Logs"
            log_dir.mkdir(parents=True)
            (log_dir / "discord_ops_bot.script").write_text(
                discord_bot_process.discord_ops_bot_script_fingerprint(app) + "\n",
                encoding="utf-8",
            )
            script.write_text("print('new nfl commands')\n", encoding="utf-8")
            # Keeping a running bot rewrites the pid file. That used to hide the script change.
            (log_dir / "discord_ops_bot.pid").write_text("99", encoding="utf-8")
            fake = mock.Mock()
            fake.pid = 100
            fake.poll.return_value = None
            with mock.patch.object(discord_bot_process, "_keep_one_discord_bot", return_value=99):
                with mock.patch.object(discord_bot_process, "discord_ops_bot_mode", return_value="bot"):
                    with mock.patch.object(discord_bot_process, "find_python_bin", return_value=Path("/usr/bin/python3")):
                        with mock.patch.object(discord_bot_process, "_python_can_import", return_value=True):
                            with mock.patch.object(discord_bot_process, "_wait_for_bot_ready", return_value=True):
                                with mock.patch.object(discord_bot_process, "_wait_for_slash_sync", return_value=True):
                                    with mock.patch.object(discord_bot_process, "_stop_discord_ops_bot_unlocked"):
                                        with mock.patch.object(
                                            discord_bot_process.subprocess, "Popen", return_value=fake
                                        ) as popen:
                                            pid = discord_bot_process.ensure_discord_ops_bot(
                                                app, printer=lambda _msg: None
                                            )
            self.assertEqual(pid, 100)
            popen.assert_called_once()

    def test_ensure_leaves_bot_when_script_hash_matches(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp)
            (app / "scripts").mkdir()
            (app / "scripts" / "discord_ops_bot.py").write_text("print('bot')\n", encoding="utf-8")
            discord_bot_process.write_discord_bot_script_stamp(app)
            with mock.patch.object(discord_bot_process, "_keep_one_discord_bot", return_value=99):
                with mock.patch.object(discord_bot_process.subprocess, "Popen") as popen:
                    pid = discord_bot_process.ensure_discord_ops_bot(app, printer=lambda _msg: None)
            self.assertEqual(pid, 99)
            popen.assert_not_called()

    def test_keep_one_bot_stops_extras(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp)
            log_dir = app / "Output" / "Logs"
            log_dir.mkdir(parents=True)
            (log_dir / "discord_ops_bot.pid").write_text("11", encoding="utf-8")
            stopped: list[int] = []
            with mock.patch.object(discord_bot_process, "list_discord_ops_bot_pids", return_value=[11, 22]):
                with mock.patch.object(discord_bot_process, "_terminate_pid", side_effect=stopped.append):
                    keep = discord_bot_process._keep_one_discord_bot(app, lambda _msg: None)
            self.assertEqual(keep, 11)
            self.assertEqual(stopped, [22])
            self.assertEqual((log_dir / "discord_ops_bot.pid").read_text(encoding="utf-8"), "11")

    def test_stop_terminates_matching_pid(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp)
            log_dir = app / "Output" / "Logs"
            log_dir.mkdir(parents=True)
            (log_dir / "discord_ops_bot.pid").write_text("99", encoding="utf-8")
            running = {"alive": True}

            def _alive(_pid):
                return running["alive"]

            def _kill(_pid, _sig):
                running["alive"] = False

            with mock.patch.object(discord_bot_process, "list_discord_ops_bot_pids", return_value=[99]):
                with mock.patch.object(discord_bot_process, "_pid_is_running", side_effect=_alive):
                    with mock.patch.object(discord_bot_process, "_pid_looks_like_discord_bot", return_value=True):
                        with mock.patch.object(discord_bot_process.os, "kill", side_effect=_kill) as kill:
                            startbts.stop_discord_ops_bot(app)
            kill.assert_called_with(99, discord_bot_process.signal.SIGTERM)
            self.assertFalse((log_dir / "discord_ops_bot.pid").exists())

    def test_log_tail_ignores_previous_ssl_crash(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "discord_ops_bot.log"
            previous = (
                "aiohttp.client_exceptions.ClientConnectorCertificateError: "
                "Cannot connect to host discord.com:443 ssl:True "
                "[SSLCertVerificationError: certificate verify failed]\n"
            )
            log_path.write_text(previous, encoding="utf-8")
            offset = log_path.stat().st_size
            with log_path.open("a", encoding="utf-8") as handle:
                handle.write("[discord] logged in as BeyondTheStats#0001\n")
            lines: list[str] = []
            discord_bot_process._emit_log_tail(log_path, lines.append, start_offset=offset)
            joined = "\n".join(lines)
            self.assertIn("logged in as", joined)
            self.assertNotIn("CERTIFICATE_VERIFY_FAILED", joined)
            self.assertNotIn("ClientConnectorCertificateError", joined)

    def test_wait_for_login_ignores_previous_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "discord_ops_bot.log"
            log_path.write_text("[discord] logged in as OldBot#0001\n", encoding="utf-8")
            offset = log_path.stat().st_size
            proc = mock.Mock()
            proc.poll.return_value = None
            self.assertFalse(
                discord_bot_process._wait_for_bot_ready(
                    proc, log_path, "bot", timeout_s=0.3, start_offset=offset
                )
            )
            with log_path.open("a", encoding="utf-8") as handle:
                handle.write("[discord] logged in as NewBot#0001\n")
            self.assertTrue(
                discord_bot_process._wait_for_bot_ready(
                    proc, log_path, "bot", timeout_s=1.0, start_offset=offset
                )
            )


if __name__ == "__main__":
    unittest.main()
