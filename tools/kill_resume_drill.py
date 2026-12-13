#!/usr/bin/env python3
"""Kill-and-resume drill for Relay (stdlib only).

Spawns the worker as a child process, HARD-kills it (SIGKILL on POSIX,
TerminateProcess on Windows - no graceful shutdown) at a chosen point of a
wf_slow_fulfillment run, restarts it, waits for the run to finish, then runs
the official scripts/duplication_check.py against the mock world ledger.

Kill points:
  delay     - during the 20 s pack_delay (the drill from EVALUATION_GUIDE.md)
  inflight  - while the create_shipment POST is in flight: the mock world is
              slowed so the call lands AFTER the worker died and BEFORE the step
              was persisted (the crash window from DATA_MODEL.md)

Usage (API + mock world already running; no other worker running):
    python tools/kill_resume_drill.py --point delay
    python tools/kill_resume_drill.py --point inflight
"""

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def call(method, url, body=None, token=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read() or b"{}")


def start_worker():
    return subprocess.Popen([sys.executable, "-m", "app.worker"], cwd=ROOT, env=os.environ.copy(),
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def count_workers():
    """Number of live `app.worker` processes (proves nothing else can resume the run)."""
    if os.name == "nt":
        cmd = ["powershell", "-NoProfile", "-Command",
               "@(Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | "
               "Where-Object { $_.CommandLine -match 'app\\.worker' }).Count"]
    else:
        cmd = ["sh", "-c", "pgrep -fc 'app\\.worker' || true"]
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=20).stdout.strip()
    except Exception as e:  # informational only
        return f"unknown ({type(e).__name__})"


def hard_kill(proc):
    """No graceful shutdown. On Windows a venv python.exe is a launcher with a
    child interpreter, so kill the whole tree (taskkill /F /T = TerminateProcess)."""
    if os.name == "nt":
        subprocess.call(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        proc.kill()  # SIGKILL
    proc.wait()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--api", default="http://127.0.0.1:8080")
    ap.add_argument("--world", default="http://127.0.0.1:9210")
    ap.add_argument("--token", default=os.getenv("RELAY_API_TOKEN", "relay-demo-token"))
    ap.add_argument("--point", choices=["delay", "inflight"], default="delay")
    a = ap.parse_args()

    call("POST", f"{a.world}/admin/reset")
    call("POST", f"{a.world}/admin/config", {"mode": "ok", "fail_rate": 0, "latency_ms": 0})
    worker = start_worker()
    print(f"[drill] worker started pid={worker.pid}")
    run = call("POST", f"{a.api}/workflows/wf_slow_fulfillment/trigger",
               {"input": {"order_id": "ord_2003", "customer_email": "lena@example.com"}}, a.token)
    run_id = run["run_id"]
    print(f"[drill] triggered {run_id}")

    def trace():
        return call("GET", f"{a.api}/runs/{run_id}", token=a.token)

    def step(t, node):
        return next((s for s in t["steps"] if s["node_id"] == node), None)

    deadline = time.time() + 60
    if a.point == "delay":
        while time.time() < deadline:
            ledger = call("GET", f"{a.world}/admin/ledger")["entries"]
            d = step(trace(), "pack_delay")
            if any(e["action"] == "email.send" for e in ledger) and d and d["status"] == "waiting":
                break
            time.sleep(0.3)
        time.sleep(2)
        where = "during pack_delay (confirm email already in the ledger, delay step 'waiting')"
    else:
        while time.time() < deadline:
            d = step(trace(), "pack_delay")
            if d and d["status"] == "waiting":
                break
            time.sleep(0.3)
        # Slow the world so the shipment call is still in flight when we kill.
        call("POST", f"{a.world}/admin/config", {"latency_ms": 4000})
        while time.time() < deadline:
            s = step(trace(), "create_shipment")
            if s and s["status"] == "running" and s["attempt"] >= 1:
                break
            time.sleep(0.2)
        time.sleep(1.5)
        where = "while the create_shipment POST was in flight (mock world latency 4000 ms)"

    hard_kill(worker)
    print(f"[drill] HARD-KILLED worker pid={worker.pid} (process tree) {where}")
    print(f"[drill] worker processes alive after kill: {count_workers()}")
    t = trace()
    print(f"[drill] run status at kill: {t['status']}; steps: " + ", ".join(f"{s['node_id']}={s['status']}" for s in t["steps"]))

    if a.point == "inflight":
        time.sleep(4)  # let the in-flight shipment land in the world after the worker died
        ledger = call("GET", f"{a.world}/admin/ledger")["entries"]
        print(f"[drill] shipment executed by the world after the kill: {any(e['action'] == 'shipment.create' for e in ledger)}")
        call("POST", f"{a.world}/admin/config", {"latency_ms": 0})

    time.sleep(1)
    worker = start_worker()
    print(f"[drill] worker restarted pid={worker.pid}")
    try:
        deadline = time.time() + 120
        while time.time() < deadline:
            t = trace()
            if t["status"] in ("succeeded", "failed", "cancelled"):
                break
            time.sleep(1)
        print(f"[drill] final run status: {t['status']}")
        for s in t["steps"]:
            print(f"    #{s['sequence']} {s['node_id']:<16} {s['status']:<10} attempt={s['attempt']} "
                  f"key={s.get('idempotency_key')} replayed={bool((s.get('output') or {}).get('replayed'))} "
                  f"resumed_after_crash={bool((s.get('meta') or {}).get('resumed_after_crash'))}")
    finally:
        hard_kill(worker)

    print("[drill] running scripts/duplication_check.py")
    rc = subprocess.call([sys.executable, str(ROOT / "scripts" / "duplication_check.py"), "--url", a.world])
    sys.exit(rc if t["status"] == "succeeded" else 2)


if __name__ == "__main__":
    main()
