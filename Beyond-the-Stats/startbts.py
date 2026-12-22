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

DISCORD_BOT_PID_NAME = "discord_ops_bot.pid"
DISCORD_BOT_LOG_NAME = "discord_ops_bot.log"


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


def stop_discord_ops_bot(app_dir: Path) -> None:
    pid_path = discord_ops_bot_pid_path(app_dir)
    pid = None
    if pid_path.is_file():
        try:
            pid = int(pid_path.read_text(encoding="utf-8").strip())
        except Exception:
            pid = None
    if pid and _pid_is_running(pid) and _pid_looks_like_discord_bot(pid):
        print(f"[+] Stopping Discord ops bot (pid {pid})...")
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
        print("[+] Discord ops bot stopped.")
    try:
        pid_path.unlink(missing_ok=True)
    except Exception:
        pass


def _discord_child_env(app_dir: Path) -> dict[str, str]:
    env = dict(os.environ)
    for key, value in _read_env_map(app_dir).items():
        env.setdefault(key, value)
    return env


def _append_discord_bot_log(app_dir: Path, message: str) -> Path:
    log_path = discord_ops_bot_log_path(app_dir)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as log_fh:
        log_fh.write(message.rstrip() + "\n")
    return log_path


def start_discord_ops_bot(app_dir: Path) -> int | None:
    """Start the Discord companion process when credentials are present.

    A bot token starts the full Gateway bot. A webhook alone starts
    ``--poll-only`` so downtime alerts still work. Reloads always restart
    the process so a pull picks up script changes.
    """
    mode = discord_ops_bot_mode(app_dir)
    stop_discord_ops_bot(app_dir)
    env_files = ", ".join(
        f"{path} ({'found' if path.is_file() else 'missing'})"
        for path in _env_file_candidates(app_dir)
    )
    if mode is None:
        log_path = _append_discord_bot_log(
            app_dir,
            "[startbts] Discord ops bot skipped: no DISCORD_BOT_TOKEN or DISCORD_WEBHOOK_URL. "
            f"Checked {env_files}",
        )
        print("[-] Discord ops bot : skipped (no webhook or bot token in .env)")
        print(f"    Checked: {env_files}")
        print(f"    Log: {log_path}")
        return None

    script = app_dir / "scripts" / "discord_ops_bot.py"
    if not script.is_file():
        log_path = _append_discord_bot_log(app_dir, f"[startbts] script not found: {script}")
        print(f"[!] Discord ops bot script not found at {script}")
        print(f"    Log: {log_path}")
        return None

    log_path = discord_ops_bot_log_path(app_dir)
    pid_path = discord_ops_bot_pid_path(app_dir)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    py_bin = find_python_bin(app_dir)
    cmd = [str(py_bin), str(script)]
    if mode == "poll":
        cmd.append("--poll-only")

    log_fh = log_path.open("a", encoding="utf-8")
    log_fh.write(f"[startbts] starting Discord ops bot mode={mode} python={py_bin}\n")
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
        print(f"[!] Could not start Discord ops bot: {exc}")
        return None
    log_fh.close()
    pid_path.write_text(str(proc.pid), encoding="utf-8")
    time.sleep(0.4)
    if proc.poll() is not None:
        print(f"[!] Discord ops bot exited immediately (rc={proc.returncode}). See {log_path}")
        try:
            pid_path.unlink(missing_ok=True)
        except Exception:
            pass
        return None
    label = "bot" if mode == "bot" else "webhook watcher"
    print(f"[+] Discord ops bot : started ({label}, pid {proc.pid})")
    print(f"    Log: {log_path}")
    return proc.pid


def restart_launchd_service(app_dir: Path) -> bool:
    """Kickstart or bootstrap the launchd service."""
    uid = get_uid()
    service_label = "com.beyondthestats.backend"
    plist_path = Path.home() / "Library" / "LaunchAgents" / f"{service_label}.plist"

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

    start_discord_ops_bot(app_dir)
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
    print(f"[+] Running in foreground mode: {py_bin} {entry} --no-run-on-start...")
    start_discord_ops_bot(app_dir)
    try:
        subprocess.run([str(py_bin), str(entry), "--no-run-on-start"], cwd=str(app_dir))
    except KeyboardInterrupt:
        print("\n[+] Backend stopped.")
    finally:
        stop_discord_ops_bot(app_dir)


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

