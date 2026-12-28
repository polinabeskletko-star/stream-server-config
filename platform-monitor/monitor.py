#!/usr/bin/env python3
"""Single announcement for a local livestream or any configured remote channel."""
import argparse
import contextlib
import fcntl
import json
import logging
import os
from pathlib import Path
import subprocess
import time
from urllib.parse import urlencode

ROOT = Path("/opt/fts-platform-monitor")
STATE = Path("/var/lib/fts-panda")
RUN = Path("/run/fts-platform-monitor")
BRB = Path("/run/moblin-brb")
CONFIG = Path("/root/fts-platform-monitor.json")
MESSAGE = STATE / "live-message-id"
HISTORY = STATE / "platform-monitor.json"
LOCK = STATE / "platform-monitor.lock"
LOCAL = RUN / "local-live"
START = ROOT / "telegram-start.orig"
END = ROOT / "telegram-end.orig"
POLL_SECONDS = 60
GRACE_SECONDS = 180
MAX_OFFLINE_SAMPLE_GAP = 100
LOG = logging.getLogger("fts-platform-monitor")


def atomic_json(path, value):
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        os.fchmod(f.fileno(), 0o600)
        json.dump(value, f)
    os.replace(tmp, path)


def read_history():
    try:
        return json.loads(HISTORY.read_text())
    except (OSError, ValueError):
        return {}


def message_id():
    try:
        value = MESSAGE.read_text().strip()
        if not value:
            return None
        if not value.isdigit() or int(value) <= 0:
            raise ValueError("Invalid saved Telegram message ID; refusing duplicate or deletion")
        return value
    except FileNotFoundError:
        return None


@contextlib.contextmanager
def locked():
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    with LOCK.open("a") as f:
        os.fchmod(f.fileno(), 0o600)
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def local_status():
    if any(p.exists() for p in (LOCAL, BRB / "telegram-notified", BRB / "offline",
                               BRB / "timer.pid", BRB / "fallback.pid")):
        return True
    result = subprocess.run(["systemctl", "is-active", "twitch-live-relay.service"],
                            capture_output=True, text=True, timeout=5)
    status = result.stdout.strip()
    if status in ("active", "activating", "reloading"):
        return True
    if status in ("inactive", "failed", "deactivating"):
        return False
    return None


def decide(states, tracked, previous, now):
    """Return (action, new state); unknown never counts as offline."""
    reset = {"message_id": tracked, "offline_since": None, "last_offline": None}
    if any(v is True for v in states.values()):
        return ("hold" if tracked else "start"), reset
    if any(v is not False for v in states.values()) or not tracked:
        return "hold", reset
    last = previous.get("last_offline")
    since = previous.get("offline_since")
    if (previous.get("message_id") != tracked or not isinstance(last, (int, float))
            or not isinstance(since, (int, float))
            or not 0 <= now - last <= MAX_OFFLINE_SAMPLE_GAP
            or since > last):
        since = now
    state = {"message_id": tracked, "offline_since": since, "last_offline": now}
    return ("end" if now - since >= GRACE_SECONDS else "hold"), state


def run_sender(path):
    # Existing sender scripts own the actual Telegram webhook and message-ID file.
    # Do not log stdout/stderr because HTTP-library errors may contain secrets.
    try:
        result = subprocess.run([str(path)], stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, timeout=50)
    except subprocess.TimeoutExpired:
        LOG.error("Telegram action timed out; will reconcile saved ID next poll")
        return False
    return result.returncode == 0


class PlatformOAuth:
    def __init__(self, token_url, client_id, secret):
        import requests
        self.requests = requests
        self.token_url = token_url
        self.client_id = client_id
        self.secret = secret
        self.token = None
        self.expires = 0

    def bearer(self):
        if self.token and time.monotonic() < self.expires:
            return self.token
        response = self.requests.post(self.token_url, data={
            "client_id": self.client_id, "client_secret": self.secret,
            "grant_type": "client_credentials"}, timeout=(5, 10))
        response.raise_for_status()
        data = response.json()
        self.token = data["access_token"]
        self.expires = time.monotonic() + max(0, float(data["expires_in"]) - 60)
        return self.token

    def get(self, url, params, headers=None):
        for _ in range(2):
            hdrs = {"Authorization": "Bearer " + self.bearer(), **(headers or {})}
            response = self.requests.get(url, params=params, headers=hdrs, timeout=(5, 10))
            if response.status_code == 401:
                self.token = None
                continue
            response.raise_for_status()
            return response.json()
        raise RuntimeError("OAuth authorization failed")


def twitch_status(api, login):
    # Validate the handle once per daemon lifecycle; an empty streams list for
    # an invalid handle cannot be interpreted as a confirmed offline channel.
    headers = {"Client-Id": api.client_id}
    if not getattr(api, "channel_id", None):
        users = api.get("https://api.twitch.tv/helix/users", {"login": login}, headers)["data"]
        matches = [u for u in users if u.get("login", "").casefold() == login.casefold()]
        if len(matches) != 1:
            raise ValueError("Twitch channel not found")
        api.channel_id = matches[0]["id"]
    data = api.get("https://api.twitch.tv/helix/streams",
                   {"user_id": api.channel_id}, headers)["data"]
    if not isinstance(data, list):
        raise ValueError("Unexpected Twitch response")
    if any(s.get("user_id") != api.channel_id or s.get("type") != "live" for s in data):
        raise ValueError("Unexpected Twitch stream response")
    return bool(data)


def kick_status(api, slug):
    data = api.get("https://api.kick.com/public/v1/channels", {"slug": slug})["data"]
    matches = [c for c in data if c.get("slug", "").casefold() == slug.casefold()]
    if len(matches) != 1:
        raise ValueError("Kick channel not found")
    status = matches[0].get("stream", {}).get("is_live")
    if type(status) is not bool:
        raise ValueError("Kick returned unknown stream status")
    return status


class YouTube:
    def __init__(self, handle, token_path, channel_id=None):
        self.handle = handle.lstrip("@").casefold()
        self.token_path = token_path
        self.channel_id = channel_id
        self.client = None
        self.credentials = None
        self.verified = False

    def connect(self):
        from google.oauth2.credentials import Credentials
        from google.auth.transport.requests import Request
        from googleapiclient.discovery import build
        from google_auth_httplib2 import AuthorizedHttp
        from httplib2 import Http
        from functools import partial
        if not self.credentials:
            self.credentials = Credentials.from_authorized_user_file(self.token_path)
        # Do not rewrite the token file used by existing YouTube start/end hooks.
        if not self.credentials.valid:
            self.credentials.refresh(partial(Request(), timeout=10))
        if not self.client:
            self.client = build("youtube", "v3", http=AuthorizedHttp(self.credentials, http=Http(timeout=12)),
                                cache_discovery=False)
        return self.client

    def live(self):
        client = self.connect()
        if not self.verified:
            channels = client.channels().list(part="id,snippet", mine=True).execute()["items"]
            matches = [c for c in channels if
                       (self.channel_id and c["id"] == self.channel_id) or
                       (not self.channel_id and
                        c.get("snippet", {}).get("customUrl", "").lstrip("@").casefold() == self.handle)]
            if len(matches) != 1:
                raise RuntimeError("Existing OAuth token does not match expected YouTube channel")
            self.channel_id = matches[0]["id"]
            self.verified = True
        result = client.liveBroadcasts().list(part="id,status,snippet",
                                               broadcastStatus="active",
                                               broadcastType="all", maxResults=50).execute()
        items = result["items"]
        if not isinstance(items, list):
            raise ValueError("Unexpected YouTube response")
        # Only count broadcasts that viewers can actually see. A preview or
        # scheduled event must not produce an announcement.
        for item in items:
            status = item.get("status", {})
            if item.get("snippet", {}).get("channelId") != self.channel_id:
                raise ValueError("Unexpected YouTube channel in broadcast response")
            if status.get("lifeCycleStatus") == "live" and status.get("privacyStatus") == "public":
                return True
        if result.get("nextPageToken"):
            return None  # Cannot prove that all other pages are offline.
        return False


class Sources:
    def __init__(self, config):
        self.config = config
        platforms = config.get("platforms", ["youtube", "twitch", "kick"])
        if not isinstance(platforms, list) or not platforms or not set(platforms) <= {"youtube", "twitch", "kick"}:
            raise ValueError("Explicit enabled platform list required")
        self.platforms = tuple(dict.fromkeys(platforms))
        self.youtube = YouTube(config["youtube_handle"], config.get("youtube_token", "/root/youtube-token.json"),
                               config.get("youtube_channel_id")) if "youtube" in platforms else None
        self.twitch = self.kick = None
        if "twitch" in platforms and config.get("twitch_client_id") and config.get("twitch_client_secret"):
            self.twitch = PlatformOAuth("https://id.twitch.tv/oauth2/token",
                                        config["twitch_client_id"], config["twitch_client_secret"])
        if "kick" in platforms and config.get("kick_client_id") and config.get("kick_client_secret"):
            self.kick = PlatformOAuth("https://id.kick.com/oauth/token",
                                      config["kick_client_id"], config["kick_client_secret"])

    def statuses(self):
        calls = {"youtube": lambda: self.youtube.live(),
                 "twitch": lambda: twitch_status(self.twitch, self.config["twitch_login"]) if self.twitch else None,
                 "kick": lambda: kick_status(self.kick, self.config["kick_slug"]) if self.kick else None}
        outcomes = {}
        for name in self.platforms:
            fn = calls[name]
            try:
                outcomes[name] = fn()
            except Exception as error:
                LOG.warning("%s check failed (%s); treating status as unknown",
                            name, type(error).__name__)
                outcomes[name] = None
        return outcomes


def poll(sources, probe_only=False):
    statuses = sources.statuses()
    try:
        statuses["moblin"] = local_status()
    except Exception as error:
        LOG.warning("Local status unknown (%s)", type(error).__name__)
        statuses["moblin"] = None
    if probe_only:
        print(json.dumps(statuses))
        return statuses
    with locked():
        # A READY hook may have run while the remote checks were in flight.
        try:
            statuses["moblin"] = local_status()
        except Exception:
            statuses["moblin"] = None
        tracked = message_id()
        action, history = decide(statuses, tracked, read_history(), time.time())
        atomic_json(HISTORY, history)
        LOG.info("status=%s decision=%s", json.dumps(statuses), action)
        if action == "start":
            if run_sender(START) and message_id():
                LOG.info("Telegram start confirmed; ID saved")
            else:
                LOG.warning("Telegram start not confirmed; will retry on next poll")
        elif action == "end":
            if run_sender(END) and not message_id():
                LOG.info("Telegram end confirmed; ID removed")
                atomic_json(HISTORY, {})
            else:
                LOG.warning("Telegram deletion not confirmed; preserving ID")


def local_event(start):
    with locked():
        RUN.mkdir(mode=0o700, parents=True, exist_ok=True)
        if start:
            LOCAL.touch(mode=0o600)
            atomic_json(HISTORY, {})
            if message_id():
                return 0
            if run_sender(START) and message_id():
                LOG.info("Telegram live notification sent and ID saved (Moblin)")
                return 0
            return 1
        LOCAL.unlink(missing_ok=True)
        # Keep ID until all configured platforms have been confirmed offline.
        atomic_json(HISTORY, {})
        LOG.info("Moblin ended; monitoring remote platforms before deletion")
        return 0


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["probe", "run", "start-local", "end-local"])
    parser.add_argument("--config", default=str(CONFIG))
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if args.mode in ("start-local", "end-local"):
        return local_event(args.mode == "start-local")
    with open(args.config, encoding="utf-8") as f:
        sources = Sources(json.load(f))
    if args.mode == "probe":
        statuses = poll(sources, probe_only=True)
        return 0 if all(v is not None for v in statuses.values()) else 2
    while True:
        began = time.monotonic()
        try:
            poll(sources)
        except Exception as error:
            LOG.error("Poll failed (%s); no deletion attempted on unknown status", type(error).__name__)
        time.sleep(max(1, POLL_SECONDS - (time.monotonic() - began)))


if __name__ == "__main__":
    raise SystemExit(main())
