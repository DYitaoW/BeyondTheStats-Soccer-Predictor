"""Start, stop, and inspect the Discord ops companion process.

``python startbts`` (the extensionless launcher), ``startbts.py``, and
``BackendServer.run_forever`` all use this module so the Gateway bot is
running before the backend finishes booting. Lifecycle posts from the
backend use REST and do not need this process; ``!bts`` commands do.
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Optional

DISCORD_BOT_PID_NAME = "discord_ops_bot.pid"
DISCORD_BOT_LOG_NAME = "discord_ops_bot.log"

Printer = Callable[[str], None]


def _noop_print(_message: str) -> None:
    return None


def _python_candidates(app_dir: Path) -> list[Path]:
    found: list[Path] = []
    for venv_name in [".venv2", ".venv", "venv"]:
        candidate = app_dir / venv_name / "bin" / "python"
        if candidate.is_file() and os.access(candidate, os.X_OK):
            found.append(candidate)
    found.append(Path(sys.executable))
    return found


def _python_can_import(py_bin: Path, module: str) -> bool:
    try:
        result = subprocess.run(
            [str(py_bin), "-c", f"import {module}"],
            capture_output=True,
            timeout=8.0,
        )
        return result.returncode == 0
    except Exception:
        return False


def find_python_bin(app_dir: Path, *, require_discord: bool = False) -> Path:
    """Find the virtualenv Python binary.

    For the Gateway bot, prefer an interpreter that can import discord.py.
    The Mac Mini launchd plist uses ``venv``, while docs mention ``.venv2``.
    """
    candidates = _python_candidates(app_dir)
    if require_discord:
        for candidate in candidates:
            if _python_can_import(candidate, "discord"):
                return candidate
    return candidates[0]


def _env_file_candidates(app_dir: Path) -> list[Path]:
    """Same search order as the backend: app .env, then repo-root .env."""
    candidates = [app_dir / ".env"]
    parent_env = app_dir.parent / ".env"
    if parent_env not in candidates:
        candidates.append(parent_env)
    return candidates


def _read_env_map(app_dir: Path) -> dict[str, str]:
    """Load Discord/backend .env files without overriding the current process env."""
    values: dict[str, str] = {}
    for env_file in _env_file_candidates(app_dir):
        if not env_file.is_file():
            continue
        try:
            for line in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
                stripped = line.strip()
                if not stripped or stripped.startswith("#") or "=" not in stripped:
                    continue
                key, value = stripped.split("=", 1)
                key = key.strip()
                if key.lower().startswith("export "):
                    key = key[7:].strip()
                if key and key not in values:
                    values[key] = value.strip().strip("'\"")
        except Exception:
            continue
    return values


def _env_value(app_dir: Path, key: str) -> str:
    current = (os.environ.get(key) or "").strip()
    if current:
        return current
    return (_read_env_map(app_dir).get(key) or "").strip()


def discord_ops_bot_mode(app_dir: Path) -> str | None:
    """Return ``bot``, ``poll``, or None when the companion process should stay off."""
    enabled = _env_value(app_dir, "DISCORD_OPS_ENABLED") or "1"
    if enabled.lower() not in {"1", "true", "yes", "on"}:
        return None
    if _env_value(app_dir, "DISCORD_BOT_TOKEN"):
        return "bot"
    if _env_value(app_dir, "DISCORD_WEBHOOK_URL"):
        return "poll"
    return None


def discord_ops_bot_log_path(app_dir: Path) -> Path:
    return app_dir / "Output" / "Logs" / DISCORD_BOT_LOG_NAME


def discord_ops_bot_pid_path(app_dir: Path) -> Path:
    return app_dir / "Output" / "Logs" / DISCORD_BOT_PID_NAME


def _pid_is_running(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _pid_looks_like_discord_bot(pid: int) -> bool:
    command = ""
    proc_cmdline = Path(f"/proc/{pid}/cmdline")
    if proc_cmdline.is_file():
        try:
            command = proc_cmdline.read_bytes().replace(b"\x00", b" ").decode("utf-8", errors="replace")
        except Exception:
            command = ""
    if not command:
        try:
            command = subprocess.check_output(
                ["ps", "-p", str(pid), "-o", "command="],
                text=True,
                stderr=subprocess.DEVNULL,
            )
        except Exception:
            return False
    return "discord_ops_bot.py" in command


def discord_ops_bot_pid(app_dir: Path) -> int | None:
    pid_path = discord_ops_bot_pid_path(app_dir)
    if not pid_path.is_file():
        return None
    try:
        pid = int(pid_path.read_text(encoding="utf-8").strip())
    except Exception:
        return None
    if _pid_is_running(pid) and _pid_looks_like_discord_bot(pid):
        return pid
    return None


def _append_discord_bot_log(app_dir: Path, message: str) -> Path:
    log_path = discord_ops_bot_log_path(app_dir)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as log_fh:
        log_fh.write(message.rstrip() + "\n")
    return log_path


def _discord_child_env(app_dir: Path) -> dict[str, str]:
    env = dict(os.environ)
    for key, value in _read_env_map(app_dir).items():
        env.setdefault(key, value)
    return env


def stop_discord_ops_bot(app_dir: Path, *, printer: Optional[Printer] = print) -> None:
    emit = printer or _noop_print
    pid_path = discord_ops_bot_pid_path(app_dir)
    pid = None
    if pid_path.is_file():
        try:
            pid = int(pid_path.read_text(encoding="utf-8").strip())
        except Exception:
            pid = None
    if pid and _pid_is_running(pid) and _pid_looks_like_discord_bot(pid):
        emit(f"[+] Stopping Discord ops bot (pid {pid})...")
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
        deadline = time.time() + 5.0
        while time.time() < deadline and _pid_is_running(pid):
            time.sleep(0.1)
        if _pid_is_running(pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        emit("[+] Discord ops bot stopped.")
    try:
        pid_path.unlink(missing_ok=True)
    except Exception:
        pass


def start_discord_ops_bot(
    app_dir: Path,
    *,
    restart: bool = True,
    printer: Optional[Printer] = print,
) -> int | None:
    """Start the Discord companion process when credentials are present.

    A bot token starts the full Gateway bot. A webhook alone starts
    ``--poll-only`` so downtime alerts still work.

    ``restart=True`` (``startbts``) always replaces a running process so a
    pull picks up script changes. ``restart=False`` (backend boot) leaves a
    healthy process alone so launchd restarts do not drop an already
    connected command listener.
    """
    emit = printer or _noop_print
    if not restart:
        existing = discord_ops_bot_pid(app_dir)
        if existing is not None:
            log_path = _append_discord_bot_log(
                app_dir,
                f"[backend] Discord ops bot already running (pid {existing})",
            )
            emit(f"[+] Discord ops bot : already running (pid {existing})")
            emit(f"    Log: {log_path}")
            return existing

    mode = discord_ops_bot_mode(app_dir)
    stop_discord_ops_bot(app_dir, printer=emit)
    env_files = ", ".join(
        f"{path} ({'found' if path.is_file() else 'missing'})"
        for path in _env_file_candidates(app_dir)
    )
    if mode is None:
        log_path = _append_discord_bot_log(
            app_dir,
            "[discord-bot] Discord ops bot skipped: no DISCORD_BOT_TOKEN or DISCORD_WEBHOOK_URL. "
            f"Checked {env_files}",
        )
        emit("[-] Discord ops bot : skipped (no webhook or bot token in .env)")
        emit(f"    Checked: {env_files}")
        emit(f"    Log: {log_path}")
        return None

    script = app_dir / "scripts" / "discord_ops_bot.py"
    if not script.is_file():
        log_path = _append_discord_bot_log(app_dir, f"[discord-bot] script not found: {script}")
        emit(f"[!] Discord ops bot script not found at {script}")
        emit(f"    Log: {log_path}")
        return None

    log_path = discord_ops_bot_log_path(app_dir)
    pid_path = discord_ops_bot_pid_path(app_dir)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    py_bin = find_python_bin(app_dir, require_discord=(mode == "bot"))
    cmd = [str(py_bin), str(script)]
    if mode == "poll":
        cmd.append("--poll-only")
    if mode == "bot" and not _python_can_import(py_bin, "discord"):
        log_path = _append_discord_bot_log(
            app_dir,
            f"[discord-bot] {py_bin} cannot import discord.py. "
            "Install with: pip install 'discord.py>=2.3,<3'",
        )
        emit(f"[!] Discord ops bot : {py_bin} cannot import discord.py")
        emit(f"    Log: {log_path}")
        return None

    log_fh = log_path.open("a", encoding="utf-8")
    log_fh.write(f"[discord-bot] starting Discord ops bot mode={mode} python={py_bin}\n")
    log_fh.flush()
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(app_dir),
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            env=_discord_child_env(app_dir),
        )
    except Exception as exc:
        log_fh.close()
        emit(f"[!] Could not start Discord ops bot: {exc}")
        return None
    log_fh.close()
    pid_path.write_text(str(proc.pid), encoding="utf-8")
    log_offset = log_path.stat().st_size if log_path.is_file() else 0
    ready = _wait_for_bot_ready(proc, log_path, mode, start_offset=log_offset)
    if proc.poll() is not None:
        emit(f"[!] Discord ops bot exited during startup (rc={proc.returncode}). See {log_path}")
        _emit_log_tail(log_path, emit)
        try:
            pid_path.unlink(missing_ok=True)
        except Exception:
            pass
        return None
    label = "bot" if mode == "bot" else "webhook watcher"
    if ready:
        emit(f"[+] Discord ops bot : started ({label}, pid {proc.pid})")
    else:
        emit(f"[!] Discord ops bot : process is running (pid {proc.pid}) but login is not confirmed yet")
    emit(f"    Log: {log_path}")
    if not ready:
        _emit_log_tail(log_path, emit)
    return proc.pid


def _emit_log_tail(log_path: Path, emit: Printer, lines: int = 12) -> None:
    try:
        content = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception:
        return
    if not content:
        return
    emit("    Recent Discord bot log:")
    for line in content[-max(1, lines) :]:
        emit(f"      {line}")


def _wait_for_bot_ready(
    proc: subprocess.Popen,
    log_path: Path,
    mode: str,
    timeout_s: float = 20.0,
    start_offset: int = 0,
) -> bool:
    """Wait until the companion logs a successful login, or the process exits."""
    needles = ("logged in as",) if mode == "bot" else ("watching", "watcher started", "Discord ops watcher")
    deadline = time.time() + max(1.0, timeout_s)
    while time.time() < deadline:
        if proc.poll() is not None:
            return False
        try:
            with log_path.open("r", encoding="utf-8", errors="replace") as handle:
                handle.seek(max(0, start_offset))
                text = handle.read()
        except Exception:
            text = ""
        lowered = text.lower()
        if any(needle.lower() in lowered for needle in needles):
            return True
        time.sleep(0.25)
    return False


def ensure_discord_ops_bot(app_dir: Path, *, printer: Optional[Printer] = None) -> int | None:
    """Start the companion only when it is not already running."""
    return start_discord_ops_bot(app_dir, restart=False, printer=printer)


def should_manage_discord_ops_bot() -> bool:
    """False under the unittest runner unless explicitly allowed."""
    try:
        from shared.discord_ops import _running_under_test_runner, _truthy

        if _running_under_test_runner() and not _truthy(
            os.environ.get("BTS_DISCORD_OPS_ALLOW_IN_TESTS", ""), default=False
        ):
            return False
    except Exception:
        argv0 = os.path.basename(str(sys.argv[0] if sys.argv else ""))
        if argv0.startswith("test_") and argv0.endswith(".py"):
            return False
    return True
