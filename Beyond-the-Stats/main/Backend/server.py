"""
BackendServer: persistent orchestrator that runs the website and the
data pipeline together.

Responsibilities:
- Spawn the Flask web server in a background thread (or, on Linux/macOS,
  a separate process via ``gunicorn`` if installed).
- Schedule the full daily pipeline at a configured wall-clock time
  (default 02:00 America/New_York) using :class:`Backend.scheduler`.
- Spawn a :class:`FutureGamesWatcher` that re-runs the upcoming-matchweek
  script when the source CSVs change.
- Start a :class:`MemoryMonitor` that watches the process group and
  backs off the pipeline if RAM approaches the configured ceiling.
- Provide a single :py:meth:`run_forever` entry point and a thread-safe
  :py:meth:`stop` for graceful shutdown on SIGINT / SIGTERM.

The class deliberately keeps no module-level globals; everything goes
through the constructor so the server can be unit-tested.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

# Apple Silicon fork safety for multiprocessing libraries
os.environ.setdefault("OBJC_DISABLE_INITIALIZE_FORK_SAFETY", "YES")

from .memory import MemoryMonitor, MemoryReading
from .scheduler import FutureGamesWatcher, next_run_after, seconds_until

LOG = logging.getLogger("backend.server")

DEFAULT_REFRESH_HOUR = 2
DEFAULT_REFRESH_MINUTE = 0
DEFAULT_REFRESH_TZ = "America/New_York"


def _detect_safe_memory_limit_gb(fallback: float = 12.0) -> float:
    """Auto-scale RAM ceiling so the backend leaves headroom for the desktop OS and other servers."""
    override = os.environ.get("BTS_MEMORY_LIMIT_GB", "").strip()
    if override:
        try:
            return float(override)
        except ValueError:
            pass
    try:
        if sys.platform == "darwin":
            out = subprocess.check_output(["sysctl", "-n", "hw.memsize"], text=True).strip()
            total_gb = float(out) / (1024 ** 3)
            # Use at most 60% of physical memory on a shared Mac, bounded between 4.0 and 24.0 GB
            return round(max(4.0, min(24.0, total_gb * 0.60)), 1)
        import psutil
        total_gb = float(psutil.virtual_memory().total) / (1024 ** 3)
        return round(max(4.0, min(24.0, total_gb * 0.60)), 1)
    except Exception:
        return fallback


DEFAULT_MEMORY_LIMIT_GB = _detect_safe_memory_limit_gb()
DEFAULT_WATCHER_INTERVAL_S = 300.0
DEFAULT_PIPELINE_TIMEOUT_S = 6 * 3600  # 6 hours for the full daily run

# main/Backend/server.py → Beyond-the-Stats/
SP_DIR = Path(__file__).resolve().parent.parent.parent
PROJECT_ROOT = SP_DIR.parent  # repo root
WEBSITE_DIR = SP_DIR / "Website"
OUTPUT_DIR = SP_DIR / "Output"
MAIN_DIR = SP_DIR / "main"

if str(SP_DIR) not in sys.path:
    sys.path.insert(0, str(SP_DIR))
if str(MAIN_DIR) not in sys.path:
    sys.path.insert(0, str(MAIN_DIR))
if str(SP_DIR / "shared") not in sys.path:
    sys.path.insert(0, str(SP_DIR / "shared"))
import pipeline_log  # noqa: E402
import model_cache_util  # noqa: E402
from shared import paths as _paths  # noqa: E402

_paths.ensure_output_dirs()
EUROPE_FILES_DIR = _paths.EUROPE_FILES_DIR
MLS_FILES_DIR = _paths.MLS_FILES_DIR
EXTRA_FILES_DIR = _paths.EXTRA_FILES_DIR
DAILY_PIPELINE = _paths.DAILY_PIPELINE
LIVE_RESULTS_UPDATER = _paths.LIVE_RESULTS_UPDATER
BACKEND_RUN_STATUS_FILE = _paths.BACKEND_RUN_STATUS_FILE
OUTPUT_LOGS_DIR = _paths.OUTPUT_LOGS_DIR

def _warm_website_caches() -> None:
    """Preload competition history so the first league-data request is warm."""
    try:
        if str(WEBSITE_DIR) not in sys.path:
            sys.path.insert(0, str(WEBSITE_DIR))
        from competition_rules import warm_competition_games_cache

        warm_competition_games_cache(force=True)
    except Exception:
        LOG.exception("[flask] failed to warm competition games cache")


@dataclass
class BackendConfig:
    """All tunable knobs for the backend server."""

    # Website
    serve_website: bool = True
    host: str = "0.0.0.0"
    port: int = field(
        default_factory=lambda: int(os.environ.get("PORT", "8000" if sys.platform == "darwin" else "5000"))
    )
    use_gunicorn: bool = True  # auto-falls-back to Flask dev server on Windows

    # Pipeline
    daily_refresh_hour: int = DEFAULT_REFRESH_HOUR
    daily_refresh_minute: int = DEFAULT_REFRESH_MINUTE
    daily_refresh_tz: str = DEFAULT_REFRESH_TZ
    # Full model retrain: twice weekly (0=Mon ... 6=Sun). Default Tue + Fri.
    weekly_model_refresh_days: tuple[int, ...] = (1, 4)
    weekly_model_refresh_hour: int = DEFAULT_REFRESH_HOUR
    weekly_model_refresh_minute: int = DEFAULT_REFRESH_MINUTE
    pipeline_workers: int = 1  # always sequential (global->MLS->extra->cups); >1 ignored
    pipeline_competition_workers: int = 0  # 0 = auto
    pipeline_window_days: int = 365
    pipeline_national_window_days: int = 90
    pipeline_continue_on_error: bool = True
    pipeline_skip_mls: bool = False
    pipeline_skip_extra: bool = False
    pipeline_skip_global: bool = False
    pipeline_timeout_s: int = DEFAULT_PIPELINE_TIMEOUT_S
    # Manual backend/DB restarts do NOT kick a full pipeline by default.
    # Scheduled runs trigger at daily_refresh_hour/minute. Override with
    # PIPELINE_RUN_ON_START=1 or --run-on-start if an immediate run is desired.
    run_on_start: bool = False

    # Future-games watcher
    enable_watcher: bool = True
    watcher_interval_s: float = DEFAULT_WATCHER_INTERVAL_S
    watcher_window_days: int = 365  # how far ahead the watcher re-runs

    # Resource limits
    memory_limit_gb: float = field(default_factory=lambda: DEFAULT_MEMORY_LIMIT_GB)

    # Misc
    log_dir: Path = field(default_factory=lambda: OUTPUT_LOGS_DIR)


class BackendServer:
    """Single-process orchestrator. Use :py:meth:`run_forever` to start."""

    def __init__(self, config: Optional[BackendConfig] = None) -> None:
        self.config = config or BackendConfig()
        self._stop = threading.Event()
        self._pipeline_lock = threading.Lock()
        self._pipeline_proc: Optional[subprocess.Popen] = None
        self._last_run: Optional[datetime] = None
        self._last_status: Optional[bool] = None
        self._scheduler_thread: Optional[threading.Thread] = None
        self._watcher: Optional[FutureGamesWatcher] = None
        self._memory_monitor: Optional[MemoryMonitor] = None
        self._pipeline_started_monotonic: Optional[float] = None
        self._pipeline_full_retrain: bool = False
        self._pipeline_timeout_hit: bool = False
        self._pipeline_kill_reason: Optional[str] = None
        self._nfl_proc: Optional[subprocess.Popen] = None
        self._nfl_pending: Optional[dict] = None
        self._nfl_started_monotonic: Optional[float] = None

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def run_forever(self) -> None:
        """Boot every component and block until :py:meth:`stop` is called.

        Gunicorn's Arbiter **must** run on the main thread (it registers
        signal handlers internally).  The scheduler loop, watcher, and
        memory monitor all run in daemon background threads instead.
        """
        self._ensure_discord_ops_bot()
        self._log_banner()
        self._notify_ops(
            "backend_started",
            "Backend started",
            description="The persistent backend process is up. This also fires after a reboot or launchd restart.",
            level="ok",
            fields={
                "Host": f"{self.config.host}:{self.config.port}",
                "Refresh": f"{self.config.daily_refresh_hour:02d}:{self.config.daily_refresh_minute:02d} {self.config.daily_refresh_tz}",
                "Run on start": str(self.config.run_on_start),
            },
        )

        # All non-Flask services run in background daemon threads.
        self._start_memory_monitor()
        if self.config.enable_watcher:
            self._start_watcher()
        if self.config.run_on_start:
            pipeline_enabled = os.environ.get("PIPELINE_ENABLED", "1").strip().lower() in {"1", "true", "yes"}
            if pipeline_enabled:
                full_on_start = os.environ.get(
                    "PIPELINE_FULL_RETRAIN_ON_START", "0"
                ).strip().lower() in {"1", "true", "yes"}
                self._run_pipeline_in_background(
                    trigger="startup",
                    full_retrain=full_on_start,
                )
            else:
                LOG.warning("[startup] PIPELINE_ENABLED=0 — skipping startup pipeline run")
        else:
            LOG.info(
                "[startup] run_on_start=False — skipping startup pipeline run (waiting for scheduled refresh at %02d:%02d %s)",
                self.config.daily_refresh_hour,
                self.config.daily_refresh_minute,
                self.config.daily_refresh_tz,
            )
        # NFL always waits until soccer is idle. startbts and launchd both
        # reach this path; soccer keeps the higher nice value and runs first.
        self.request_nfl_pipeline(trigger="startup", retrain=False)

        self._scheduler_thread = threading.Thread(
            target=self._scheduler_loop, name="daily-scheduler", daemon=True
        )
        self._scheduler_thread.start()

        if self.config.serve_website:
            try:
                if self._use_gunicorn():
                    # Gunicorn runs here on the main thread (blocking).
                    self._run_gunicorn()
                else:
                    # Flask dev server also runs on the main thread (blocking).
                    self._run_flask_dev()
            finally:
                # Guarantee background services (watcher, memory monitor, and
                # the pipeline subprocess tree) are torn down even when the web
                # server exits via KeyboardInterrupt or an exception.
                self._shutdown()
        else:
            # No website — just wait for the shutdown signal.
            try:
                while not self._stop.is_set():
                    self._stop.wait(timeout=1.0)
            except KeyboardInterrupt:
                LOG.info("[backend] keyboard interrupt")
            finally:
                self._shutdown()

    def stop(self) -> None:
        self._stop.set()

    # ------------------------------------------------------------------
    # Flask
    # ------------------------------------------------------------------

    def _use_gunicorn(self) -> bool:
        """Whether gunicorn should be used on this platform.

        Gunicorn uses os.fork() to spawn worker processes. On macOS (Darwin),
        forking in a process with active background threads (like our scheduler,
        memory monitor, and watcher) causes macOS libobjc to crash with SIGABRT
        ('+[NSMutableString initialize] may have been in progress in another thread
        when fork() was called'). Direct uvicorn avoids fork() entirely and is
        safe, fast, and native on macOS. Gunicorn is only used on Linux.
        """
        override = os.environ.get("BTS_USE_GUNICORN", "").strip().lower()
        if override in {"1", "true", "yes"}:
            return self._gunicorn_available()
        if override in {"0", "false", "no"}:
            return False

        return (
            self.config.use_gunicorn
            and sys.platform.startswith("linux")
            and self._gunicorn_available()
        )

    def _gunicorn_available(self) -> bool:
        try:
            import gunicorn  # noqa: F401

            return True
        except Exception:
            return False

    def _run_gunicorn(self) -> None:
        """Run gunicorn with uvicorn worker in-process via ``gunicorn.app.base.BaseApplication``."""
        from gunicorn.app.base import BaseApplication

        # Single worker with uvicorn.workers.UvicornWorker for ASGI FastAPI
        workers = 1

        class FastAPIApp(BaseApplication):
            def __init__(inner_self, app, options=None):
                inner_self.options = options or {}
                inner_self.application = app
                super().__init__()

            def load(inner_self):
                return inner_self.application

            def load_config(inner_self):
                for key, value in inner_self.options.items():
                    inner_self.cfg.set(key, value)

        options = {
            "bind": f"{self.config.host}:{self.config.port}",
            "workers": workers,
            "worker_class": "uvicorn.workers.UvicornWorker",
            "timeout": 120,
            "graceful_timeout": 30,
            "accesslog": "-",
            "errorlog": "-",
        }
        try:
            sys.path.insert(0, str(WEBSITE_DIR))
            import app as website_app

            website_app.app.config["_backend_refresh"] = self._run_pipeline_in_background
            website_app.app.config["_backend_nfl"] = self.request_nfl_pipeline
            options["post_worker_init"] = lambda _worker: (
                _warm_website_caches(),
            )
            FastAPIApp(website_app.app, options).run()
        except Exception as exc:
            if "Address already in use" in str(exc) or getattr(exc, "errno", None) == 48:
                if self.config.port == 5000 and sys.platform == "darwin":
                    LOG.error(
                        "[web] Port 5000 is occupied. On macOS Monterey+, Apple AirPlay Receiver "
                        "(ControlCenter) uses port 5000 by default. Set PORT=8000 (or pass --port 8000) "
                        "or disable AirPlay Receiver in macOS System Settings -> General -> AirDrop & AirPlay."
                    )
            LOG.exception("[web] gunicorn crashed: %s -- falling back to direct uvicorn", exc)
            self._run_flask_dev()

    def _run_flask_dev(self) -> None:
        sys.path.insert(0, str(WEBSITE_DIR))
        try:
            import app as website_app
        except Exception as exc:
            LOG.error("[web] failed to import website app: %s", exc)
            return

        website_app.app.config["_backend_refresh"] = self._run_pipeline_in_background
        website_app.app.config["_backend_nfl"] = self.request_nfl_pipeline
        try:
            _warm_website_caches()
        except Exception:
            LOG.exception("[web] failed to warm caches")
        try:
            import uvicorn
            uvicorn.run(
                website_app.app,
                host=self.config.host,
                port=self.config.port,
                log_level="info",
            )
        except Exception as exc:
            if "Address already in use" in str(exc) or getattr(exc, "errno", None) == 48:
                if self.config.port == 5000 and sys.platform == "darwin":
                    LOG.error(
                        "[web] Port 5000 is occupied. On macOS Monterey+, Apple AirPlay Receiver "
                        "(ControlCenter) uses port 5000 by default. Set PORT=8000 (or pass --port 8000) "
                        "or disable AirPlay Receiver in macOS System Settings -> General -> AirDrop & AirPlay."
                    )
            LOG.exception("[web] uvicorn server crashed: %s", exc)

    # ------------------------------------------------------------------
    # Memory
    # ------------------------------------------------------------------

    def _start_memory_monitor(self) -> None:
        def on_exceeded(reading: MemoryReading) -> None:
            LOG.error(
                "[memory] process group at %.1f MB / %.1f MB (%.1f%%); pausing pipeline",
                reading.rss_mb,
                reading.limit_mb,
                reading.utilization_pct,
            )
            try:
                pipeline_log.append_line(
                    f"[memory] EXCEEDED limit: {reading.rss_mb:.1f} MB / "
                    f"{reading.limit_mb:.1f} MB ({reading.utilization_pct:.1f}%); "
                    "sending SIGTERM to pipeline process group "
                    "(Daily_Pipeline will print 'Shutdown requested')"
                )
            except Exception:
                pass
            self._pipeline_kill_reason = "memory_limit"
            self._notify_ops(
                "memory_limit",
                "Memory limit reached",
                description="The process group exceeded the RAM budget. The pipeline was stopped.",
                level="error",
                fields={
                    "RSS MB": f"{reading.rss_mb:.1f}",
                    "Limit MB": f"{reading.limit_mb:.1f}",
                    "Used": f"{reading.utilization_pct:.1f}%",
                },
            )
            self._kill_pipeline_blocking()
            # Ensure the reader/reaper path can finish; if the proc is already
            # gone, unlock so the next scheduled run is not blocked.
            self._reap_pipeline()

        def on_warn(reading: MemoryReading) -> None:
            LOG.warning(
                "[memory] process group at %.1f MB / %.1f MB (%.1f%%)",
                reading.rss_mb,
                reading.limit_mb,
                reading.utilization_pct,
            )

        self._memory_monitor = MemoryMonitor(
            limit_gb=self.config.memory_limit_gb,
            poll_interval_s=30.0,
            on_exceeded=on_exceeded,
            on_warn=on_warn,
        )
        self._memory_monitor.start()

    # ------------------------------------------------------------------
    # Pipeline
    # ------------------------------------------------------------------

    def _run_pipeline_in_background(self, trigger: str = "scheduled", full_retrain: bool = False, wait_for_lock: bool = False) -> bool:
        """Spawn the daily pipeline as a subprocess. Non-blocking.

        Returns True when a new subprocess was started, False when skipped.
        """
        # Reap any finished pipeline before checking the lock
        self._reap_pipeline()

        if wait_for_lock:
            # Scheduled runs: wait for lock (up to 10 min) so daily 2 AM run isn't skipped
            if not self._pipeline_lock.acquire(blocking=True, timeout=600):
                LOG.warning("[pipeline] timed out waiting for lock; force-killing stuck process trigger=%s", trigger)
                self._kill_pipeline_blocking()
                self._reap_pipeline()
                # Force-acquire now that the process is dead
                if not self._pipeline_lock.acquire(blocking=True, timeout=30):
                    # Lock can remain held when the reader thread crashed before
                    # unlock, memory-kill left an orphan holder, or the watcher
                    # is mid-refresh. Scheduled runs are authoritative — force
                    # release once the pipeline subprocess is gone.
                    proc = self._pipeline_proc
                    if proc is None or proc.poll() is not None:
                        LOG.warning(
                            "[pipeline] force-releasing orphaned lock after kill trigger=%s",
                            trigger,
                        )
                        self._release_lock()
                        if not self._pipeline_lock.acquire(blocking=False):
                            LOG.error(
                                "[pipeline] still cannot acquire lock after force-kill; skipping trigger=%s",
                                trigger,
                            )
                            return False
                    else:
                        LOG.error(
                            "[pipeline] still cannot acquire lock after force-kill; skipping trigger=%s",
                            trigger,
                        )
                        return False
        else:
            # Manual triggers: don't wait, skip if locked
            if not self._pipeline_lock.acquire(blocking=False):
                LOG.info("[pipeline] already running; skipping trigger=%s", trigger)
                return False

        skip_reason = None
        if self._memory_monitor is not None:
            reading = self._memory_monitor.current()
            if reading.utilization_pct >= 100.0:
                skip_reason = (
                    f"over memory budget ({reading.rss_mb:.1f} MB / "
                    f"{reading.limit_mb:.1f} MB)"
                )
        if skip_reason:
            LOG.error("[pipeline] %s -- skipping trigger=%s", skip_reason, trigger)
            self._notify_ops(
                "pipeline_skipped",
                "Pipeline skipped",
                description=skip_reason,
                level="warn",
                fields={"Trigger": trigger, "Full retrain": str(full_retrain)},
            )
            self._release_lock()
            return False

        try:
            cmd = self._build_pipeline_cmd(full_retrain=full_retrain)
            LOG.info("[pipeline] starting (trigger=%s, full_retrain=%s) -> journald", trigger, full_retrain)
            # Do not special-case Premier League onto PATH B. When unset, every
            # league uses the normal PATH A/B gates (current-season CSV → full
            # sim counts; PATH B only when no usable CSV).
            force_path_b = os.environ.get("BTS_FORCE_PATH_B", "").strip()
            # Full pipeline by default (download + train + upcoming + tables + cups).
            # Set BTS_TABLES_ONLY=1 only when intentionally shortening a backend run.
            tables_only = os.environ.get("BTS_TABLES_ONLY", "0").strip() or "0"
            if tables_only.lower() in {"1", "true", "yes"}:
                LOG.info(
                    "[pipeline] tables-only / shortened backend: "
                    "league download/train skipped; cup upcoming + Track_Cup_Results still run"
                )
            else:
                LOG.info("[pipeline] full pipeline (BTS_TABLES_ONLY=%r)", tables_only)
            if force_path_b:
                LOG.info("[pipeline] BTS_FORCE_PATH_B=%r (PATH B override)", force_path_b)
            subprocess_env = {
                **os.environ,
                "PYTHONIOENCODING": "utf-8",
                "PYTHONUNBUFFERED": "1",
                "BTS_BACKEND_MANAGED": "1",
                "BTS_TABLES_ONLY": tables_only,
                # So Run_All_Pipeline sizes competition workers for the monitor
                # ceiling (e.g. 14 GB), not bare-metal RAM which can be much larger.
                "BTS_MEMORY_LIMIT_GB": str(self.config.memory_limit_gb),
            }
            try:
                import certifi
                subprocess_env.setdefault("SSL_CERT_FILE", certifi.where())
            except Exception:
                pass
            if force_path_b:
                subprocess_env["BTS_FORCE_PATH_B"] = force_path_b
            pipeline_log.start_run(trigger=trigger, reset=True)
            popen_kwargs = {
                "cwd": str(PROJECT_ROOT),
                "stdout": subprocess.PIPE,
                "stderr": subprocess.STDOUT,
                "text": True,
                "env": subprocess_env,
                "start_new_session": True,
            }
            if sys.platform != "win32":
                # Give user desktop tasks and other servers priority over heavy background training
                nice_val = int(os.getenv("SOCCER_PIPELINE_NICE", "5"))
                popen_kwargs["preexec_fn"] = lambda: os.nice(nice_val)
            proc = subprocess.Popen(cmd, **popen_kwargs)
            proc._bts_trigger = trigger  # type: ignore[attr-defined]
            proc._bts_full_retrain = full_retrain  # type: ignore[attr-defined]
            self._pipeline_proc = proc
            self._pipeline_started_monotonic = time.monotonic()
            self._pipeline_full_retrain = full_retrain
            self._pipeline_timeout_hit = False
            self._pipeline_kill_reason = None
            self._tee_pipeline_output()
            from shared.discord_ops import pipeline_event_label, should_notify_pipeline_event

            if should_notify_pipeline_event(trigger, phase="started"):
                self._notify_ops(
                    "pipeline_started",
                    f"{pipeline_event_label(trigger, full_retrain=full_retrain)} started",
                    description="The data pipeline is running. A second message will follow when it finishes.",
                    level="info",
                    fields={
                        "Trigger": trigger,
                        "Full retrain": str(full_retrain),
                        "PID": str(proc.pid),
                    },
                )
            return True
        except Exception as exc:
            LOG.exception("[pipeline] failed to start")
            self._notify_ops(
                "pipeline_failed_to_start",
                "Pipeline failed to start",
                description=str(exc),
                level="error",
                fields={"Trigger": trigger, "Full retrain": str(full_retrain)},
            )
            self._pipeline_proc = None
            self._release_lock()
            return False

    def _release_lock(self) -> None:
        """Safely release the pipeline lock."""
        try:
            self._pipeline_lock.release()
        except RuntimeError:
            pass

    def _tee_pipeline_output(self) -> None:
        """Relay subprocess stdout to LOG (journald)."""
        proc = self._pipeline_proc

        def _reader():
            try:
                for line in iter(proc.stdout.readline, ""):
                    LOG.info("[pipeline] %s", line.rstrip("\n\r"))
                    try:
                        pipeline_log.append_line(line.rstrip("\n\r"))
                    except Exception:
                        pass
            except Exception:
                LOG.exception("[pipeline] output reader failed")
            finally:
                if proc.stdout and not proc.stdout.closed:
                    proc.stdout.close()
                # Reap immediately when the process exits (don't wait for scheduler tick)
                try:
                    rc = proc.wait(timeout=5)
                except Exception:
                    rc = proc.poll()
                if rc is not None:
                    try:
                        self._pipeline_done(proc)
                    except Exception:
                        LOG.exception("[pipeline] _pipeline_done in reader failed")
                    self._pipeline_proc = None

        t = threading.Thread(target=_reader, daemon=True)
        t.start()

    def _kill_pipeline_blocking(self) -> None:
        """Terminate the pipeline and its entire process tree.

        The pipeline is spawned with start_new_session=True (its own process
        group / console), and it in turn spawns child steps (e.g. the extra
        Project_League_Table) with their own new session. A plain terminate()
        on the pipeline pid would leave those grandchildren orphaned. On
        Windows use taskkill /T to walk the tree; on POSIX kill the group.
        """
        proc = self._pipeline_proc
        if proc is None or proc.poll() is not None:
            return
        pid = proc.pid
        LOG.warning("[pipeline] terminating pid %d and its process tree", pid)
        try:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    capture_output=True,
                    timeout=15,
                )
            else:
                try:
                    os.killpg(pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
        except Exception:
            pass
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            LOG.error("[pipeline] tree kill ignored -- force-killing pid %d", pid)
            try:
                if os.name == "nt":
                    subprocess.run(
                        ["taskkill", "/PID", str(pid), "/T", "/F"],
                        capture_output=True,
                        timeout=15,
                    )
                else:
                    try:
                        os.killpg(pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
            except Exception:
                pass

    def _pipeline_done(self, proc: subprocess.Popen) -> None:
        """Finalize a finished pipeline subprocess and always release the lock."""
        if getattr(proc, "_bts_finalized", False):
            return
        proc._bts_finalized = True  # type: ignore[attr-defined]
        try:
            rc = proc.returncode
            self._last_run = datetime.now()
            self._last_status = rc == 0
            LOG.info(
                "[pipeline] finished rc=%s last_run=%s last_status=%s",
                rc,
                self._last_run.isoformat(),
                self._last_status,
            )
            try:
                status_path = BACKEND_RUN_STATUS_FILE
                status_path.parent.mkdir(parents=True, exist_ok=True)
                status_path.write_text(
                    json.dumps({
                        "finished_utc": self._last_run.replace(microsecond=0).isoformat(),
                        "return_code": rc,
                        "ok": rc == 0,
                        "trigger": getattr(proc, "_bts_trigger", "unknown"),
                        "log_file": str(pipeline_log.log_path()),
                    }, indent=2),
                    encoding="utf-8",
                )
                pipeline_log.append_line(
                    f"=== Backend pipeline subprocess finished rc={rc} trigger={getattr(proc, '_bts_trigger', 'unknown')} ==="
                )
            except Exception:
                LOG.exception("[pipeline] could not write backend_run_status.json")
            # Propagate the finish time to the Flask app so /api/stats returns it.
            try:
                import app as website_app
                website_app.set_last_pipeline_run(self._last_run)
                website_app._save_last_refresh()
                website_app._save_last_data_refresh()
                website_app._invalidate_prediction_caches(reload_contexts=True)
            except Exception:
                pass
            self._notify_pipeline_finished(proc)
        finally:
            # Always unlock so a crash during status/cache updates cannot
            # permanently block scheduled runs.
            self._release_lock()
            self._start_pending_nfl()

    def _any_model_cache_missing(self) -> bool:
        """Return True when any enabled sub-pipeline has no loadable model cache file."""
        specs: list[tuple[str, str]] = []
        if not self.config.pipeline_skip_global:
            specs.append(("global", str(EUROPE_FILES_DIR / "Predict_Match.py")))
        if not self.config.pipeline_skip_mls:
            specs.append(("mls", str(MLS_FILES_DIR / "Predict_Match.py")))
        if not self.config.pipeline_skip_extra:
            specs.append(("extra", str(EXTRA_FILES_DIR / "Predict_Match.py")))
        needs, reasons = model_cache_util.any_pipeline_cache_needs_rebuild(specs)
        for line in reasons:
            LOG.info("[pipeline] startup model-cache check: %s", line)
        return needs

    def _build_pipeline_cmd(self, full_retrain: bool = True) -> list[str]:
        cfg = self.config
        cmd = [
            sys.executable,
            str(DAILY_PIPELINE),
            "--once",
            "--workers",
            str(cfg.pipeline_workers),
            "--competition-workers",
            str(cfg.pipeline_competition_workers),
            "--window-days",
            str(cfg.pipeline_window_days),
            "--national-window-days",
            str(cfg.pipeline_national_window_days),
        ]
        if cfg.pipeline_continue_on_error:
            cmd.append("--continue-on-error")
        if cfg.pipeline_skip_mls:
            cmd.append("--skip-mls")
        if cfg.pipeline_skip_extra:
            cmd.append("--skip-extra")
        if cfg.pipeline_skip_global:
            cmd.append("--skip-global")
        if not full_retrain:
            cmd.append("--skip-model-train")
        return cmd

    # ------------------------------------------------------------------
    # Watcher
    # ------------------------------------------------------------------

    def _start_watcher(self) -> None:
        def on_change(changed_path):
            if not self._pipeline_lock.acquire(blocking=False):
                LOG.info("[watcher] pipeline running; skipping change in %s", changed_path)
                return
            try:
                self._run_light_refresh(changed_path)
            finally:
                try:
                    self._pipeline_lock.release()
                except RuntimeError:
                    pass

        self._watcher = FutureGamesWatcher(
            project_root=PROJECT_ROOT,
            poll_interval_s=self.config.watcher_interval_s,
            refresh_callback=on_change,
            bootstrap=False,  # startup refresh is owned by the scheduler
        )
        self._watcher.start()

    def _run_light_refresh(self, changed_path: Optional[Path]) -> None:
        """Re-run the upcoming-matchweek script for each sub-pipeline.

        This is a cheap refresh -- it does NOT touch the model cache, the
        trained historical data, or the projections. It only re-predicts
        fixtures in the configured window so newly added games show up in
        the website + iOS feed within a few minutes of appearing in the
        source feed.
        """
        log_path = self.config.log_dir / f"watcher-{datetime.now():%Y%m%d-%H%M%S}.log"
        log_fh = log_path.open("w", encoding="utf-8")
        window_days = str(self.config.watcher_window_days)
        api_token = self._football_data_api_token()
        child_env = self._child_process_env()
        cmd_global = self._upcoming_refresh_cmd(
            EUROPE_FILES_DIR / "Predict_Upcoming_Matchweek.py",
            window_days,
            api_token,
        )
        cmd_mls = self._upcoming_refresh_cmd(
            MLS_FILES_DIR / "Predict_Upcoming_Matchweek.py",
            window_days,
            api_token,
        )
        # Extra leagues come from ESPN and the script has no --api-token
        # option (passing one makes argparse exit with an error), the same
        # as the extra step in Run_All_Pipeline.
        cmd_extra = self._upcoming_refresh_cmd(
            EXTRA_FILES_DIR / "Predict_Upcoming_Matchweek.py",
            window_days,
            "",
        )
        failed_steps: list[str] = []
        try:
            for cmd in (cmd_global, cmd_mls, cmd_extra):
                LOG.info("[watcher] %s", self._format_cmd(cmd))
                proc = subprocess.run(
                    cmd,
                    cwd=str(PROJECT_ROOT),
                    stdout=log_fh,
                    stderr=subprocess.STDOUT,
                    env=child_env,
                )
                if proc.returncode != 0:
                    label = self._watcher_step_label(cmd, proc.returncode)
                    LOG.warning("[watcher] step %s", label)
                    failed_steps.append(label)
            # Settle live results so newly-completed matches move into the
            # accuracy history and the website's "settled" counts update.
            settle_cmd = [sys.executable, str(LIVE_RESULTS_UPDATER)]
            LOG.info("[watcher] %s", self._format_cmd(settle_cmd))
            settle_proc = subprocess.run(
                settle_cmd,
                cwd=str(PROJECT_ROOT),
                stdout=log_fh,
                stderr=subprocess.STDOUT,
                env=child_env,
            )
            if settle_proc.returncode != 0:
                failed_steps.append(
                    self._watcher_step_label(settle_cmd, settle_proc.returncode)
                )
            if failed_steps:
                log_fh.flush()
                fields = {
                    "Changed": str(changed_path) if changed_path else "unknown",
                    "Failed steps": ", ".join(failed_steps),
                    "Log": str(log_path),
                }
                excerpt = ""
                try:
                    from shared.discord_ops import excerpt_failure_log

                    excerpt = excerpt_failure_log(log_path)
                except Exception:
                    LOG.exception("[watcher] failed to read watcher log excerpt")
                if excerpt:
                    fields["Error"] = excerpt
                self._notify_ops(
                    "watcher_failed",
                    "Fixture watcher refresh failed",
                    description="A light upcoming-matchweek refresh exited with an error.",
                    level="error",
                    fields=fields,
                )
        finally:
            log_fh.close()

    def _football_data_api_token(self) -> str:
        """Return the same football-data token the daily pipeline uses."""
        env_token = os.environ.get("FOOTBALL_DATA_API_TOKEN", "").strip()
        if env_token:
            return env_token
        keys_file = EUROPE_FILES_DIR / "local_api_keys.json"
        if not keys_file.is_file():
            return ""
        try:
            payload = json.loads(keys_file.read_text(encoding="utf-8"))
        except Exception:
            return ""
        return str(payload.get("FOOTBALL_DATA_API_TOKEN", "")).strip()

    def _child_process_env(self) -> dict[str, str]:
        env = {
            **os.environ,
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUNBUFFERED": "1",
        }
        try:
            import certifi

            env.setdefault("SSL_CERT_FILE", certifi.where())
        except Exception:
            pass
        return env

    @staticmethod
    def _upcoming_refresh_cmd(script: Path, window_days: str, api_token: str) -> list[str]:
        cmd = [
            sys.executable,
            str(script),
            "--window-days",
            str(window_days),
        ]
        if api_token:
            cmd.extend(["--api-token", api_token])
        return cmd

    @staticmethod
    def _format_cmd(cmd: list) -> str:
        parts: list[str] = []
        hide_next = False
        for item in cmd:
            text = str(item)
            if hide_next:
                parts.append("***")
                hide_next = False
                continue
            parts.append(text)
            if text == "--api-token":
                hide_next = True
        return " ".join(parts)

    @staticmethod
    def _watcher_step_label(cmd: list, returncode: int) -> str:
        script = Path(str(cmd[1])) if len(cmd) > 1 else Path("step")
        region = {
            EUROPE_FILES_DIR.resolve(): "europe",
            MLS_FILES_DIR.resolve(): "mls",
            EXTRA_FILES_DIR.resolve(): "extra",
        }.get(script.parent.resolve() if script.parent.exists() else script.parent, "")
        if script.name == Path(str(LIVE_RESULTS_UPDATER)).name:
            region = "settle"
        label = f"{region} {script.name}".strip()
        return f"{label} rc={returncode}"

    # ------------------------------------------------------------------
    # Scheduler loop
    # ------------------------------------------------------------------

    def _is_model_refresh_day(self, dt: datetime) -> bool:
        """Return True if dt falls on a configured model-retrain day (Tue/Fri by default)."""
        return dt.weekday() in self.config.weekly_model_refresh_days

    def _scheduler_loop(self) -> None:
        while not self._stop.is_set():
            now = datetime.now()
            # Determine next target time: if today is model refresh day, use weekly
            # model refresh time; otherwise use daily refresh time.
            if self._is_model_refresh_day(now):
                target_hour = self.config.weekly_model_refresh_hour
                target_minute = self.config.weekly_model_refresh_minute
            else:
                target_hour = self.config.daily_refresh_hour
                target_minute = self.config.daily_refresh_minute

            target = next_run_after(
                now=now,
                hour=target_hour,
                minute=target_minute,
                tz_name=self.config.daily_refresh_tz,
            )
            wait_s = seconds_until(target)
            LOG.info(
                "[scheduler] next %s pipeline at %s (in %.1f h)",
                "full model retrain (Tue/Fri)" if self._is_model_refresh_day(target) else "light refresh",
                target.isoformat(),
                wait_s / 3600.0,
            )
            # Sleep in 30-second ticks so shutdown is responsive.
            end = time.monotonic() + wait_s
            while not self._stop.is_set() and time.monotonic() < end:
                self._stop.wait(timeout=30.0)
                self._reap_pipeline()
            if self._stop.is_set():
                break
            is_model_day = self._is_model_refresh_day(target)
            pipeline_enabled = os.environ.get("PIPELINE_ENABLED", "1").strip().lower() in {"1", "true", "yes"}
            if not pipeline_enabled:
                LOG.warning("[scheduler] PIPELINE_ENABLED=0 — skipping scheduled pipeline run")
                self._notify_ops(
                    "pipeline_skipped",
                    "Scheduled refresh skipped",
                    description="PIPELINE_ENABLED=0, so the daily refresh did not run.",
                    level="warn",
                    fields={"Trigger": "scheduled"},
                )
                continue
            self._run_pipeline_in_background(trigger="scheduled", full_retrain=is_model_day, wait_for_lock=True)
            # Wait for completion (or up to timeout) so we don't fire
            # another scheduled run while the previous is still going.
            self._wait_for_pipeline(timeout_s=self.config.pipeline_timeout_s)
            self.request_nfl_pipeline(trigger="scheduled", retrain=is_model_day)
            self._wait_for_nfl(timeout_s=1800)

    def _soccer_pipeline_running(self) -> bool:
        proc = self._pipeline_proc
        return proc is not None and proc.poll() is None

    def request_nfl_pipeline(self, trigger: str = "manual", retrain: bool = False) -> bool:
        """Queue or start the NFL job. Soccer always runs first when both are requested."""
        if os.environ.get("NFL_PIPELINE_ENABLED", "1").strip().lower() not in {"1", "true", "yes"}:
            LOG.info("[nfl] NFL_PIPELINE_ENABLED=0 — skipping trigger=%s", trigger)
            return False
        self._reap_nfl()
        pending_retrain = bool(retrain) or bool((self._nfl_pending or {}).get("retrain"))
        if self._soccer_pipeline_running():
            self._nfl_pending = {"trigger": trigger, "retrain": pending_retrain}
            LOG.info("[nfl] soccer pipeline is running; NFL queued trigger=%s retrain=%s", trigger, pending_retrain)
            return True
        if self._nfl_proc is not None and self._nfl_proc.poll() is None:
            if pending_retrain and not getattr(self._nfl_proc, "_bts_retrain", False):
                self._nfl_pending = {"trigger": trigger, "retrain": True}
            LOG.info("[nfl] already running; request noted trigger=%s", trigger)
            return True
        return self._start_nfl_pipeline(trigger=trigger, retrain=pending_retrain)

    def _start_pending_nfl(self) -> None:
        pending = self._nfl_pending
        if not pending or self._soccer_pipeline_running():
            return
        self._nfl_pending = None
        self._start_nfl_pipeline(trigger=str(pending.get("trigger") or "queued"), retrain=bool(pending.get("retrain")))

    def _start_nfl_pipeline(self, *, trigger: str, retrain: bool) -> bool:
        cmd = [sys.executable, "-m", "nfl", "pipeline", "--mode", "retrain" if retrain else "refresh", "--trigger", trigger]
        env = {**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"}
        popen_kwargs = {
            "cwd": str(SP_DIR),
            "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT,
            "text": True,
            "env": env,
            "start_new_session": True,
        }
        if sys.platform != "win32":
            # Soccer uses nice 5. NFL yields so a soccer run keeps priority.
            nice_val = int(os.getenv("NFL_PIPELINE_NICE", "10"))
            popen_kwargs["preexec_fn"] = lambda: os.nice(nice_val)
        try:
            proc = subprocess.Popen(cmd, **popen_kwargs)
        except Exception:
            LOG.exception("[nfl] failed to start")
            self._notify_ops("nfl_pipeline_failed", "NFL pipeline failed to start", level="error", fields={"Trigger": trigger})
            return False
        proc._bts_trigger = trigger  # type: ignore[attr-defined]
        proc._bts_retrain = retrain  # type: ignore[attr-defined]
        self._nfl_proc = proc
        self._nfl_started_monotonic = time.monotonic()
        LOG.info("[nfl] starting trigger=%s retrain=%s pid=%s", trigger, retrain, proc.pid)
        from shared.discord_ops import should_notify_nfl_event

        # Daily and startup NFL runs stay quiet unless they fail.
        if should_notify_nfl_event(trigger, phase="started"):
            self._notify_ops(
                "nfl_pipeline_started",
                "NFL retrain started" if retrain else "NFL refresh started",
                description="NFL runs after soccer. A second message follows when it finishes.",
                level="info",
                fields={"Trigger": trigger, "Retrain": str(retrain), "PID": str(proc.pid)},
            )

        def _reader():
            try:
                for line in iter(proc.stdout.readline, ""):
                    LOG.info("[nfl] %s", line.rstrip("\n\r"))
            except Exception:
                LOG.exception("[nfl] output reader failed")

        threading.Thread(target=_reader, name="nfl-pipeline-log", daemon=True).start()
        return True

    def _reap_nfl(self) -> None:
        proc = self._nfl_proc
        if proc is None:
            return
        if proc.poll() is None:
            return
        self._nfl_done(proc)
        self._nfl_proc = None
        self._start_pending_nfl()

    def _wait_for_nfl(self, timeout_s: int) -> None:
        proc = self._nfl_proc
        if proc is None:
            return
        deadline = time.monotonic() + timeout_s
        while proc.poll() is None and time.monotonic() < deadline and not self._stop.is_set():
            self._stop.wait(timeout=5.0)
        self._reap_nfl()

    def _nfl_done(self, proc: subprocess.Popen) -> None:
        trigger = str(getattr(proc, "_bts_trigger", "unknown") or "unknown")
        retrain = bool(getattr(proc, "_bts_retrain", False))
        rc = proc.returncode
        status = {}
        try:
            status_file = _paths.NFL_PIPELINE_STATUS_FILE
            if status_file.is_file():
                status = json.loads(status_file.read_text(encoding="utf-8"))
        except Exception:
            LOG.exception("[nfl] could not read pipeline status")
        ok = rc == 0 and bool(status.get("ok", rc == 0))
        metrics = ((status.get("train") or {}).get("metrics") or {})
        leader = status.get("playoff_leader") or {}
        fields = {
            "Trigger": trigger,
            "Mode": "retrain" if retrain else "refresh",
            "Return code": rc,
            "Season": status.get("season"),
            "Games left": status.get("remaining_games"),
        }
        if metrics.get("accuracy") is not None:
            fields["Holdout accuracy"] = f"{float(metrics['accuracy']):.1%}"
        if leader:
            fields["Top Super Bowl"] = f"{leader.get('team')} {float(leader.get('super_bowl_pct') or 0):.0%}"
        if status.get("error"):
            fields["Error"] = str(status.get("error"))[:500]
        if self._nfl_started_monotonic is not None:
            fields["Duration"] = f"{(time.monotonic() - self._nfl_started_monotonic) / 60.0:.1f} min"
        from shared.discord_ops import should_notify_nfl_event

        if not should_notify_nfl_event(trigger, phase="finished", ok=ok):
            LOG.info("[nfl] finished trigger=%s ok=%s (no Discord post for automatic runs)", trigger, ok)
            self._nfl_started_monotonic = None
            return
        self._notify_ops(
            "nfl_pipeline_finished",
            "NFL pipeline finished" if ok else "NFL pipeline failed",
            description="NFL refresh completed after soccer." if ok else "NFL refresh did not complete.",
            level="ok" if ok else "error",
            fields=fields,
        )
        self._nfl_started_monotonic = None

    def _reap_pipeline(self) -> None:
        proc = self._pipeline_proc
        if proc is None:
            self._reap_nfl()
            return
        rc = proc.poll()
        if rc is not None:
            self._pipeline_done(proc)
            self._pipeline_proc = None
        self._reap_nfl()

    def _wait_for_pipeline(self, timeout_s: int) -> None:
        proc = self._pipeline_proc
        if proc is None:
            return
        deadline = time.monotonic() + timeout_s
        while proc.poll() is None and time.monotonic() < deadline and not self._stop.is_set():
            self._stop.wait(timeout=15.0)
        if proc.poll() is None:
            LOG.error("[pipeline] hit %.0fs timeout -- terminating", timeout_s)
            self._pipeline_timeout_hit = True
            self._pipeline_kill_reason = "timeout"
            self._kill_pipeline_blocking()
        self._reap_pipeline()

    # ------------------------------------------------------------------
    # Shutdown
    # ------------------------------------------------------------------

    def _shutdown(self) -> None:
        LOG.info("[backend] shutting down")
        self._notify_ops(
            "backend_stopped",
            "Backend stopped",
            description="The persistent backend process is shutting down.",
            level="warn",
            wait=True,
        )
        self._stop.set()
        if self._watcher is not None:
            self._watcher.stop()
        if self._memory_monitor is not None:
            self._memory_monitor.stop()
        self._kill_pipeline_blocking()
        nfl_proc = self._nfl_proc
        if nfl_proc is not None and nfl_proc.poll() is None:
            nfl_proc.terminate()
        if self._scheduler_thread is not None and self._scheduler_thread.is_alive():
            self._scheduler_thread.join(timeout=5.0)
        LOG.info("[backend] shutdown complete")

    def _ensure_discord_ops_bot(self) -> None:
        """Start the Gateway command bot before the rest of backend boot.

        Launchd restarts the backend without ``startbts``. Lifecycle posts
        still go out over REST, but ``!bts`` commands need this process.
        An already-running bot is left in place.
        """
        try:
            from shared.discord_bot_process import (
                ensure_discord_ops_bot,
                should_manage_discord_ops_bot,
            )

            if not should_manage_discord_ops_bot():
                return
            ensure_discord_ops_bot(SP_DIR, printer=lambda message: LOG.info("%s", message))
        except Exception:
            LOG.exception("[discord] failed to start ops bot")

    def _notify_ops(
        self,
        event: str,
        title: str,
        *,
        description: str = "",
        level: str = "info",
        fields: Optional[dict] = None,
        wait: bool = False,
    ) -> None:
        """Best-effort Discord ops post. Never raises into lifecycle code."""
        try:
            from shared.discord_ops import notify_ops_event

            notify_ops_event(
                event,
                title,
                description=description,
                level=level,
                fields=fields,
                wait=wait,
            )
        except Exception:
            LOG.exception("[discord] ops notify failed event=%s", event)

    def _failed_pipeline_steps(self) -> list[str]:
        try:
            status_path = _paths.PIPELINE_STATUS_FILE
            if not status_path.is_file():
                return []
            payload = json.loads(status_path.read_text(encoding="utf-8"))
            failed = payload.get("failed_steps")
            if isinstance(failed, list):
                return [str(step) for step in failed if step]
            steps = payload.get("steps") or {}
            return [str(name) for name, ok in steps.items() if not ok]
        except Exception:
            return []

    def _notify_pipeline_finished(self, proc: subprocess.Popen) -> None:
        try:
            trigger = str(getattr(proc, "_bts_trigger", "unknown") or "unknown")
            full_retrain = bool(getattr(proc, "_bts_full_retrain", self._pipeline_full_retrain))
            rc = proc.returncode
            ok = rc == 0 and not self._pipeline_timeout_hit
            duration_s = None
            if self._pipeline_started_monotonic is not None:
                duration_s = max(0.0, time.monotonic() - self._pipeline_started_monotonic)
            from shared.discord_ops import pipeline_event_label, should_notify_pipeline_event

            label = pipeline_event_label(trigger, full_retrain=full_retrain)
            if self._pipeline_timeout_hit:
                title = f"{label} timed out"
                level = "error"
                description = "The pipeline exceeded its time budget and was stopped."
            elif self._pipeline_kill_reason == "memory_limit":
                title = f"{label} stopped"
                level = "error"
                description = "The pipeline was stopped because the process group hit the memory limit."
            elif ok:
                title = f"{label} finished"
                level = "ok"
                description = "The pipeline completed successfully."
            else:
                title = f"{label} failed"
                level = "error"
                description = "The pipeline exited with a non-zero status."
            failed = self._failed_pipeline_steps()
            fields = {
                "Trigger": trigger,
                "Return code": rc,
                "Full retrain": str(full_retrain),
            }
            if duration_s is not None:
                fields["Duration"] = f"{duration_s / 60.0:.1f} min"
            if failed:
                preview = ", ".join(failed[:8])
                if len(failed) > 8:
                    preview += f" (+{len(failed) - 8} more)"
                fields["Failed steps"] = preview
            if not ok:
                try:
                    from shared.discord_ops import excerpt_failure_log
                    from shared.pipeline_log import log_path as pipeline_log_path

                    log_file = pipeline_log_path()
                    fields["Log"] = str(log_file)
                    excerpt = excerpt_failure_log(log_file)
                    if excerpt:
                        fields["Error"] = excerpt
                except Exception:
                    LOG.exception("[discord] pipeline failure log excerpt failed")
            if should_notify_pipeline_event(trigger, phase="finished", ok=ok):
                self._notify_ops(
                    "pipeline_finished",
                    title,
                    description=description,
                    level=level,
                    fields=fields,
                )
        except Exception:
            LOG.exception("[discord] pipeline finished notify failed")
        finally:
            self._pipeline_started_monotonic = None
            self._pipeline_timeout_hit = False
            self._pipeline_kill_reason = None

    def _log_banner(self) -> None:
        cfg = self.config
        LOG.info(
            "[backend] starting: host=%s:%d serve_website=%s refresh=%02d:%02d %s "
            "run_on_start=%s workers=%d comp_workers=%d memory=%.1fGB watcher=%.0fs",
            cfg.host,
            cfg.port,
            cfg.serve_website,
            cfg.daily_refresh_hour,
            cfg.daily_refresh_minute,
            cfg.daily_refresh_tz,
            cfg.run_on_start,
            cfg.pipeline_workers,
            cfg.pipeline_competition_workers,
            cfg.memory_limit_gb,
            cfg.watcher_interval_s,
        )


def configure_logging() -> None:
    """Configure root logging to stderr only (journald)."""
    formatter = logging.Formatter(
        "[%(asctime)s] %(name)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(formatter)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.handlers.clear()
    root.addHandler(stream_handler)
