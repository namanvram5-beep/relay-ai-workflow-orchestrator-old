#!/usr/bin/env python3
"""SIGKILL the Relay worker process from inside its container (Linux only).

    docker compose exec worker python tools/crash_worker.py

With `init: true` the container's PID 1 is tini, so the worker is a normal child
process that can be SIGKILLed (a PID-1 process ignores SIGKILL sent from inside
its own namespace). The worker dies with no chance to clean up - a genuine
crash - the container exits 137, and `restart: unless-stopped` makes Docker
start a fresh worker, which reclaims the run once the dead worker's lease expires.
"""

import os
import signal
import sys

me = os.getpid()
killed = []
for pid in filter(str.isdigit, os.listdir("/proc")):
    if int(pid) in (1, me):
        continue
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            cmd = f.read().replace(b"\0", b" ")
    except OSError:
        continue
    if b"app.worker" in cmd:
        os.kill(int(pid), signal.SIGKILL)
        killed.append(pid)
print(f"SIGKILLed worker pid(s): {', '.join(killed) or 'none found'}")
sys.exit(0 if killed else 1)
