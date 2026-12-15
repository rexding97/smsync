"""Install the daemon as a user service: systemd (Linux) or launchd (macOS)."""

from __future__ import annotations

import os
import plistlib
import shlex
import subprocess
import sys
from pathlib import Path

from .util import SmsyncError, data_dir, log

UNIT = "smsync.service"
LABEL = "io.github.rexding97.smsync"


def _exec_args() -> list[str]:
    # The interpreter that runs smsync now (uv tool / pipx venv / system) is the one the service uses.
    return [sys.executable, "-m", "smsync", "daemon"]


def systemd_unit_path() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME", "~/.config")).expanduser() / "systemd" / "user" / UNIT


def launchd_plist_path() -> Path:
    return Path("~/Library/LaunchAgents").expanduser() / f"{LABEL}.plist"


def _env_passthrough() -> dict[str, str]:
    keep = (
        "SMSYNC_CONFIG_DIR",
        "SMSYNC_DATA_DIR",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "KIMI_CODE_HOME",
        "CODEX_HOME",
        # agent homes that move skill dirs smsync links into
        "CLAUDE_CONFIG_DIR",
        "HERMES_HOME",
        # agents = "auto" detects agents by their commands: see the same ones as your shell
        "PATH",
    )
    return {k: os.environ[k] for k in keep if os.environ.get(k)}


def install(dry: bool = False) -> str:
    if sys.platform == "darwin":
        return _install_launchd(dry)
    if sys.platform.startswith("linux"):
        return _install_systemd(dry)
    raise SmsyncError(f"service install is not supported on {sys.platform}; run `smsync daemon` yourself")


def uninstall() -> str:
    if sys.platform == "darwin":
        p = launchd_plist_path()
        subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}", str(p)], capture_output=True)
        p.unlink(missing_ok=True)
        return f"removed {p}"
    p = systemd_unit_path()
    subprocess.run(["systemctl", "--user", "disable", "--now", UNIT], capture_output=True)
    p.unlink(missing_ok=True)
    subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True)
    return f"removed {p}"


def status() -> str:
    if sys.platform == "darwin":
        r = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{LABEL}"], capture_output=True, text=True)
        if r.returncode != 0:
            return "not installed"
        state = next((ln.strip() for ln in r.stdout.splitlines() if ln.strip().startswith("state =")), "")
        return state or "loaded"
    if not systemd_unit_path().exists():
        return "not installed"
    r = subprocess.run(["systemctl", "--user", "is-active", UNIT], capture_output=True, text=True)
    return r.stdout.strip() or "unknown"


def _install_systemd(dry: bool) -> str:
    env = "".join(f"Environment={k}={shlex.quote(v)}\n" for k, v in _env_passthrough().items())
    unit = f"""[Unit]
Description=smsync - sync agent skills with MCPHub
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart={shlex.join(_exec_args())}
{env}Restart=always
RestartSec=30

[Install]
WantedBy=default.target
"""
    p = systemd_unit_path()
    if dry:
        return f"would write {p}:\n{unit}"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(unit, encoding="utf-8")
    for cmd in (["daemon-reload"], ["enable", "--now", UNIT], ["restart", UNIT]):
        r = subprocess.run(["systemctl", "--user", *cmd], capture_output=True, text=True)
        if r.returncode != 0:
            raise SmsyncError(f"systemctl --user {' '.join(cmd)} failed: {r.stderr.strip()}")
    linger = subprocess.run(
        ["loginctl", "show-user", os.environ.get("USER", ""), "-p", "Linger"], capture_output=True, text=True
    ).stdout.strip()
    if linger != "Linger=yes":
        log(
            "note: lingering is off, so the service only runs while you are logged in. "
            "To run it at boot: loginctl enable-linger $USER"
        )
    return f"installed and started {p}"


def _install_launchd(dry: bool) -> str:
    logs = data_dir() / "logs"
    plist = {
        "Label": LABEL,
        "ProgramArguments": _exec_args(),
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 30,
        "StandardOutPath": str(logs / "smsync.log"),
        "StandardErrorPath": str(logs / "smsync.log"),
        "EnvironmentVariables": {"PATH": "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin", **_env_passthrough()},
    }
    p = launchd_plist_path()
    if dry:
        return f"would write {p}:\n{plistlib.dumps(plist).decode()}"
    logs.mkdir(parents=True, exist_ok=True)
    p.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}", str(p)], capture_output=True)
    p.write_bytes(plistlib.dumps(plist))
    r = subprocess.run(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(p)], capture_output=True, text=True)
    if r.returncode != 0:
        raise SmsyncError(f"launchctl bootstrap failed: {r.stderr.strip()}")
    return f"installed and started {p} (logs: {logs / 'smsync.log'})"
