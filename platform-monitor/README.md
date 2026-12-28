# Platform notification monitor

A lightweight polling service for a stream server with existing Telegram start/end
scripts and Moblin BRB hooks. It reads official Twitch Helix, Kick Public API,
and authenticated YouTube Live Broadcasting status once per minute. Existing
Telegram sender scripts, credentials, notification format and streaming
configuration stay in place. A shared lock serializes all sources and only one
saved Telegram announcement ID is used. Offline grace starts only when *all*
sources are confirmed offline; unavailable credentials or failed API requests
hold the announcement rather than treating the channel as offline.

## Setup

1. Run locally: `python3 -m unittest -v` in this directory.
2. On the server, use the existing YouTube Python venv and token. Configure the
   canonical channel handles. The configure command writes a root-only JSON
   file; the client secrets are entered with echo disabled, never in shell args.
   `/root/youtube-venv/bin/python install.py configure --youtube CHANNEL --twitch LOGIN --kick SLUG`
   If all platforms always broadcast together, optionally enable YouTube only:
   `/root/youtube-venv/bin/python install.py configure --platforms youtube --youtube CHANNEL`.
   No Twitch or Kick authentication is needed in this mode; those platforms are not queried.
   For the three-platform mode, repeat the configure command with `--twitch-credentials` and
   `--kick-credentials` to enter the platform app credentials.
3. Probe only (no Telegram or stream changes):
   `/root/youtube-venv/bin/python monitor.py probe`
   Any missing authentication, wrong channel, or unexpected API result is
   `null` (unknown), not offline. All enabled API responses must be verified.
4. Wait until the existing stream is finished, BRB expired, and the Telegram
   announcement removed. Install only after every platform and Moblin report
   offline: `/root/youtube-venv/bin/python install.py install`.
   No MediaMTX restart. Existing notification hook files are backed up to
   /opt/fts-platform-monitor/backup before they are wrapped.
5. `systemctl status fts-platform-monitor --no-pager`; use its system journal
   to check decisions. Start a real stream explicitly with the owner's
   permission; check one new Telegram announcement, then confirm no duplicates
   and deletion only after all sources really go offline.
6. Roll back during a fully idle session:
   `/root/youtube-venv/bin/python install.py rollback`.

The first version does not rely on an unofficial TikTok endpoint. A livestream
simultaneously published to any monitored channel still gets the announcement.
Never commit access tokens, secrets, or the root-only local config.
