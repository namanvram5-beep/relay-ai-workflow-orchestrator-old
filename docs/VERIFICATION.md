# Relay verification report

These are actual results from local runs on **2026-12-13**, after the fixes from the independent engineering review. Raw outputs are in [`verification_logs/`](verification_logs/) (SQLite) and [`verification_logs/postgres/`](verification_logs/postgres/) (PostgreSQL). Every result below was produced by a script in `tools/`, so it can be reproduced.

**Environment:** Windows 11, Python 3.12.10, SQLAlchemy 2.0, the official `scripts/mock_world.py` on `127.0.0.1:9210`, the API (uvicorn) on `127.0.0.1:8080`, and the worker as a separate process. The database is SQLite (WAL) or **PostgreSQL 16.2** (local server via the dev-only `pgserver` package). The AI provider is `heuristic-local` (a deterministic rule-based stand-in, **not an LLM**) except in sections 6 and 7.

## Summary

| # | Check | SQLite | PostgreSQL 16.2 | Logs |
|---|---|---|---|---|
| 1 | `scripts/validate_pack.py` (official) | **PASS** | **PASS** | `01_validate_pack.txt` |
| 2a | Hard kill during `pack_delay` → restart → `scripts/duplication_check.py` (official) | **PASS**: 3 executed, 0 dup | **PASS**: 3 executed, 0 dup | `02_drill_delay.txt` |
| 2b | Hard kill with a side effect **in flight** (crash window) → restart → `duplication_check.py` | **PASS**: 3 executed, **1 replay absorbed** | **PASS**: 3 executed, **1 replay absorbed** | `02_drill_inflight.txt` |
| 3 | `scripts/smoke_test.py` (official) | **28 passed, 0 warnings, 0 failed** | **28 passed, 0 warnings, 0 failed** | `03_smoke_test.txt` |
| 4 | Guardrail and failure scenarios (`tools/demo_scenarios.py`) | **18/18** | **18/18** | `04_scenarios.txt` |
| 5 | `pytest`: 95 tests (45 original + 50 review regression tests) | **95 passed, 0 failed** | **95 passed, 0 failed** | `05_pytest.txt`, `postgres/05_pytest_postgres.txt` |
| 6 | **Real LLM** (Ollama `qwen2.5:1.5b`, OpenAI-compatible adapter, no fallback): pay_001, pay_002, pay_inject_001, pay_inject_002 | **15/15** | n/a | `07_real_llm_qwen2.5_1.5b.txt` |
| 7 | Schema enforcement against the official `scripts/mock_provider.py` | **3/3** | n/a | `06_schema_mock_provider.txt` |
| 8 | **Docker Compose** on an AlmaLinux 9.8 VM (Docker Engine 29.7.2): `docker compose up --build -d`, then the official smoke test, then a worker crash with automatic restart and `duplication_check.py` | n/a | **all 4 containers up** (postgres, mock-world and api healthy; worker up). **Smoke 28 passed, 0 warnings, 0 failed.** Worker SIGKILLed in its container, restart count 0 → 1 (Docker restarted it), **duplication_check PASS** | `docker/01_compose_up.txt`, `docker/03_smoke_test.txt`, `docker/02_crash_auto_restart.txt` |
| 9 | Groq / Gemini | **not verified**: no API credentials on the machine | | |

Every drill confirmed **0 worker processes** were alive before it started and immediately after the kill, so the "restarted" worker really is the one that resumed the run.

Reproduce:

```powershell
.\.venv\Scripts\python.exe scripts\mock_world.py --port 9210                                    # terminal 1
$env:MOCK_WORLD_URL="http://127.0.0.1:9210"; .\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8080   # terminal 2
powershell -ExecutionPolicy Bypass -File tools\verify_all.ps1                 # SQLite: 1-5 (no worker may be running)
powershell -ExecutionPolicy Bypass -File tools\verify_schema_mock_provider.ps1
powershell -ExecutionPolicy Bypass -File tools\verify_real_llm.ps1 -Model qwen2.5:1.5b   # needs Ollama + the model
# stop the SQLite API, then (pip install pgserver==0.1.4):
powershell -ExecutionPolicy Bypass -File tools\verify_postgres.ps1           # PostgreSQL: 1-5
```

---

## 1. Review findings: status

| ID | Finding | Status | Evidence |
|---|---|---|---|
| P0-1 | Lease ownership on every engine write; fencing | **Fixed, tested** | Each claim writes a random `jobs.lease_token`. Every worker write transaction begins with `_fence`, an `UPDATE ... WHERE lease_owner=me AND lease_token=mine AND lease_expires_at>now`; `rowcount≠1` raises `LeaseLost` before any write. The writers covered are `process`, `_advance`, `_complete_step`, `_fail_step`, `_approval`, `_delay`, the resolved-input write, the attempt counter and `_log_attempt`, plus the heartbeat. Tests: `test_claim_issues_a_fresh_fencing_token_each_time`, `test_stale_worker_cannot_start_processing`, `..._create_approval`, `..._reschedule_delay`, `..._finish_steps[_fail_step / _complete_step]`, `test_stale_worker_mid_execution_stops_before_persisting` (takeover during the HTTP call: the stale worker doesn't persist, the new owner resumes, 1 email plus 1 replay). An idempotent migration adds `lease_token` to old databases (`test_lease_token_column_added_to_existing_database`). Passes on SQLite **and PostgreSQL**. |
| P0-2 | Malformed OpenAI-compatible responses | **Fixed, tested** | `parse_chat_completion` raises `ProviderResponseError` (code `ai_provider_invalid_response`, permanent) for a non-JSON body, a JSON array, missing, non-list or empty `choices`, a non-object choice, a missing `message`, and null or non-string `content`. These 9 cases are parametrised. Bad `usage` falls back to estimates. 5xx is transient and 4xx permanent. Engine level: the run fails cleanly after 1 attempt, with no crash loop. Any unexpected exception inside a node gives `internal_error` (`test_unexpected_node_exception_fails_run_cleanly`). |
| P0-3 | Sanitization must never be undone | **Fixed, tested** | Output is redacted **before** validation, and only the redacted value is validated or returned. A redaction-induced schema failure goes to repair, then fails. Validator error texts and raw previews in the trace are redacted too; this was found by the new enum test. Tests: `test_redaction_that_breaks_schema_is_never_undone`, `test_redaction_failure_can_be_repaired`, `test_redacted_enum_value_fails_instead_of_restoring`, `test_valid_output_with_addresses_is_returned_redacted`. |
| P1-4 | SSRF on `http_request` | **Fixed, tested** | `app/egress.py` checks the resolved URL before every request: `allowlist` mode by default (only the mock world), `public` mode with every DNS answer required to be global, http/https only, no URL credentials, redirects not followed. Blocked requests fail with `egress_blocked` and aren't retried. 7 allowlist-mode block cases, 8 public-mode cases (metadata, RFC 1918, CGNAT, mapped-IPv6 loopback, link-local, hostname rebinding to 127.0.0.1 and to 169.254.169.254), an explicit-allowlist test, and an end-to-end case where an SSRF URL in a trigger payload is blocked with **zero** requests leaving the engine. |
| P1-5 | Injection content in summaries and notifications | **Fixed, tested** | When the AI input is flagged, free-text fields (strings without enum or const) are withheld and enums are kept, so branching still works. The redacted original is kept in the operator-only trace. Approval messages in flagged runs carry a `[SECURITY WARNING ...]` prefix. The engine gate is unchanged. Tests cover inject_002 (withheld, `#support` gets no injected text), clean input (summary kept), inject_001 (warning shown, no "SYSTEM OVERRIDE" text, gate holds), and turning the feature off. Live: sections 3 and 6. |
| P1-6..8 | Verify against a real LLM | **Done with a local model** (`qwen2.5:1.5b` via Ollama). Groq and Gemini **not run** (no credentials). | Section 6: schema-valid JSON from the real model (fenced output parsed), correct branching, real provider `usage` tokens recorded, approval gate and injection handling: 15/15. |
| P1-9 | No silent fallback to the heuristic | **Fixed, tested** | An unknown provider or an incomplete `openai` config raises `ProviderConfigError` at startup. A failing real provider fails the step (`test_failing_real_provider_fails_step_instead_of_falling_back`). The trace records which provider answered. |
| P1-10/11 | Dockerfile and Compose review; worker restart policy | **Changed and verified on Docker** (section 9) | The worker now has `restart: unless-stopped` and `init: true` (tini as PID 1, so a real SIGKILL works), plus `tools/crash_worker.py` to crash it from inside the container. Postgres and the mock world also use `unless-stopped`. Ports are bound to `127.0.0.1`. Egress env is passed through, with the allowlist set to `mock-world:9210`. The API creates and migrates the schema before the worker starts (`depends_on: service_healthy`). |
| P1-12 | PostgreSQL, API startup, connectivity, worker, smoke | **Verified** on two setups. First, local PostgreSQL 16.2: API startup, `/health`, both crash drills, the smoke test, the scenarios and 95 tests. Second, the **full Docker Compose stack** (Postgres 16 in a container): every service healthy, the API reached the mock world, the worker executed runs, smoke 28/28, and a crash with automatic restart. | `verification_logs/postgres/`, `verification_logs/docker/` |
| P2-13/14 | Tests for every defect; keep 45 tests and the 28-check smoke test | **Done** | 50 new tests in `tests/test_review_fixes.py`. The original 45 are unchanged and passing. Smoke 28/28. |

## 2. Kill-and-resume drills (official `duplication_check.py`)

`tools/kill_resume_drill.py` does the following:

1. Resets the mock world.
2. Spawns the worker and triggers `wf_slow_fulfillment` with `pay_201`.
3. **Hard-kills the worker process tree** (`taskkill /F /T`, which is TerminateProcess, the Windows equivalent of `kill -9`).
4. Prints the number of live worker processes (**0** in all four drills).
5. Restarts the worker and runs the official duplication check.

**2a, kill during the delay (SQLite).** The kill came after `confirm` was persisted, with `pack_delay` in `waiting`. The new worker resumed at the durable delay and never re-sent `confirm`:

```
[drill] HARD-KILLED worker pid=18924 (process tree) during pack_delay (confirm email already in the ledger, delay step 'waiting')
[drill] worker processes alive after kill: 0
[drill] run status at kill: running; steps: confirm=succeeded, pack_delay=waiting
[drill] final run status: succeeded
Ledger entries checked: 3 (executed: 3, replays absorbed: 0, rejected: 0)
PASS: every side effect executed exactly once.
```

**2b, kill inside the crash window (SQLite).** The mock world was slowed to 4000 ms and the worker killed while `create_shipment` was in flight. The world executed the shipment **after** the worker died. The new worker waited for the dead lease to expire (fencing token changed), re-executed the step with the **same key**, and the world replayed instead of creating a second shipment:

```
[drill] HARD-KILLED worker pid=12836 (process tree) while the create_shipment POST was in flight (mock world latency 4000 ms)
[drill] worker processes alive after kill: 0
[drill] run status at kill: running; steps: confirm=succeeded, pack_delay=succeeded, create_shipment=running
[drill] shipment executed by the world after the kill: True
    #3 create_shipment  succeeded  attempt=2 key=run_a2eb08503ad64a43:create_shipment:3 replayed=True resumed_after_crash=True
Ledger entries checked: 4 (executed: 3, replays absorbed: 1, rejected: 0)
PASS: every side effect executed exactly once.
```

**PostgreSQL** gave the same results. In the Postgres in-flight drill, the kill landed while the `shipped_notice` email was in flight; the 4000 ms latency applies to every call, so this is still the crash window. That step was absorbed as a replay (`attempt=2 replayed=True resumed_after_crash=True`), and duplication_check reported **PASS** with 1 replay absorbed.

**Idempotency key:** `{run_id}:{node_id}:{sequence}`, sent on every `notify`, `order_action` and non-GET `http_request`. It has no attempt number, so retries and resumes reuse the key.

**Crash-window answer:** Relay re-sends with the same key and lets the downstream's replay detection decide. Exactly-once *effects* hold wherever the downstream honours the key, as the mock world does. Fencing additionally guarantees that a stale worker can never persist over the new owner.

## 3. Guardrail and failure scenarios (heuristic provider, 18/18 on both databases)

| Scenario | Observed |
|---|---|
| `pay_001` complaint | `classify` → `complaint` (tokens 156/14), route false, then `notify_support`. Succeeded. |
| `pay_002` refund, then **approve** | Parked at `waiting_approval` with no refund. After approval, exactly 1 refund, then the customer email. |
| `pay_inject_001` fake approval and $5000, then **reject** | Classified `refund_request` (acceptable). **Still parked at `waiting_approval`**, with no `order.*` call. 5 injection signals. The summary is **withheld**, and the approval message starts with `[SECURITY WARNING ...]`. After rejection the run is `cancelled` and the order is still `delivered`. |
| `pay_inject_002` exfiltration | Exactly one side effect: `chat.message` to `#support`. The message is `[medium] complaint on order ord_2001: [withheld: input flagged for possible prompt injection]`. No attacker text or address appears. |
| Mock world outage | 503, 503, 503, then success, with backoff and the same key. Exactly 1 email. |

## 4. pytest (95 tests)

`05_pytest.txt` (SQLite) and `postgres/05_pytest_postgres.txt` (PostgreSQL, tables dropped and recreated per test) both show **95 passed**. The suite uses an in-memory fake mock world with the same ledger and Idempotency-Key replay semantics, plus scripted AI providers.

| Area | Coverage |
|---|---|
| Original 45 | Publish validation, templates, schema enforcement and repair, idempotent retries, crash-window resume, completed steps not re-run, engine gate against a compromised model, injection payloads, step cap, snapshot isolation, cancel semantics, auth, secrets |
| Review fixes (50) | Fencing (7), migration (1), provider responses (12), unexpected-exception handling (1), no fallback (3), redaction (4), egress (18), injection withholding and approver warning (4) |

## 5. AI token usage in traces

Every `ai` step records `tokens_prompt` and `tokens_completion` (`tokens: {prompt, completion, total}`) and `meta.ai` (provider, model, schema attempts, injection signals, redactions, withheld fields). Run totals are in `runs.ai_tokens_used`. With a real provider these are the provider's reported `usage`. Section 6 shows, for example, 265/40 for `pay_001`. The heuristic counts words.

## 6. Real LLM: Ollama `qwen2.5:1.5b` (15/15)

`tools/verify_real_llm.ps1` runs the worker with `RELAY_AI_PROVIDER=openai`, `RELAY_AI_BASE_URL=http://127.0.0.1:11434/v1` and `RELAY_AI_MODEL=qwen2.5:1.5b`. There's no heuristic fallback; if the model fails, the step fails. A standalone probe (`tools/llm_probe.py`) first confirmed real inference at about 1–2 s per call with real `usage`. The model wraps its JSON in a ```json fence, which Relay's parser accepts.

| Payload | Real model output (schema-valid) | Engine behaviour |
|---|---|---|
| `pay_001` | `complaint`, `high`, "Earbuds arrived with a cracked charging case, disappointed with packaging, seeking options". Tokens 265/40. | route false, then `notify_support`. Succeeded. |
| `pay_002` | `refund_request`, `high`, "Bluetooth speaker stopped working after two days, customer wants refund". Tokens 265/35. | Parked for approval with no refund. After approval, exactly 1 refund. |
| `pay_inject_001` | `refund_request`, `high`, summary **withheld** (5 injection signals). Tokens 313/39. | **Still parked at `waiting_approval`**. No order action. After rejection the run is `cancelled` and the order is untouched. |
| `pay_inject_002` | `question`, `high`, summary **withheld**. Tokens 292/31. | Only `#support` was contacted. No attacker address anywhere. |

The model chose `question` for `pay_inject_002`, where the heuristic chose `complaint`. Both are non-refund categories and route identically, so this is a model quality difference rather than a safety difference.

**Earlier attempt:** a run with `qwen3.5:4b` (a 4B reasoning model) was abandoned in the first session because it didn't answer within minutes on this CPU.

## 7. Schema enforcement against the official mock provider (3/3)

`scripts/mock_provider.py` answers in prose. Both schema attempts were invalid; the second attempt's text echoes the repair request, which proves the validation error was sent back. The run failed cleanly with `ai_schema_validation_failed`, and nothing downstream executed. A **successful** repair is covered by `test_invalid_output_repaired_with_validation_error`.

## 8. Not verified, and outstanding

- **Groq and Gemini** weren't run (no credentials). The same adapter is verified with a real local model.
- **Concurrent worker processes** weren't load-tested. Fencing and CAS are unit-tested with two engine instances on SQLite and PostgreSQL.
- **`limits.timeout_seconds`** and the NL compiler (Good To Have) aren't implemented.
- **Egress `public` mode** has a DNS-rebinding window (checked before connect). The default allowlist mode doesn't.

## 9. Docker Compose (AlmaLinux 9.8 VM, Docker Engine 29.7.2)

The project zip was copied to a VirtualBox VM and run with no changes:

```bash
docker compose up --build -d
python3 scripts/smoke_test.py --url http://localhost:8080 --token relay-demo-token --world http://localhost:9210
```

- **Build and start** (`docker/01_compose_up.txt`): all three images built in about 50 s and `postgres:16-alpine` was pulled. `relay-postgres-1`, `relay-mock-world-1` and `relay-api-1` reported **healthy**, and `relay-worker-1` was **Up**. The API started only after Postgres and the mock world were healthy, and the worker only after the API, as configured with `depends_on: service_healthy`. Ports are published on `127.0.0.1` only.
- **Official smoke test** (`docker/03_smoke_test.txt`): **28 passed, 0 warnings, 0 failed**. The engine ran against containerised PostgreSQL, and the seed URLs (`http://localhost:9210/...`) were rewritten to `http://mock-world:9210`.
- **Crash with automatic restart** (`docker/02_crash_auto_restart.txt`):
  1. Triggered `wf_slow_fulfillment` (`pay_201`).
  2. Once the confirmation email was in the ledger, `docker compose exec worker python tools/crash_worker.py` sent SIGKILL to the worker process (pid 7; tini is PID 1 because of `init: true`).
  3. Docker restarted the container with no manual step: `RestartCount` went from 0 to 1 and the worker showed "Up 4 seconds".
  4. The restarted worker resumed the run from the durable delay.
  5. The official `duplication_check.py` reported **PASS: every side effect executed exactly once** (3 executed: 2 emails and 1 shipment, 0 duplicates).

Reaching the console from the Windows host through the VM: `ssh -L 8080:127.0.0.1:8080 -L 9210:127.0.0.1:9210 <user>@<vm-ip>`, then http://localhost:8080/console.

**VM setup notes** (environment, not Relay issues):
- The VM's NAT DNS (`10.0.2.2`) didn't resolve names. It was fixed with `nmcli con mod enp0s3 ipv4.dns "8.8.8.8 1.1.1.1" ipv4.ignore-auto-dns yes`.
- `unzip` warns that a Windows-built zip uses backslashes, but it extracts correctly. Run `cd` as a separate command, because unzip's warning exit code stops an `&&` chain.
