#!/usr/bin/env python3
"""NFL pipeline waits for soccer and can be requested on its own."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
MAIN = ROOT / "main"
for path in (ROOT, MAIN):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import Backend.server as server_module  # noqa: E402
from Backend.server import BackendConfig, BackendServer  # noqa: E402
from shared import discord_ops  # noqa: E402


class NflPipelinePriorityTests(unittest.TestCase):
    def setUp(self):
        self.server = BackendServer(BackendConfig(serve_website=False, enable_watcher=False))

    def test_nfl_queues_while_soccer_is_running(self):
        soccer = mock.Mock()
        soccer.poll.return_value = None
        self.server._pipeline_proc = soccer
        with mock.patch.object(self.server, "_start_nfl_pipeline") as start:
            started = self.server.request_nfl_pipeline(trigger="startup", retrain=False)
        self.assertTrue(started)
        start.assert_not_called()
        self.assertEqual(self.server._nfl_pending["trigger"], "startup")

    def test_pending_nfl_starts_after_soccer_finishes(self):
        self.server._nfl_pending = {"trigger": "scheduled", "retrain": True}
        self.server._pipeline_proc = None
        with mock.patch.object(self.server, "_start_nfl_pipeline", return_value=True) as start:
            self.server._start_pending_nfl()
        start.assert_called_once_with(trigger="scheduled", retrain=True)
        self.assertIsNone(self.server._nfl_pending)

    def test_nfl_starts_immediately_when_soccer_is_idle(self):
        with mock.patch.object(self.server, "_start_nfl_pipeline", return_value=True) as start:
            started = self.server.request_nfl_pipeline(trigger="api", retrain=False)
        self.assertTrue(started)
        start.assert_called_once_with(trigger="api", retrain=False)


class NflDiscordNoticeTests(unittest.TestCase):
    """Automatic NFL runs post only on failure; manual runs post start and finish."""

    def setUp(self):
        self.server = BackendServer(BackendConfig(serve_website=False, enable_watcher=False))
        self.tmp = tempfile.TemporaryDirectory()
        self.status_file = Path(self.tmp.name) / "pipeline_status.json"

    def tearDown(self):
        self.tmp.cleanup()

    def _finish(self, trigger, ok):
        self.status_file.write_text(json.dumps({"ok": ok, "error": None if ok else "boom"}), encoding="utf-8")
        proc = mock.Mock(returncode=0 if ok else 1)
        proc._bts_trigger = trigger
        proc._bts_retrain = False
        with mock.patch.object(server_module._paths, "NFL_PIPELINE_STATUS_FILE", self.status_file):
            with mock.patch.object(self.server, "_notify_ops") as notify:
                self.server._nfl_done(proc)
        return notify

    def _start(self, trigger):
        proc = mock.Mock(pid=4321)
        proc.stdout.readline.return_value = ""
        with mock.patch.object(server_module.subprocess, "Popen", return_value=proc):
            with mock.patch.object(self.server, "_notify_ops") as notify:
                self.assertTrue(self.server._start_nfl_pipeline(trigger=trigger, retrain=False))
        return notify

    def test_policy(self):
        for trigger in ("scheduled", "startup", "daily"):
            self.assertFalse(discord_ops.should_notify_nfl_event(trigger, phase="started"))
            self.assertFalse(discord_ops.should_notify_nfl_event(trigger, phase="finished", ok=True))
            self.assertTrue(discord_ops.should_notify_nfl_event(trigger, phase="finished", ok=False))
        for trigger in ("api", "api-retrain", "manual"):
            self.assertTrue(discord_ops.should_notify_nfl_event(trigger, phase="started"))
            self.assertTrue(discord_ops.should_notify_nfl_event(trigger, phase="finished", ok=True))

    def test_scheduled_run_is_quiet_unless_it_fails(self):
        self._start("scheduled").assert_not_called()
        self._finish("scheduled", ok=True).assert_not_called()
        failed = self._finish("scheduled", ok=False)
        failed.assert_called_once()
        self.assertEqual(failed.call_args.args[1], "NFL pipeline failed")

    def test_startup_run_is_quiet(self):
        self._start("startup").assert_not_called()
        self._finish("startup", ok=True).assert_not_called()

    def test_manual_run_posts_start_and_finish(self):
        self.assertEqual(self._start("api").call_args.args[0], "nfl_pipeline_started")
        self.assertEqual(self._finish("api", ok=True).call_args.args[1], "NFL pipeline finished")


if __name__ == "__main__":
    unittest.main()
