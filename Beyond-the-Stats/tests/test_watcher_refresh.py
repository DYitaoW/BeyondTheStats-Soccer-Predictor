"""Watcher light-refresh labeling, MLS API fallback, and Discord log excerpts."""
from __future__ import annotations

import importlib.util
import io
import os
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
MAIN = ROOT / "main"
MLS_FILES = ROOT / "pipelines" / "mls" / "files"
SCRIPTS = ROOT / "scripts"
for path in (ROOT, MAIN, MLS_FILES, SCRIPTS, ROOT / "shared"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from shared import discord_ops
from shared import season_calendar
import discord_ops_bot


def _load_mls_upcoming():
    """Load the MLS script by path so Europe's identically named module cannot shadow it."""
    module_name = "mls_predict_upcoming_matchweek"
    if module_name in sys.modules:
        return sys.modules[module_name]
    spec = importlib.util.spec_from_file_location(
        module_name,
        MLS_FILES / "Predict_Upcoming_Matchweek.py",
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def _http_error(code: int, body: bytes = b'{"message":"Your API token is invalid.","errorCode":400}'):
    return urllib.error.HTTPError(
        "https://api.football-data.org/v4/competitions/MLS/matches",
        code,
        "error",
        hdrs=None,
        fp=io.BytesIO(body),
    )


class SeasonCalendarApiQueryTests(unittest.TestCase):
    def test_season_windows_omit_overlong_date_filters(self):
        params = season_calendar.football_data_upcoming_query_params(
            "United States/MLS",
            reference_date="2026-12-22",
        )
        self.assertEqual(params, {})

        europe = season_calendar.football_data_upcoming_query_params(
            "England/Premier League",
            reference_date="2026-12-22",
        )
        self.assertEqual(europe, {})

    def test_short_cup_window_uses_exclusive_date_to(self):
        params = season_calendar.football_data_upcoming_query_params(
            "England/FA Cup",
            reference_date="2026-12-22",
            is_cup=True,
            cup_lookahead_days=7,
        )
        self.assertEqual(params["dateFrom"], "2026-12-22")
        self.assertEqual(params["dateTo"], "2026-12-30")

    def test_upcoming_status_keeps_scheduled_and_timed(self):
        self.assertTrue(season_calendar.is_upcoming_football_data_match({"status": "SCHEDULED"}))
        self.assertTrue(season_calendar.is_upcoming_football_data_match({"status": "TIMED"}))
        self.assertFalse(season_calendar.is_upcoming_football_data_match({"status": "FINISHED"}))
        self.assertFalse(season_calendar.is_upcoming_football_data_match({"status": "IN_PLAY"}))


class MlsApiFallbackTests(unittest.TestCase):
    def test_http_400_falls_back_instead_of_raising(self):
        mls_upcoming = _load_mls_upcoming()

        with mock.patch.object(mls_upcoming.fda, "fetch_json", side_effect=_http_error(400)):
            fixtures = mls_upcoming.load_upcoming_matchweek_fixtures_from_api("bad-token", 14)
        self.assertTrue(fixtures.empty)

    def test_http_429_falls_back_instead_of_raising(self):
        mls_upcoming = _load_mls_upcoming()

        with mock.patch.object(mls_upcoming.fda, "fetch_json", side_effect=_http_error(429, b"rate limited")):
            fixtures = mls_upcoming.load_upcoming_matchweek_fixtures_from_api("token", 14)
        self.assertTrue(fixtures.empty)

    def test_api_query_does_not_send_season_long_dates(self):
        mls_upcoming = _load_mls_upcoming()

        captured = {}

        def _capture(url, headers=None, timeout=45, competition_name=""):
            captured["url"] = url
            return {
                "matches": [
                    {
                        "status": "TIMED",
                        "utcDate": "2026-12-28T20:00:00Z",
                        "homeTeam": {"name": "LA Galaxy"},
                        "awayTeam": {"name": "Seattle Sounders FC"},
                    },
                    {
                        "status": "FINISHED",
                        "utcDate": "2026-12-29T20:00:00Z",
                        "homeTeam": {"name": "Austin FC"},
                        "awayTeam": {"name": "FC Dallas"},
                    },
                ]
            }

        with mock.patch.object(mls_upcoming.fda, "fetch_json", side_effect=_capture):
            with mock.patch.object(
                mls_upcoming,
                "datetime",
                wraps=mls_upcoming.datetime,
            ):
                fixtures = mls_upcoming.load_upcoming_matchweek_fixtures_from_api("token", 14)

        self.assertNotIn("dateFrom=", captured["url"])
        self.assertNotIn("dateTo=", captured["url"])
        self.assertEqual(len(fixtures), 1)
        self.assertEqual(fixtures.iloc[0]["home_team"], "LA Galaxy")


class FailureLogExcerptTests(unittest.TestCase):
    def test_excerpt_returns_last_traceback(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "watcher.log"
            path.write_text(
                "starting\n"
                "Traceback (most recent call last):\n"
                "  File \"Predict_Upcoming_Matchweek.py\", line 1, in <module>\n"
                "RuntimeError: Could not fetch MLS fixtures from API (HTTP 400).\n",
                encoding="utf-8",
            )
            excerpt = discord_ops.excerpt_failure_log(path)
        self.assertIn("RuntimeError: Could not fetch MLS fixtures from API (HTTP 400).", excerpt)
        self.assertIn("Traceback (most recent call last):", excerpt)

    def test_excerpt_keeps_the_exception_when_clipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "watcher.log"
            path.write_text(
                "Traceback (most recent call last):\n"
                + ("  File \"Predict_Upcoming_Matchweek.py\", line 1, in <module>\n" * 40)
                + "RuntimeError: Could not fetch MLS fixtures from API (HTTP 400).\n",
                encoding="utf-8",
            )
            excerpt = discord_ops.excerpt_failure_log(path, limit=180)
        self.assertLessEqual(len(excerpt), 180)
        self.assertIn("RuntimeError: Could not fetch MLS fixtures from API (HTTP 400).", excerpt)

    def test_latest_watcher_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            older = root / "watcher-20261222-110000.log"
            newer = root / "watcher-20261222-120400.log"
            older.write_text("old\n", encoding="utf-8")
            newer.write_text("new\n", encoding="utf-8")
            os.utime(older, (1, 1))
            os.utime(newer, (2, 2))
            self.assertEqual(discord_ops.latest_matching_log(root, "watcher-*.log"), newer)


class WatcherNotifyTests(unittest.TestCase):
    def test_failed_step_names_script_and_includes_log_error(self):
        from Backend.server import BackendConfig, BackendServer, MLS_FILES_DIR

        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp)
            server = BackendServer(
                BackendConfig(serve_website=False, enable_watcher=False, log_dir=log_dir)
            )

            def _run(cmd, **kwargs):
                script = Path(str(cmd[1]))
                stdout = kwargs["stdout"]
                if script.parent.resolve() == MLS_FILES_DIR.resolve():
                    stdout.write(
                        "Traceback (most recent call last):\n"
                        "RuntimeError: Could not fetch MLS fixtures from API (HTTP 400).\n"
                    )
                    stdout.flush()
                    return mock.Mock(returncode=1)
                return mock.Mock(returncode=0)

            changed = Path("/tmp/upcoming_matchweek_predictions.csv")
            with mock.patch.dict(os.environ, {"FOOTBALL_DATA_API_TOKEN": "secret-token"}, clear=False):
                with mock.patch("Backend.server.subprocess.run", side_effect=_run) as run:
                    with mock.patch.object(server, "_notify_ops") as notify:
                        server._run_light_refresh(changed)

            self.assertTrue(run.called)
            mls_cmd = None
            for call in run.call_args_list:
                cmd = call.args[0]
                if Path(str(cmd[1])).parent.resolve() == MLS_FILES_DIR.resolve():
                    mls_cmd = cmd
                    self.assertEqual(call.kwargs["env"]["PYTHONUNBUFFERED"], "1")
                    self.assertEqual(call.kwargs["env"]["PYTHONIOENCODING"], "utf-8")
            self.assertIsNotNone(mls_cmd)
            self.assertIn("--api-token", mls_cmd)
            self.assertEqual(mls_cmd[mls_cmd.index("--api-token") + 1], "secret-token")
            self.assertNotIn("secret-token", server._format_cmd(mls_cmd))
            # The extra-leagues script has no --api-token option.
            from Backend.server import EXTRA_FILES_DIR

            extra_cmds = [
                call.args[0]
                for call in run.call_args_list
                if Path(str(call.args[0][1])).parent.resolve() == EXTRA_FILES_DIR.resolve()
            ]
            self.assertEqual(len(extra_cmds), 1)
            self.assertNotIn("--api-token", extra_cmds[0])

            notify.assert_called_once()
            fields = notify.call_args.kwargs["fields"]
            self.assertIn("mls Predict_Upcoming_Matchweek.py rc=1", fields["Failed steps"])
            self.assertNotIn("--window-days rc=1", fields["Failed steps"])
            self.assertTrue(str(fields["Log"]).startswith(str(log_dir)))
            self.assertIn("RuntimeError: Could not fetch MLS fixtures from API (HTTP 400).", fields["Error"])


class DiscordLogsCommandTests(unittest.TestCase):
    def test_logs_include_latest_watcher_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            logs = root / "Output" / "Logs"
            logs.mkdir(parents=True)
            watcher = logs / "watcher-20261222-120400.log"
            watcher.write_text(
                "Traceback (most recent call last):\n"
                "RuntimeError: Could not fetch MLS fixtures from API (HTTP 400).\n",
                encoding="utf-8",
            )
            with mock.patch.object(discord_ops_bot, "SP_DIR", root):
                with mock.patch.object(
                    discord_ops_bot,
                    "fetch_backend_text",
                    return_value=(200, "pipeline ok\n"),
                ):
                    text = discord_ops_bot.read_recent_backend_logs("http://127.0.0.1:8000")
        self.assertIn("pipeline ok", text)
        self.assertIn("watcher-20261222-120400.log", text)
        self.assertIn("Could not fetch MLS fixtures from API (HTTP 400).", text)


if __name__ == "__main__":
    unittest.main()
