"""startbts starts and stops the Discord ops bot with the backend."""
from __future__ import annotations

import os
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


class StartbtsDiscordProcessTests(unittest.TestCase):
    def test_start_skipped_when_not_configured(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp)
            (app / "scripts").mkdir()
            (app / "scripts" / "discord_ops_bot.py").write_text("print('bot')\n", encoding="utf-8")
            with mock.patch.object(startbts, "discord_ops_bot_mode", return_value=None):
                with mock.patch.object(startbts.subprocess, "Popen") as popen:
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
            with mock.patch.object(startbts, "discord_ops_bot_mode", return_value="bot"):
                with mock.patch.object(startbts, "find_python_bin", return_value=Path("/usr/bin/python3")):
                    with mock.patch.object(startbts, "stop_discord_ops_bot"):
                        with mock.patch.object(startbts.subprocess, "Popen", return_value=fake) as popen:
                            with mock.patch.object(startbts.time, "sleep"):
                                pid = startbts.start_discord_ops_bot(app)
            self.assertEqual(pid, 4242)
            self.assertEqual((app / "Output" / "Logs" / "discord_ops_bot.pid").read_text(encoding="utf-8"), "4242")
            cmd = popen.call_args[0][0]
            self.assertTrue(str(cmd[1]).endswith("discord_ops_bot.py"))
            self.assertNotIn("--poll-only", cmd)

    def test_webhook_mode_passes_poll_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp)
            (app / "scripts").mkdir()
            (app / "scripts" / "discord_ops_bot.py").write_text("print('bot')\n", encoding="utf-8")
            fake = mock.Mock()
            fake.pid = 7
            fake.poll.return_value = None
            with mock.patch.object(startbts, "discord_ops_bot_mode", return_value="poll"):
                with mock.patch.object(startbts, "find_python_bin", return_value=Path("/usr/bin/python3")):
                    with mock.patch.object(startbts, "stop_discord_ops_bot"):
                        with mock.patch.object(startbts.subprocess, "Popen", return_value=fake) as popen:
                            with mock.patch.object(startbts.time, "sleep"):
                                startbts.start_discord_ops_bot(app)
            self.assertIn("--poll-only", popen.call_args[0][0])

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

            with mock.patch.object(startbts, "_pid_is_running", side_effect=_alive):
                with mock.patch.object(startbts, "_pid_looks_like_discord_bot", return_value=True):
                    with mock.patch.object(startbts.os, "kill", side_effect=_kill) as kill:
                        startbts.stop_discord_ops_bot(app)
            kill.assert_called_with(99, startbts.signal.SIGTERM)
            self.assertFalse((log_dir / "discord_ops_bot.pid").exists())


if __name__ == "__main__":
    unittest.main()
