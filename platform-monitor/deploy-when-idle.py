#!/usr/bin/env python3
"""Schedule the tested installer for the first confirmed idle period."""
import time
import install

deadline = time.monotonic() + 24 * 60 * 60
busy = (
    "Local session or announcement still exists; wait until original end hook completes.",
    "All enabled sources must be confirmed offline before installation.",
)
print("Waiting for idle streaming server (maximum 24 hours).", flush=True)
while time.monotonic() < deadline:
    try:
        install.idle()
    except RuntimeError as exc:
        if str(exc) not in busy:
            raise
        print("Not idle yet; leaving production unchanged.", flush=True)
        time.sleep(60)
    else:
        # The installer repeats its own preflight; any installation failure stops this job.
        install.install()
        break
else:
    raise SystemExit("No safe installation window within 24 hours.")
