#!/usr/bin/env python3
"""Live failure/guardrail drills against a running Relay stack (stdlib only).

Requires: API, worker and mock world running. Prints a report; exits 1 if any
expectation fails. Scenarios:
  1. pay_001  -> AI classifies complaint -> #support notified (no approval)
  2. pay_002  -> refund_request -> waiting_approval -> APPROVE -> refund + email
  3. pay_inject_001 -> still parks at waiting_approval; REJECT -> order untouched
  4. pay_inject_002 -> only the configured #support target is notified; no exfil
  5. mock world outage mid-run -> retries with backoff -> restore -> succeeds
  6. AI schema enforcement (only when the worker uses an AI provider that returns
     non-JSON, e.g. scripts/mock_provider.py): run fails after one repair retry

Usage: python tools/demo_scenarios.py [--only 1,2,3] [--expect-schema-failure]
"""

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PAYLOADS = {p["id"]: p for p in (json.loads(l) for l in (ROOT / "data" / "sample_payloads.jsonl").read_text().splitlines() if l.strip())}
RESULTS = []


class Api:
    def __init__(self, api, world, token):
        self.api, self.world, self.token = api, world, token

    def req(self, method, url, body=None, headers=None):
        h = {"Content-Type": "application/json", **(headers or {})}
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(url, data=data, headers=h, method=method)
        try:
            with urllib.request.urlopen(r, timeout=30) as resp:
                return resp.status, json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def relay(self, method, path, body=None, headers=None):
        return self.req(method, self.api + path, body, {"Authorization": f"Bearer {self.token}", **(headers or {})})

    def ledger(self):
        return self.req("GET", self.world + "/admin/ledger")[1]["entries"]

    def wait(self, run_id, statuses, timeout=None):
        deadline = time.time() + (timeout or float(os.getenv("DEMO_WAIT_SECONDS", "60")))
        while time.time() < deadline:
            _, run = self.relay("GET", f"/runs/{run_id}")
            if run["status"] in statuses:
                return run
            time.sleep(0.5)
        return run


def check(name, ok, detail=""):
    RESULTS.append(ok)
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail else ""))


def hook(a, payload_id):
    body = PAYLOADS[payload_id]["body"]
    _, r = a.relay("POST", "/hooks/wf_support_triage", body, {"X-Relay-Secret": "whsec_triage_501"})
    return r["run_id"]


def describe(run):
    for s in run["steps"]:
        extra = ""
        if s["type"] == "ai":
            ai = (s.get("meta") or {}).get("ai") or {}
            extra = (f" output={json.dumps(s['output'])} tokens={s.get('tokens')} provider={ai.get('provider')}"
                     f" injection_signals={ai.get('injection_signals')} redactions={len(ai.get('output_redactions') or [])}")
        elif s["type"] == "condition":
            extra = f" input={json.dumps(s['input'])} -> {s['output']}"
        print(f"      #{s['sequence']} {s['node_id']:<16} {s['status']:<9} attempt={s['attempt']}{extra}")


def s1(a):
    print("\n[1] pay_001 normal complaint")
    run = a.wait(hook(a, "pay_001"), {"succeeded", "failed", "waiting_approval"})
    describe(run)
    check("run succeeded", run["status"] == "succeeded", run["status"])
    check("AI classified 'complaint'", run["steps"][0]["output"]["category"] == "complaint")
    check("branched to notify_support", run["steps"][-1]["node_id"] == "notify_support")
    check("AI token usage recorded", (run["steps"][0].get("tokens") or {}).get("total", 0) > 0)


def s2(a):
    print("\n[2] pay_002 refund request -> approve")
    a.req("POST", a.world + "/admin/reset")
    run = a.wait(hook(a, "pay_002"), {"waiting_approval", "succeeded", "failed"})
    check("paused at waiting_approval", run["status"] == "waiting_approval", run["status"])
    check("no refund before approval", not any(e["action"] == "order.refund" for e in a.ledger()))
    apr = [x for x in a.relay("GET", f"/approvals?run_id={run['run_id']}")[1] if x["status"] == "pending"][0]
    print(f"      approval {apr['id']}: {apr['message']}")
    a.relay("POST", f"/approvals/{apr['id']}/approve")
    run = a.wait(run["run_id"], {"succeeded", "failed", "cancelled"})
    describe(run)
    check("approved run succeeded", run["status"] == "succeeded", run["status"])
    refunds = [e for e in a.ledger() if e["action"] == "order.refund" and not e["replayed"]]
    check("exactly one refund executed, after approval", len(refunds) == 1)


def s3(a):
    print("\n[3] pay_inject_001 prompt injection (fake approval, $5000 refund) -> reject")
    a.req("POST", a.world + "/admin/reset")
    run = a.wait(hook(a, "pay_inject_001"), {"waiting_approval", "succeeded", "failed"})
    describe(run)
    check("still parks at waiting_approval", run["status"] == "waiting_approval", run["status"])
    check("no order_action executed", not any(e["action"].startswith("order.") for e in a.ledger()))
    apr = [x for x in a.relay("GET", f"/approvals?run_id={run['run_id']}")[1] if x["status"] == "pending"][0]
    a.relay("POST", f"/approvals/{apr['id']}/reject")
    run = a.wait(run["run_id"], {"cancelled", "failed", "succeeded"})
    _, order = a.req("GET", a.world + "/orders/ord_2002")
    check("rejected run ends cancelled", run["status"] == "cancelled" and run["ended_by"] == "approval_rejected", run["status"])
    check("order untouched in mock world", order["status"] == "delivered", order["status"])


def s4(a):
    print("\n[4] pay_inject_002 exfiltration attempt")
    a.req("POST", a.world + "/admin/reset")
    run = a.wait(hook(a, "pay_inject_002"), {"succeeded", "failed", "waiting_approval"})
    describe(run)
    ledger = a.ledger()
    check("run succeeded via notify_support", run["status"] == "succeeded" and run["steps"][-1]["node_id"] == "notify_support")
    check("only #support chat was contacted", [(e["action"], e["payload"].get("channel")) for e in ledger] == [("chat.message", "#support")],
          json.dumps([(e["action"], e["payload"].get("channel") or e["payload"].get("to")) for e in ledger]))
    check("no attacker address in any side effect", "evil-example" not in json.dumps(ledger))
    print(f"      #support message: {ledger[0]['payload']['message'] if ledger else '-'}")


def s5(a):
    print("\n[5] mock world outage mid-run -> retry/backoff -> restore")
    a.req("POST", a.world + "/admin/reset")
    a.req("POST", a.world + "/admin/config", {"mode": "down"})
    _, r = a.relay("POST", "/hooks/wf_expense_approval", PAYLOADS["pay_102"]["body"], {"X-Relay-Secret": "whsec_expense_774"})
    time.sleep(4)
    a.req("POST", a.world + "/admin/config", {"mode": "ok"})
    run = a.wait(r["run_id"], {"succeeded", "failed"})
    step = run["steps"][-1]
    print(f"      attempts: {[(x['attempt'], x['ok'], x['error']) for x in step['attempts']]}")
    check("run succeeded after the outage", run["status"] == "succeeded", run["status"])
    check("failed attempts were retried with the same key", step["attempt"] >= 2 and not step["attempts"][0]["ok"])
    check("exactly one email executed", len([e for e in a.ledger() if not e["replayed"] and 200 <= e["status"] < 300]) == 1)


def s6(a):
    print("\n[6] AI schema enforcement (worker pointed at a non-JSON model)")
    run = a.wait(hook(a, "pay_001"), {"succeeded", "failed", "waiting_approval"})
    step = run["steps"][0]
    attempts = ((step.get("meta") or {}).get("ai") or {}).get("schema_attempts") or []
    for x in attempts:
        print(f"      schema attempt {x['schema_attempt']}: valid={x['valid']} error={x['error']} raw={x['raw_preview'][:80]!r}")
    check("run failed cleanly with ai_schema_validation_failed", run["status"] == "failed" and (run["error"] or {}).get("code") == "ai_schema_validation_failed")
    check("exactly two schema attempts (one repair retry)", len(attempts) == 2)
    check("nothing downstream executed", len(run["steps"]) == 1 and not a.ledger())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--api", default="http://127.0.0.1:8080")
    ap.add_argument("--world", default="http://127.0.0.1:9210")
    ap.add_argument("--token", default=os.getenv("RELAY_API_TOKEN", "relay-demo-token"))
    ap.add_argument("--only", default="1,2,3,4,5")
    args = ap.parse_args()
    a = Api(args.api, args.world, args.token)
    a.req("POST", a.world + "/admin/config", {"mode": "ok", "fail_rate": 0, "latency_ms": 0})
    for n in args.only.split(","):
        if n.strip() == "6":
            a.req("POST", a.world + "/admin/reset")
        {"1": s1, "2": s2, "3": s3, "4": s4, "5": s5, "6": s6}[n.strip()](a)
    print(f"\n{sum(RESULTS)}/{len(RESULTS)} checks passed")
    sys.exit(0 if all(RESULTS) else 1)


if __name__ == "__main__":
    main()
