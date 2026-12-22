#!/usr/bin/env python3
"""NFL pipeline waits for soccer and can be requested on its own."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
MAIN = ROOT / "main"
for path in (ROOT, MAIN):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from Backend.server import BackendConfig, BackendServer  # noqa: E402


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


if __name__ == "__main__":
    unittest.main()
