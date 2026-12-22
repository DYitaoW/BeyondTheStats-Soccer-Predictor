#!/usr/bin/env python3
"""
startbts - Quick reload and manager for Beyond the Stats backend.

Usage:
    python startbts              # Restart/reload background backend service with new changes
    python startbts.py           # Same as above
    ./startbts                   # Same as above
    python startbts refresh      # Trigger pipeline refresh (recalculates upcoming predictions)
    python startbts status       # Check service status & API health
    python startbts logs         # Tail live backend logs
    python startbts stop         # Stop the background service
    python startbts --foreground # Run in foreground (dev/debug mode)
"""

from __future__ import annotations

import os
import signal
import sys
import time
import urllib.request
import urllib.error
import subprocess
from pathlib import Path


def _bootstrap_app_dir() -> Path:
    current = Path.cwd().resolve()
    script_dir = Path(__file__).resolve().parent
    for candidate in [current, script_dir]:
        if (candidate / "Beyond-the-Stats").is_dir():
            return candidate / "Beyond-the-Stats"
        if (candidate / "Website").is_dir() and (candidate / "main").is_dir():
            return candidate
    return current


_APP_DIR_FOR_IMPORT = _bootstrap_app_dir()
if str(_APP_DIR_FOR_IMPORT) not in sys.path:
    sys.path.insert(0, str(_APP_DIR_FOR_IMPORT))

from shared.discord_bot_process import (  # noqa: E402
    DISCORD_BOT_LOG_NAME,
    DISCORD_BOT_PID_NAME,
    _env_file_candidates,
    _env_value,
    _pid_is_running,
    _pid_looks_like_discord_bot,
    discord_ops_bot_log_path,
    discord_ops_bot_mode,
    discord_ops_bot_pid,
    discord_ops_bot_pid_path,
    start_discord_ops_bot as _start_discord_ops_bot,
    stop_discord_ops_bot as _stop_discord_ops_bot,
)


def find_directories() -> tuple[Path, Path]:
    """Return (repo_root, app_dir)."""
    current = Path.cwd().resolve()
    script_dir = Path(__file__).resolve().parent

    for candidate in [current, script_dir]:
        if (candidate / "Beyond-the-Stats").is_dir():
            return candidate, candidate / "Beyond-the-Stats"
        if (candidate / "Website").is_dir() and (candidate / "main").is_dir():
            return candidate.parent, candidate

    return current, current


def find_python_bin(app_dir: Path) -> Path:
    """Find the virtualenv Python binary."""
    for venv_name in [".venv2", ".venv", "venv"]:
        candidate = app_dir / venv_name / "bin" / "python"
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    return Path(sys.executable)


def get_uid() -> int:
    return os.getuid()


def check_health(port: int = 8000, timeout: float = 2.0) -> tuple[bool, str]:
    """Query /api/health and return (is_healthy, message)."""
    url = f"http://127.0.0.1:{port}/api/health"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "startbts/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status == 200:
                body = resp.read().decode("utf-8", errors="replace")
                return True, body
            return False, f"HTTP {resp.status}"
    except urllib.error.URLError as e:
        return False, str(e.reason if hasattr(e, "reason") else e)
    except Exception as e:
        return False, str(e)


def start_discord_ops_bot(app_dir: Path) -> int | None:
    """Restart the Discord companion at the beginning of a startbts run."""
    return _start_discord_ops_bot(app_dir, restart=True, printer=print)


def stop_discord_ops_bot(app_dir: Path) -> None:
    _stop_discord_ops_bot(app_dir, printer=print)


def restart_launchd_service(app_dir: Path) -> bool:
    """Kickstart or bootstrap the launchd service."""
    uid = get_uid()
    service_label = "com.beyondthestats.backend"
    plist_path = Path.home() / "Library" / "LaunchAgents" / f"{service_label}.plist"

    # Command listener first: backend boot can take several seconds, and
    # Discord posts from the backend do not answer !bts commands.
    start_discord_ops_bot(app_dir)

    print(f"[+] Reloading Beyond the Stats backend (gui/{uid}/{service_label})...")

    # Ensure launchd plist enforces --no-run-on-start so reloads do not trigger the pipeline
    plist_updated = False
    if plist_path.is_file():
        try:
            content = plist_path.read_text(encoding="utf-8", errors="replace")
            if "--no-run-on-start" not in content and "</array>" in content:
                content = content.replace("</array>", "    <string>--no-run-on-start</string>\n    </array>", 1)
                plist_path.write_text(content, encoding="utf-8")
                plist_updated = True
        except Exception:
            pass

    # If plist was updated, or not active, bootstrap it; otherwise kickstart for fastest reload
    res_returncode = 1
    if not plist_updated:
        res = subprocess.run(
            ["launchctl", "kickstart", "-k", f"gui/{uid}/{service_label}"],
            capture_output=True,
            text=True,
        )
        res_returncode = res.returncode
        if res_returncode == 0:
            print("[+] Sent reload signal to background service.")

    if res_returncode != 0:
        # If not active or plist was updated, re-bootstrap it
        print("[-] Bootstrapping launchd service with latest configuration...")
        if not plist_path.is_file():
            setup_script = app_dir / "deploy" / "macos" / "setup_mac_mini.sh"
            if setup_script.is_file():
                print(f"[+] Initializing plist via {setup_script.name}...")
                subprocess.run(["bash", str(setup_script)], check=False)

        subprocess.run(["launchctl", "bootout", f"gui/{uid}/{service_label}"], capture_output=True)
        time.sleep(0.5)

        if plist_path.is_file():
            boot_res = subprocess.run(
                ["launchctl", "bootstrap", f"gui/{uid}", str(plist_path)],
                capture_output=True,
                text=True,
            )
            if boot_res.returncode == 0:
                print("[+] Successfully bootstrapped service.")
            else:
                subprocess.run(["launchctl", "load", "-w", str(plist_path)], capture_output=True)

    # Verify health
    print("[+] Waiting for backend to become ready...")
    time.sleep(1.5)
    healthy = False
    msg = ""
    for _ in range(5):
        healthy, msg = check_health(8000, timeout=1.5)
        if healthy:
            break
        time.sleep(1.0)

    if healthy:
        queue_nfl_after_soccer(app_dir)
        print("\n========================================================")
        print("  Backend is UP and healthy on port 8000!")
        print("  API Health: http://localhost:8000/api/health")
        print("========================================================")
        stdout_log = app_dir / "Output" / "Logs" / "launchd_stdout.log"
        if stdout_log.is_file():
            print("\nRecent background startup logs:")
            try:
                lines = stdout_log.read_text(errors="replace").splitlines()
                for l in lines[-6:]:
                    print(f"  {l}")
            except Exception:
                pass
        print("")
    else:
        print(f"\n[!] Notice: Service kicked, but port 8000 health check not ready yet ({msg}).")
        print("    Check live output: python startbts logs")

    return healthy


def stop_launchd_service(app_dir: Path | None = None) -> None:
    uid = get_uid()
    service_label = "com.beyondthestats.backend"
    print(f"[+] Stopping service {service_label}...")
    res = subprocess.run(
        ["launchctl", "bootout", f"gui/{uid}/{service_label}"],
        capture_output=True,
        text=True,
    )
    if res.returncode == 0:
        print("[+] Service stopped successfully.")
    else:
        print(f"[!] Result: {res.stderr.strip() or res.stdout.strip() or 'already stopped'}")
    if app_dir is not None:
        stop_discord_ops_bot(app_dir)


def print_status(app_dir: Path) -> None:
    print("=" * 60)
    print(" Beyond the Stats Backend Status")
    print("=" * 60)
    service_label = "com.beyondthestats.backend"

    # Check launchctl list
    res = subprocess.run(["launchctl", "list"], capture_output=True, text=True)
    matching = [line for line in res.stdout.splitlines() if service_label in line]
    if matching:
        print(f"[+] Launchd Service : RUNNING ({matching[0].strip()})")
    else:
        print("[-] Launchd Service : NOT running in launchctl")

    healthy, msg = check_health(8000, timeout=1.5)
    if healthy:
        print(f"[+] API Health (8000): ONLINE -> {msg[:80]}")
    else:
        print(f"[-] API Health (8000): OFFLINE ({msg})")

    discord_webhook = bool(_env_value(app_dir, "DISCORD_WEBHOOK_URL"))
    discord_bot = bool(_env_value(app_dir, "DISCORD_BOT_TOKEN"))
    if discord_webhook or discord_bot:
        print("[+] Discord ops     : configured (backend posts lifecycle events)")
    else:
        print("[-] Discord ops     : not configured (see docs/DISCORD_OPS.md)")
        print("    Looked for .env in:")
        for env_file in _env_file_candidates(app_dir):
            print(f"      {env_file} ({'found' if env_file.is_file() else 'missing'})")
    bot_pid = discord_ops_bot_pid(app_dir)
    if bot_pid:
        print(f"[+] Discord bot     : RUNNING (pid {bot_pid})")
    elif discord_webhook or discord_bot:
        print("[-] Discord bot     : NOT running (python startbts starts it when configured)")
    bot_log = discord_ops_bot_log_path(app_dir)
    if bot_log.is_file():
        print(f"    Discord bot log : {bot_log}")

    stderr_log = app_dir / "Output" / "Logs" / "launchd_stderr.log"
    stdout_log = app_dir / "Output" / "Logs" / "launchd_stdout.log"
    print(f"\nLog files:\n  stderr: {stderr_log}\n  stdout: {stdout_log}")

    if stderr_log.is_file():
        print("\nRecent Activity (last 6 lines of launchd_stderr.log):")
        try:
            lines = stderr_log.read_text(errors="replace").splitlines()
            for l in lines[-6:]:
                print(f"  {l}")
        except Exception:
            pass
    print("=" * 60)


def tail_logs(app_dir: Path) -> None:
    stderr_log = app_dir / "Output" / "Logs" / "launchd_stderr.log"
    if not stderr_log.is_file():
        print(f"[!] Log file not found at {stderr_log}")
        return
    print(f"[+] Streaming live backend logs from {stderr_log} (Ctrl+C to stop)...")
    try:
        subprocess.run(["tail", "-n", "20", "-f", str(stderr_log)])
    except KeyboardInterrupt:
        print("\n[+] Exited log stream.")


def run_foreground(app_dir: Path) -> None:
    py_bin = find_python_bin(app_dir)
    entry = app_dir / "main" / "run_backend.py"
    start_discord_ops_bot(app_dir)
    print(f"[+] Running in foreground mode: {py_bin} {entry} --no-run-on-start...")
    try:
        subprocess.run([str(py_bin), str(entry), "--no-run-on-start"], cwd=str(app_dir))
    except KeyboardInterrupt:
        print("\n[+] Backend stopped.")
    finally:
        stop_discord_ops_bot(app_dir)


def _queue_nfl_retrain(app_dir: Path) -> None:
    token = _env_value(app_dir, "MUTATION_API_TOKEN")
    url = "http://127.0.0.1:8000/api/nfl/retrain"
    headers = {"User-Agent": "startbts/1.0", "Content-Type": "application/json"}
    if token:
        headers["X-Admin-Token"] = token
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=b"{}", headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=8.0) as resp:
            body = resp.read().decode("utf-8", errors="replace")
        print(f"[+] NFL retrain queued after soccer: {body[:180]}")
    except Exception as exc:
        print(f"[!] Could not queue NFL retrain: {exc}")


def queue_nfl_after_soccer(app_dir: Path) -> None:
    """Ask the backend to run NFL after any soccer pipeline already in progress."""
    token = _env_value(app_dir, "MUTATION_API_TOKEN")
    url = "http://127.0.0.1:8000/api/nfl/refresh"
    headers = {"User-Agent": "startbts/1.0", "Content-Type": "application/json"}
    if token:
        headers["X-Admin-Token"] = token
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=b"{}", headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=8.0) as resp:
            body = resp.read().decode("utf-8", errors="replace")
        print(f"[+] NFL refresh queued after soccer: {body[:180]}")
    except Exception as exc:
        print(f"[!] Could not queue NFL refresh: {exc}")


def trigger_pipeline_refresh(app_dir: Path) -> None:
    """Trigger a fast pipeline refresh (updates upcoming predictions with new mappings)."""
    env_file = app_dir / ".env"
    token = ""
    if env_file.is_file():
        for line in env_file.read_text(errors="replace").splitlines():
            line = line.strip()
            if line.startswith("MUTATION_API_TOKEN="):
                token = line.split("=", 1)[1].strip().strip('"').strip("'")
                break

    print("[+] Triggering pipeline prediction refresh...")
    healthy, _ = check_health(8000, timeout=1.0)
    if healthy:
        url = "http://127.0.0.1:8000/api/refresh"
        headers = {"User-Agent": "startbts/1.0"}
        if token:
            headers["X-Admin-Token"] = token
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(url, data=b"{}", headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10.0) as resp:
                data = resp.read().decode("utf-8", errors="replace")
                print(f"[+] Pipeline refresh triggered in background: {data}")
                print("[+] You can watch live progress via: python startbts logs")
                return
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="replace")
            print(f"[!] API /api/refresh returned HTTP {e.code}: {err_body}")
        except Exception as e:
            print(f"[!] Could not reach /api/refresh: {e}")

    # Fallback if server offline: run via venv python directly
    py_bin = find_python_bin(app_dir)
    print(f"[+] Running upcoming prediction refresh directly via {py_bin}...")
    scripts = [
        app_dir / "pipelines" / "europe" / "files" / "Predict_Upcoming_Matchweek.py",
        app_dir / "pipelines" / "europe" / "files" / "Predict_Upcoming_Cups.py",
    ]
    for s in scripts:
        if s.is_file():
            print(f"  -> Running {s.name}...")
            subprocess.run([str(py_bin), str(s)], cwd=str(app_dir))
    print("[+] Direct prediction refresh complete.")


def main() -> int:
    _, app_dir = find_directories()
    args = sys.argv[1:]
    cmd = (args[0] if args else "").strip().lower()

    if cmd in ("-h", "--help", "help"):
        print(__doc__)
        return 0
    elif cmd in ("refresh", "--refresh", "pipeline", "--pipeline", "sync"):
        trigger_pipeline_refresh(app_dir)
        return 0
    elif cmd in ("nfl-refresh", "nfl-retrain"):
        queue_nfl_after_soccer(app_dir) if cmd == "nfl-refresh" else _queue_nfl_retrain(app_dir)
        return 0
    elif cmd in ("status", "--status", "-s"):
        print_status(app_dir)
        return 0
    elif cmd in ("stop", "--stop"):
        stop_launchd_service(app_dir)
        return 0
    elif cmd in ("logs", "--logs", "log", "-l"):
        tail_logs(app_dir)
        return 0
    elif cmd in ("--foreground", "-f", "dev", "foreground"):
        run_foreground(app_dir)
        return 0
    else:
        # Default action: reload/restart the backend
        restart_launchd_service(app_dir)
        return 0


if __name__ == "__main__":
    sys.exit(main())

