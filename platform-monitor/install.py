#!/usr/bin/env python3
"""Install only after all platform probes succeed and the existing stream is idle."""
import argparse
import getpass
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import monitor

PYTHON = Path("/root/youtube-venv/bin/python")
START_HOOK = Path("/root/notify_telegram_stream_start.sh")
END_HOOK = Path("/root/notify_telegram_stream_end.sh")
UNIT = Path("/etc/systemd/system/fts-platform-monitor.service")
SERVICE = UNIT.name
BASE = Path(__file__).resolve().parent
BACKUP = monitor.ROOT / "backup"


def run(*args, check=True):
    return subprocess.run(list(map(str, args)), check=check)


def config_command(args):
    cfg = {}
    if monitor.CONFIG.exists():
        cfg = json.loads(monitor.CONFIG.read_text())
    cfg["platforms"] = args.platforms
    for name, value in (("youtube_handle", args.youtube), ("twitch_login", args.twitch), ("kick_slug", args.kick)):
        if value:
            cfg[name] = value
    for platform in ("twitch", "kick"):
        if getattr(args, platform + "_credentials"):
            cfg[platform+"_client_id"] = input(platform+" client ID: ").strip()
            cfg[platform+"_client_secret"] = getpass.getpass(platform+" client secret (hidden): ").strip()
            if not cfg[platform+"_client_id"] or not cfg[platform+"_client_secret"]:
                raise RuntimeError("Missing credentials; no config was saved")
    monitor.atomic_json(monitor.CONFIG, cfg)
    print("Configuration saved to root-only file; no credentials printed.")


def wrapper(path, mode):
    text = "#!/usr/bin/env bash\nexec /root/youtube-venv/bin/python /opt/fts-platform-monitor/monitor.py " + mode + "\n"
    tmp = path.with_name(path.name+".platform-monitor.tmp")
    tmp.write_text(text)
    tmp.chmod(0o700)
    os.replace(tmp, path)


def idle():
    if monitor.local_status() is not False or monitor.MESSAGE.exists():
        raise RuntimeError("Local session or announcement still exists; wait until original end hook completes.")
    config = json.loads(monitor.CONFIG.read_text())
    statuses = monitor.poll(monitor.Sources(config), probe_only=True)
    if not all(v is False for v in statuses.values()):
        raise RuntimeError("All enabled sources must be confirmed offline before installation.")


def rollback():
    if not (BACKUP / START_HOOK.name).is_file() or not (BACKUP / END_HOOK.name).is_file():
        raise RuntimeError("No complete original-hook backup; refusing rollback.")
    if monitor.local_status() is not False or monitor.MESSAGE.exists():
        raise RuntimeError("Wait until the stream and announcement are finished before rollback.")
    run("systemctl", "disable", "--now", SERVICE, check=False)
    for p in (START_HOOK, END_HOOK):
        shutil.copy2(BACKUP / p.name, p)
    UNIT.unlink(missing_ok=True)
    run("systemctl", "daemon-reload")
    print("Original Telegram hooks restored. MediaMTX unchanged.")


def install():
    if UNIT.exists() or monitor.ROOT.exists():
        raise RuntimeError("Existing installation detected; use rollback/review rather than overwrite.")
    for p in (PYTHON, START_HOOK, END_HOOK, monitor.CONFIG):
        if not p.is_file():
            raise RuntimeError("Missing required path: " + str(p))
    # Validate live server's script layout rather than replacing it with a repo copy.
    for p in (START_HOOK, END_HOOK):
        content = p.read_text()
        if "live-message-id" not in content or "telegram.lock" not in content:
            raise RuntimeError("Unexpected current Telegram hook; refusing install.")
        run("bash", "-n", p)
    idle()
    monitor.ROOT.mkdir(mode=0o700)
    BACKUP.mkdir(mode=0o700)
    for hook, original in [(START_HOOK, monitor.START), (END_HOOK, monitor.END)]:
        shutil.copy2(hook, BACKUP / hook.name)
        shutil.copy2(hook, original)
    shutil.copy2(BASE/"monitor.py", monitor.ROOT/"monitor.py")
    try:
        # Recheck local state directly before switching hooks.
        if monitor.local_status() is not False or monitor.MESSAGE.exists():
            raise RuntimeError("Streaming began while preparing install.")
        wrapper(START_HOOK, "start-local")
        wrapper(END_HOOK, "end-local")
        UNIT.write_text("""[Unit]
Description=Unified livestream notification monitor
After=network-online.target mediamtx.service
Wants=network-online.target

[Service]
Type=simple
User=root
UMask=0077
ExecStart=/root/youtube-venv/bin/python /opt/fts-platform-monitor/monitor.py run
Restart=on-failure
RestartSec=10
TimeoutStopSec=60

[Install]
WantedBy=multi-user.target
""")
        run("systemctl", "daemon-reload")
        run("systemctl", "enable", "--now", SERVICE)
        time.sleep(2)
        run("systemctl", "is-active", "--quiet", SERVICE)
    except BaseException:
        run("systemctl", "disable", "--now", SERVICE, check=False)
        for p in (START_HOOK, END_HOOK):
            shutil.copy2(BACKUP / p.name, p)
        UNIT.unlink(missing_ok=True)
        run("systemctl", "daemon-reload", check=False)
        raise
    print("Installed and started the notification monitor. Original scripts backed up; MediaMTX untouched.")


def main():
    if os.geteuid() != 0:
        raise RuntimeError("Run on the streaming server as root.")
    p = argparse.ArgumentParser()
    p.add_argument("command", choices=["configure", "install", "rollback"])
    p.add_argument("--platforms", nargs="+", choices=["youtube", "twitch", "kick"],
                   default=["youtube", "twitch", "kick"])
    p.add_argument("--youtube")
    p.add_argument("--twitch")
    p.add_argument("--kick")
    p.add_argument("--twitch-credentials", action="store_true")
    p.add_argument("--kick-credentials", action="store_true")
    args = p.parse_args()
    if args.command == "configure":
        names = {"youtube": args.youtube, "twitch": args.twitch, "kick": args.kick}
        if not all(names[name] for name in args.platforms):
            p.error("A channel handle is required for each enabled platform.")
        if (args.twitch_credentials and "twitch" not in args.platforms) or (args.kick_credentials and "kick" not in args.platforms):
            p.error("Cannot configure credentials for a disabled platform.")
        config_command(args)
    elif args.command == "install":
        install()
    else:
        rollback()

if __name__ == "__main__":
    main()
