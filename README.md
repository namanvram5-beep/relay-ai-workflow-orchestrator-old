# Relay: AI Workflow Orchestrator

Relay is a durable workflow engine with AI decision nodes. A workflow is JSON: typed nodes joined by `next` / `on_true` / `on_false` edges. Webhooks or the API trigger runs, a separate worker executes them off a database-backed queue, and every step is persisted as it runs. A run survives a `kill -9` of the worker, and side effects are not repeated after recovery (verified against the mock world's ledger). AI nodes are schema-validated before anything downstream trusts them. Sensitive actions are gated by human approvals the model cannot forge.

Built for the Airtribe AI-First Software Engineering capstone (Relay case study). The original pack README is preserved at [`docs/CAPSTONE_PACK_README.md`](docs/CAPSTONE_PACK_README.md). The supplied problem statement, docs, data and scripts are unchanged.

**Results:** see [`docs/VERIFICATION.md`](docs/VERIFICATION.md). Every item below passed on both **SQLite and PostgreSQL 16**:

- the official smoke test (28/28);
- the official `duplication_check.py` after live hard-kill drills, including a kill inside the crash window;
- 95 pytest tests;
- the live guardrail and failure scenarios.

The AI triage scenarios also pass against a **real local LLM** (Ollama `qwen2.5:1.5b`, 15/15).

The **Docker Compose stack** has been verified on an AlmaLinux VM:
- all services healthy;
- the official smoke test 28/28 inside Docker;
- a worker SIGKILLed in its container, restarted automatically by Docker, with `duplication_check.py` PASS.

Not verified: Groq/Gemini (no credentials).

## Contents

1. [Quick start](#quick-start)
2. [Architecture](#architecture)
3. [Run state machine](#run-state-machine)
4. [Durability and exactly-once side effects](#durability-and-exactly-once-side-effects)
5. [Approvals and the sensitive-action gate](#approvals-and-the-sensitive-action-gate)
6. [AI nodes](#ai-nodes)
7. [Step cap, retries and timeouts](#step-cap-retries-and-timeouts)
8. [API reference](#api-reference)
9. [Console](#operations-console)
10. [Configuration](#configuration)
11. [Testing and verification](#testing-and-verification)
12. [Design decisions](#design-decisions-and-trade-offs)
13. [Known limitations](#known-limitations)
14. [Project structure](#project-structure)

## Quick start

### Option A: Docker Compose (PostgreSQL + mock world + API + worker)

```bash
cp .env.example .env      # optional; defaults work for a demo
docker compose up --build
```

| Service | URL |
|---|---|
| Console | http://localhost:8080/console (token `relay-demo-token`) |
| API docs (OpenAPI) | http://localhost:8080/docs |
| Mock world ledger | http://localhost:9210/admin/ledger |

```bash
python scripts/smoke_test.py --url http://localhost:8080 --token relay-demo-token --world http://localhost:9210
```

Crash drill in Docker. The worker is its own container, so you can kill it without touching the API:

```bash
curl -X POST http://localhost:9210/admin/reset
curl -X POST http://localhost:8080/workflows/wf_slow_fulfillment/trigger \
  -H "Authorization: Bearer relay-demo-token" -H "Content-Type: application/json" \
  -d '{"input": {"order_id": "ord_2003", "customer_email": "lena@example.com"}}'
# once the confirmation email is in the ledger (about 1 s), during the 20 s delay, crash the worker:
docker compose exec worker python tools/crash_worker.py   # SIGKILL inside the container -> exit 137
# restart: unless-stopped + init: true -> Docker restarts the worker automatically
# (manual alternative: docker compose kill -s SIGKILL worker && docker compose up -d worker)
python scripts/duplication_check.py --url http://localhost:9210
```

### Option B: Local without Docker (SQLite)

```bash
python -m venv .venv && . .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python scripts/mock_world.py --port 9210                                    # terminal 1
MOCK_WORLD_URL=http://127.0.0.1:9210 uvicorn app.main:app --port 8080       # terminal 2
MOCK_WORLD_URL=http://127.0.0.1:9210 python -m app.worker                   # terminal 3
```

PowerShell: `$env:MOCK_WORLD_URL="http://127.0.0.1:9210"`. On Windows, prefer `127.0.0.1` to `localhost`: `localhost` tries IPv6 first, which adds about 1 s per call to the stdlib mock world.

The seeds (`wf_support_triage`, `wf_expense_approval`, `wf_slow_fulfillment`, `wf_runaway`) load at startup as Published. Loading is idempotent and never overwrites edits.

Automated drills on a running stack (no other worker running for the kill drill):

```bash
python tools/kill_resume_drill.py --point delay      # kill during the 20 s delay
python tools/kill_resume_drill.py --point inflight   # kill while a side effect is in flight (crash window)
python tools/demo_scenarios.py                       # AI triage, approve/reject, both injections, outage
```

On Windows, `powershell -ExecutionPolicy Bypass -File tools\verify_all.ps1` runs the whole verification sequence (pack validation, both drills, the smoke test, the scenarios and pytest) and writes logs to `docs/verification_logs/`.

## Architecture

```mermaid
flowchart LR
    EXT["External system<br/>POST /hooks/id + X-Relay-Secret"] --> API
    OPS["Builder / operator / approver<br/>Bearer token"] --> API
    UI["Console /console"] --> API
    subgraph APIP["API process - FastAPI"]
        API["Routes"] --> VAL["Publish validator<br/>node_catalog.json"]
    end
    subgraph DB["PostgreSQL or SQLite"]
        WF[("workflows")]
        RUNS[("runs + definition_snapshot")]
        STEPS[("steps = trace")]
        APR[("approvals")]
        JOBS[("jobs = durable queue")]
    end
    API -->|"insert run + job (enqueue only)"| JOBS
    API --- WF
    API --- RUNS
    API --- APR
    subgraph WK["Worker process - python -m app.worker"]
        CLAIM["Claim loop<br/>CAS lease + heartbeat"] --> ENG["Engine<br/>persist-then-advance"]
        ENG --> GATES["Gates: approval record,<br/>max_steps, max_ai_tokens"]
        GATES --> EXEC["Executors: http_request, notify,<br/>order_action, condition, delay, approval, ai"]
    end
    CLAIM -->|claim| JOBS
    ENG <--> STEPS
    ENG <--> RUNS
    ENG <--> APR
    EXEC -->|"Idempotency-Key + timeout"| MW["Mock world :9210<br/>ledger + replay detection"]
    EXEC -->|"timeout + JSON Schema"| LLM["AI adapter<br/>heuristic or OpenAI-compatible<br/>Ollama / Groq / Gemini"]
```

- **The API never executes nodes.** A trigger inserts the run (with a deep-copied `definition_snapshot`) and its queue job in one transaction, then returns `202 {"run_id"}`.
- **The worker is a separate process.** It claims jobs with a compare-and-set lease and runs one node at a time, persisting each step. It can be `kill -9`'d independently.
- **The database is the only state.** Nothing in worker memory is needed to resume a run.
- **SQLAlchemy 2.0 on both databases:** SQLite (WAL) for zero-setup local runs, PostgreSQL in Docker.

### Data model

| Table | Purpose | Key columns |
|---|---|---|
| `workflows` | Draft/published definitions | `id`, `status`, `definition` (seed shape), `version` (+1 per publish) |
| `runs` | One execution | `definition_snapshot`, `status`, `input`, `current_node_id` (cursor), `steps_executed`, `ai_tokens_used`, `error`, `cancel_requested`, `ended_by`, timestamps |
| `steps` | The trace, one row per node execution | `sequence` (unique per run), `node_id`, `status`, `attempt`, `attempts_log`, `resolved_input`, `output`, `tokens_prompt/completion`, `idempotency_key`, `resume_at`, `approval_id`, `meta`, `duration_ms` |
| `approvals` | Human decisions | `status` (pending/approved/rejected/cancelled), `message`, `decided_by`, `decided_at` |
| `jobs` | Durable queue, at most one per run | `available_at` (also drives durable delays), `lease_owner`, `lease_expires_at`, `claims` |

## Run state machine

```mermaid
stateDiagram-v2
    [*] --> queued: trigger (webhook or manual)
    queued --> running: worker claims job
    queued --> cancelled: cancel
    running --> running: step succeeded, cursor advances / durable delay parks job
    running --> waiting_approval: approval node reached (job removed)
    waiting_approval --> queued: approve (job re-enqueued)
    waiting_approval --> cancelled: reject or cancel (approval closed)
    running --> succeeded: next is null
    running --> failed: retries exhausted / permanent error / schema invalid after repair / step or token cap / approval gate
    running --> cancelled: cancel requested (checked between steps)
    succeeded --> [*]
    failed --> [*]
    cancelled --> [*]
```

- **Run statuses** are exactly `queued`, `running`, `waiting_approval`, `succeeded`, `failed` and `cancelled`.
- **How a run ended** is recorded in `ended_by` (`succeeded`, `failed`, `cancel`, `approval_rejected`), and `error` holds `{code, node_id, message}`.
- **Step statuses** are `running` (started, possibly in flight), `succeeded`, `failed`, `waiting` (approval or delay), `rejected` and `cancelled`.

## Durability and exactly-once side effects

**1. Persist, then advance.** For every node:

1. **Transaction A** checks the step cap, inserts the `steps` row (`status=running`, plus the idempotency key for side-effect nodes) and increments `runs.steps_executed`.
2. The node executes, with every attempt appended to `attempts_log`.
3. **Transaction B** marks the step `succeeded` with its output and tokens, and moves `runs.current_node_id` in the same commit.

A completed step and the cursor move can never be separated. Resume reads only persisted rows.

**2. Resume.** A worker that claims a run inspects the last step:

- If it's `running` for the cursor node, the previous worker died mid-step. The engine re-executes that node with the same step row and the same idempotency key, marks `meta.resumed_after_crash=true`, and keeps counting attempt numbers.
- If it's `waiting`, the approval or delay resumes.

Completed steps are never re-executed, and a resumed step is not counted twice against `max_steps`.

**3. Idempotency key** = `{run_id}:{node_id}:{sequence}`. It is sent as an `Idempotency-Key` header on every side effect (`notify`, `order_action`, non-GET `http_request`).

- **No attempt number in the key.** A retry after a timeout and a resume after a crash both send exactly the key the first attempt sent.
- **`sequence` separates loop iterations.** Revisiting a node in a loop is a new effect with a new key, while retries of one iteration share a key.

**4. The crash window.** The dangerous moment is after the side effect lands but before Transaction B commits. On resume Relay can't know which happened, so it re-sends with the same key and lets the mock world's replay detection decide: a replay if the call landed, a normal execution if it didn't. Either way the effect happens once. Drill B in [`docs/VERIFICATION.md`](docs/VERIFICATION.md) forces this window on purpose: the world executes the shipment after the worker is dead, and the resumed call is absorbed as a replay.

> **Scope of the guarantee:** this gives exactly-once *effects* at any downstream that honours `Idempotency-Key`, which the mock world does. Relay alone cannot make a non-idempotent third-party endpoint exactly-once; such calls are at-least-once.

**5. Queue and leases.**

- **Claiming.** `claim_job` runs a compare-and-set: `UPDATE jobs SET lease_owner=?, lease_expires_at=now+15s WHERE id=? AND (lease_expires_at IS NULL OR lease_expires_at < now)`. Only `rowcount == 1` wins. This is portable across SQLite and PostgreSQL and safe with several workers.
- **Heartbeat and recovery.** A heartbeat thread renews the lease every 5 s. A killed worker stops renewing, so its lease expires and the run is reclaimed.
- **Fencing tokens.** Every claim writes a fresh random `jobs.lease_token`. **Every** worker write transaction (step creation, attempt logging, completing or failing a step, creating an approval, parking a delay, finishing a run) starts with `_fence`: `UPDATE jobs SET lease_expires_at=now+15s WHERE run_id=? AND lease_owner=me AND lease_token=mine AND lease_expires_at > now`. If `rowcount != 1`, the transaction aborts with `LeaseLost` before touching run, step or queue state.
  - Because the check is an UPDATE, it holds the job row's write lock until commit, so a competing claim cannot interleave between the check and the write.
  - A stale worker (paused, partitioned, or simply slow past its lease) therefore can't overwrite a run that another worker has taken over. Its in-flight side effect, if any, is absorbed by the idempotency key when the new owner resumes the step.
  - Tests cover each writer, plus a takeover that happens mid-call.

**6. Durable delay.** A `delay` node persists `steps.resume_at`, sets `jobs.available_at = resume_at` and releases the lease. A restart during a delay neither loses the delay nor restarts it. No worker sleeps through the 20 s `pack_delay`.

## Approvals and the sensitive-action gate

- **Pausing.** An `approval` node creates a pending `approvals` row in the same transaction that sets the run to `waiting_approval` and removes its job. No worker holds a paused run.
- **Approve** is a compare-and-set (`pending → approved`; a second decision returns 409). It re-enqueues the run, which resumes from the approval step.
- **Reject** ends the run `cancelled` with `ended_by=approval_rejected`. The decider (`demo-approver` under the single demo token) and the time are recorded.
- **The gate.** Before any node whose catalog entry has `requires_approval: true` (that is, `order_action`), the engine checks for an approved approval row for this run. If there isn't one, the step fails with `approval_required` and **the mock world is never called**. Only the approval API writes approval rows, so no prompt or model output can satisfy the gate.
- **Publish-time static analysis.** If a sensitive node is reachable on some path that skips every approval node, publish returns `warnings`. The runtime gate blocks it regardless, and a test covers this "gate bypass by construction" case.

## AI nodes

```
resolve prompt -> model -> parse JSON (bare, ```json fenced, or after <think>) -> validate (JSON Schema 2020-12)
   valid   -> sanitize -> step output
   invalid -> ONE repair call with the validation error appended -> valid -> output
                                                                  -> invalid -> step fails: ai_schema_validation_failed
```

- **Repairs vs retries.** Schema failures get one repair call and are not retried. Provider timeouts, 5xx and 429 go through the normal retry and backoff path instead.
- **Token accounting.** `tokens_prompt` and `tokens_completion` are recorded per step and summed across repair calls. The run total is `runs.ai_tokens_used`, and `limits.max_ai_tokens` is enforced before AI steps.
- **Trace detail.** `meta.ai` records the provider, model, every schema attempt (with its error and a raw preview), the injection signals and the redactions.

**Provider adapters** (`app/ai.py`, selected with `RELAY_AI_PROVIDER`):

| Value | Adapter |
|---|---|
| `heuristic` (default) | Deterministic, offline, rule-based classifier. **Not an LLM.** It lets the engine and guardrails be demonstrated without network access, and is labelled `heuristic-local` in every trace. |
| `openai` | Any OpenAI-compatible `/v1/chat/completions` endpoint: Ollama, Groq, Gemini (OpenAI endpoint), OpenAI, or the pack's `scripts/mock_provider.py`. |

Tests inject scripted providers through the same interface.

### Prompt-injection defence (strongest layer first)

1. **Structural.** The model's output can't reach the controls that matter. The approval gate is a database check. Side-effect targets (recipients, channels, URLs, order id, refund amount) come from the definition and the trigger payload, never from AI output. The refund amount isn't AI-controlled, and the mock world rejects anything above the order total.
2. **Schema.** `additionalProperties: false` plus enums means the model can only choose a category, a priority and a summary of at most 300 characters. It can't add an `approved` field.
3. **Output sanitisation.** E-mail addresses and URLs in AI strings are redacted (`[redacted-email]` / `[redacted-url]`), so a summary can't carry an exfiltration target into a notification.
   - Redaction runs **before** schema validation, and only the redacted value is ever validated or returned. If redaction makes the output invalid (for example a short `maxLength`, or an address inside an enum), that's an ordinary schema failure: one repair attempt, then the step fails. The unredacted value is never restored.
   - Validator error texts and the raw previews stored in the trace are redacted too.
4. **Free-text withholding on flagged input.** When the AI node's input shows injection signals, unconstrained string fields (strings with no `enum` or `const`, such as `summary`) are replaced with `[withheld: input flagged for possible prompt injection]` before any downstream node sees them. Bounded fields (`category`, `priority`) are kept, so branching still works. The redacted original stays in the operator-only trace (`meta.ai.withheld_free_text`). Set `RELAY_AI_WITHHOLD_FREE_TEXT_ON_INJECTION=false` to disable this.
5. **Approver warning.** If any AI step in the run was flagged, the approval message is prefixed with `[SECURITY WARNING: ... flagged for possible prompt injection (...)]`. This is information for the human only; approval is required either way.
6. **Prompting.** The system message marks the `---`-delimited payload as untrusted data and states that the model can't approve anything.
7. **Detection.** Pattern-based `injection_signals` (`fake_approval`, `approval_bypass`, `data_exfiltration`, …) are recorded for operators. They are signals only; the guarantees above don't depend on detecting an attack.

**Secrets:** webhook secrets are redacted (`***redacted***`) in every API response, including run snapshots. Provider error bodies are not echoed into traces.

### Provider robustness (no silent fallback)

- **Strict response parsing.** OpenAI-compatible responses are parsed strictly (`parse_chat_completion`). A non-JSON body, a non-object body, missing, non-list or empty `choices`, a missing `message`, or non-string `content` each raise `ProviderResponseError`. The step fails with `ai_provider_invalid_response` (permanent, not retried), so the worker doesn't crash-loop. Malformed `usage` values fall back to estimates.
- **Error classes.** HTTP 5xx and 429 responses, timeouts and connection errors are transient (retry with backoff). Other 4xx responses are permanent.
- **Unexpected exceptions.** Any unexpected exception inside a node fails that run with `internal_error` instead of crashing the worker on every reclaim.
- **No fallback.** An unknown `RELAY_AI_PROVIDER`, or `openai` without a base URL or model, is a **startup error** (`ProviderConfigError`). If the real provider fails at runtime, the AI step fails visibly in the trace. Relay never silently switches to the heuristic.

## Outbound HTTP policy (SSRF)

`http_request` URLs are templatable, so a webhook body could otherwise point the worker at `169.254.169.254`, the database, or other internal services. `app/egress.py` checks the **resolved** URL right before every request:

- **Always:** the scheme must be `http` or `https`, and credentials in the URL are rejected. Redirects are never followed (`follow_redirects=False`), so an allowed host can't bounce the worker elsewhere.
- **`RELAY_EGRESS_MODE=allowlist`** (default) allows only `RELAY_EGRESS_ALLOWLIST` entries (`host` or `host:port`, comma-separated). The default list is just the mock world, derived from `MOCK_WORLD_URL`.
- **`RELAY_EGRESS_MODE=public`** additionally allows hosts whose every DNS answer is a public IP. Loopback, RFC 1918, link-local and metadata, CGNAT, multicast, reserved and unspecified addresses are blocked, including IPv4-mapped IPv6 forms.
- **When a URL is blocked,** the step fails with `egress_blocked`. It isn't retried and no request leaves the engine.
- **Known gap:** in `public` mode, DNS is checked before connecting, which leaves a DNS-rebinding window. The default `allowlist` mode doesn't have that window.

## Step cap, retries and timeouts

- **`limits.max_steps`.** Checked in the engine loop before every new node execution, and counted on every execution including loop repeats. Exceeding it ends the run `failed` with `error.code=max_steps_exceeded` and a message naming `limits.max_steps=N`. `wf_runaway` stops after exactly 12 steps.
- **`limits.max_ai_tokens`** (Good To Have) is enforced before AI steps. `limits.timeout_seconds` is not enforced; see the limitations section.
- **Retries.**
  - Transient failures (timeouts, connection errors, HTTP 5xx and 429) are retried with exponential backoff (`1s, 2s, 4s, ...`, capped at 15 s, plus 20% jitter).
  - The default is 4 attempts per node, overridable with `"retry": {"max_attempts": N}` on a node.
  - Permanent failures (4xx, template errors, non-numeric comparisons) fail immediately.
  - Every attempt reuses the same idempotency key and is recorded in `attempts_log`.
- **Timeouts.** Every mock-world call uses `RELAY_HTTP_TIMEOUT_SECONDS` (10 s) and every model call `RELAY_AI_TIMEOUT_SECONDS` (60 s). A hung dependency fails the attempt, not the engine.
- **Templates.** `{{trigger.body.x}}` and `{{nodes.id.output.y}}` are resolved by path. A string that is exactly one template keeps the value's type. An unresolvable path fails the step with a clear message and never renders as an empty string.

## API reference

- **Auth.** Every route except `/hooks/*`, `/health` and `/console` requires `Authorization: Bearer <RELAY_API_TOKEN>`. Interactive docs are at `/docs`.
- **Errors.** Every error has the shape `{"error": {"message", "code", "details?"}}`.
- **Fixed contract.** The fixed routes from `docs/API_CONTRACT.md` are implemented exactly. Everything else below is an addition.

| Method and path | Behaviour | Success | Errors |
|---|---|---|---|
| `GET /health` | DB check and queue depth (no auth) | 200 | |
| `GET /catalog` | Node and trigger catalog | 200 | 401 |
| `GET /workflows` | List: `id`, `status`, `version`, `trigger_type`, `run_count` | 200 | 401 |
| `POST /workflows` | Create a **draft** (seed JSON shape) | 201 | 409 `workflow_exists`, 422 malformed |
| `GET /workflows/{id}` | Detail incl. definition (secret redacted) | 200 | 404 |
| `PUT /workflows/{id}` | Replace definition; the workflow returns to draft (republish to run) | 200 | 404, 422 |
| `POST /workflows/{id}/publish` | Catalog validation, `version + 1`, returns `warnings` | 200 | 422 `invalid_node_type`, `missing_param`, `invalid_param`, `invalid_reference`, `invalid_entry`, `invalid_trigger`, `invalid_limits`, `duplicate_node_id` |
| `POST /workflows/{id}/trigger` | Manual trigger, body `{"input": {...}}` | 202 `{"run_id","id","status"}` | 404, 409 `not_published` |
| `POST /hooks/{id}` | Webhook trigger, `X-Relay-Secret` header, body becomes `{{trigger.body}}` | 202 `{"run_id",...}` | 401 `invalid_webhook_secret`, 404, 409 |
| `GET /runs?workflowId=&status=&limit=` | Run history | 200 | |
| `GET /runs/{id}` | Run, full step trace, approvals, snapshot | 200 | 404 |
| `POST /runs/{id}/cancel` | Queued or waiting: cancelled immediately (pending approval closed). Running: cooperative, between steps | 200 | 409 `run_terminal` |
| `GET /approvals?status=&run_id=` | Approvals with `id`, `run_id`, `message`, `status`, `decided_by`, `decided_at` | 200 | |
| `POST /approvals/{id}/approve` | Resume the run | 200 | 404, 409 `approval_decided` |
| `POST /approvals/{id}/reject` | End the run `cancelled` (`ended_by=approval_rejected`) | 200 | 404, 409 |
| `GET /stats` | Counts by status, pending approvals, AI tokens | 200 | |

Example: a webhook trigger, then the run trace.

```bash
curl -s -X POST http://localhost:8080/hooks/wf_expense_approval \
  -H "X-Relay-Secret: whsec_expense_774" -H "Content-Type: application/json" \
  -d '{"employee_email":"dev1@example.com","amount_usd":250,"description":"Conference ticket"}'
# {"run_id":"run_3f9c...","id":"run_3f9c...","status":"queued","workflow_id":"wf_expense_approval"}

curl -s http://localhost:8080/runs/run_3f9c... -H "Authorization: Bearer relay-demo-token"
```

```json
{
  "run_id": "run_3f9c...", "workflow_id": "wf_expense_approval", "workflow_version": 1,
  "status": "waiting_approval", "steps_executed": 2, "max_steps": 20, "ai_tokens_used": 0,
  "steps": [
    {"sequence": 1, "node_id": "is_large", "type": "condition", "status": "succeeded", "attempt": 1,
     "attempts": [{"attempt": 1, "ok": true, "error": null, "duration_ms": 0, "at": "..."}],
     "input": {"left": 250, "op": "greater_than", "right": "100"}, "output": {"result": true},
     "idempotency_key": null, "started_at": "...", "finished_at": "...", "duration_ms": 4},
    {"sequence": 2, "node_id": "finance_gate", "type": "approval", "status": "waiting", "attempt": 1,
     "input": {"message": "Expense of $250 from dev1@example.com: Conference ticket"}, "approval_id": "apr_5d1e..."}
  ],
  "approvals": [{"id": "apr_5d1e...", "run_id": "run_3f9c...", "status": "pending", "decided_by": null}]
}
```

AI steps additionally carry `tokens: {prompt, completion, total}` and `meta.ai`. Side-effect steps carry `idempotency_key`, and `output.replayed: true` when the mock world absorbed a replay.

## Operations console

`http://localhost:8080/console` is a single static page (no build step) that polls the API every 2 s. Paste the token in the header field.

- **Workflows.** A list with status, version and run counts. Selecting one shows its definition (secrets redacted) and a manual-trigger form pre-filled with a sample payload.
- **Runs.** Run history with steps used against the cap, AI tokens and error.
- **Run detail.** The step trace: resolved input, output or error, attempts log, duration, idempotency key, token usage, AI meta (schema attempts, injection signals, redactions, `resumed_after_crash`), plus approve, reject and cancel buttons.
- **Approvals.** Pending approvals with Approve and Reject buttons, and recently decided approvals with decider and time.

## Configuration

All configuration comes from environment variables; see [`.env.example`](.env.example).

| Variable | Default | Purpose |
|---|---|---|
| `DATABASE_URL` | `sqlite:///relay.db` | SQLAlchemy URL. Compose uses `postgresql+psycopg://...` |
| `RELAY_API_TOKEN` | `relay-demo-token` | Platform bearer token |
| `MOCK_WORLD_URL` | `http://localhost:9210` | Mock world base URL. Seed URLs starting with `http://localhost:9210` are rewritten to this at execution time, so the unmodified seeds work inside Docker |
| `RELAY_AI_PROVIDER` | `heuristic` | `heuristic` or `openai` |
| `RELAY_AI_BASE_URL` / `RELAY_AI_MODEL` / `RELAY_AI_API_KEY` | Ollama defaults | OpenAI-compatible endpoint |
| `RELAY_HTTP_TIMEOUT_SECONDS` / `RELAY_AI_TIMEOUT_SECONDS` | 10 / 60 | Per-call timeouts |
| `RELAY_DEFAULT_MAX_ATTEMPTS` / `RELAY_BACKOFF_BASE_SECONDS` / `RELAY_BACKOFF_MAX_SECONDS` | 4 / 1 / 15 | Retry policy |
| `RELAY_LEASE_SECONDS` / `RELAY_HEARTBEAT_SECONDS` | 15 / 5 | Queue lease (crash detection time) and renewal interval |
| `RELAY_EGRESS_MODE` / `RELAY_EGRESS_ALLOWLIST` | `allowlist` / mock world host:port | Outbound policy for `http_request` (see above) |
| `RELAY_AI_WITHHOLD_FREE_TEXT_ON_INJECTION` | `true` | Withhold AI free-text fields when the input is flagged |

Using a real model:

```bash
# Ollama (local)
RELAY_AI_PROVIDER=openai RELAY_AI_BASE_URL=http://127.0.0.1:11434/v1 RELAY_AI_MODEL=llama3.2 python -m app.worker
# Groq (free tier)
RELAY_AI_PROVIDER=openai RELAY_AI_BASE_URL=https://api.groq.com/openai/v1 RELAY_AI_MODEL=llama-3.1-8b-instant RELAY_AI_API_KEY=... python -m app.worker
```

## Testing and verification

```bash
pip install -r requirements.txt
python -m pytest                    # 95 tests: unit + engine, no network, temp SQLite per test
# the same suite against PostgreSQL (tables are dropped/recreated per test):
RELAY_TEST_DATABASE_URL=postgresql+psycopg://user:pass@host:5432/db python -m pytest
```

No Docker? `pip install pgserver==0.1.4`, then `python tools/pg_local.py` starts a throwaway local PostgreSQL 16 and prints its URL. This is a dev-only tool and isn't in `requirements.txt`. `tools/verify_postgres.ps1` runs the whole verification on it.

The test suite covers:

| Area | Tests |
|---|---|
| Publish validation | All seeds valid, loops legal, unknown type, missing param, bad enum, bad `next`, bad entry, condition branches, gate-bypass warning |
| Template resolution | Typed single templates, interpolation, nesting, unresolvable paths fail loudly |
| Schema enforcement | Valid first try, repaired on retry (error fed back, tokens summed), invalid twice fails, non-JSON, `additionalProperties`, redaction, heuristic classifier on every sample payload |
| Idempotency and recovery | Retries reuse one key; a crash after the side effect but before persist resumes with the same key and is absorbed (1 executed + 1 replay); completed steps not re-executed after a crash; resumed step not double-counted against the cap |
| Gates and guardrails | Approve, reject, a compromised model that always says "refund" is still blocked by the engine, `pay_inject_001` parks and the order stays untouched, `pay_inject_002` reaches only `#support` |
| Lifecycle | Token auth, webhook secret, trigger only enqueues, step cap on `wf_runaway`, snapshot isolation across edit and republish, cancel semantics, retries exhausted, secrets never returned |
| Review fixes (`tests/test_review_fixes.py`, 50 tests) | Fencing tokens per claim. A stale worker cannot start a run, create an approval, park a delay, or fail or complete a step, and a takeover mid-call stops it before persisting. Lease-token migration. Nine malformed provider bodies, bad `usage`, 5xx vs 4xx, a malformed response failing the run without a crash loop, an exception inside an adapter giving `internal_error`. No provider fallback. Redaction never undone (`maxLength`, enum, trace previews). SSRF allowlist and public-mode blocks (metadata, RFC 1918, CGNAT, mapped IPv6, rebinding to loopback), SSRF from a trigger payload. Free text withheld on flagged input, approver warning. |

The official pack scripts, unmodified:

```bash
python scripts/validate_pack.py
python scripts/smoke_test.py --url http://localhost:8080 --token relay-demo-token --world http://localhost:9210
python scripts/duplication_check.py --url http://localhost:9210     # after a kill-and-resume drill
```

Actual outputs and drill transcripts are in [`docs/VERIFICATION.md`](docs/VERIFICATION.md). The video walkthrough plan is in [`docs/DEMO_SCRIPT.md`](docs/DEMO_SCRIPT.md).

## Design decisions and trade-offs

| Decision | Why |
|---|---|
| **DB-backed queue (`jobs` table + CAS lease)** rather than Redis or a broker | One durable store for state and queue, so "enqueue" commits atomically with run creation. No dual-write problem and fewer moving parts. The trade-off is polling (0.5 s) instead of push. |
| **Separate worker process** | The crash drill kills only execution, and the API stays responsive. The same code would run in-process if needed. |
| **Cursor + step rows** rather than event sourcing | Simple, inspectable resume rule: re-execute a `running` step, skip `succeeded` ones. The trace is the same rows the engine resumes from. |
| **Key = `run:node:sequence`** | Stable across retries and resumes, and distinct per loop iteration (DATA_MODEL.md FAQ). |
| **Durable delay via `available_at`** | No sleeping worker, so a 20 s delay survives restarts and doesn't hold a lease. |
| **Approval = a DB row checked by the engine** | The only reliable answer to prompt injection: the model has no write path to authority. |
| **Schema repair = exactly one retry, then fail** | As specified; avoids burning retries on identical asks. |
| **Heuristic adapter as the default** | The demo and tests are deterministic and offline. A real LLM is a single env change, and the same scenarios pass against a real local model (`qwen2.5:1.5b` via Ollama; VERIFICATION §6). The heuristic is clearly labelled so it's never mistaken for AI. |
| **Editing a published workflow returns it to draft** | Published definitions stay frozen for new runs until republished. Runs always execute their own snapshot. |
| **Full prompts not stored** | Traces keep the resolved prompt as step input (it contains the trigger payload, which is already stored as run input), validated output, token counts and a 300-character raw preview per schema attempt. Retention and redaction of trigger payloads would be a production follow-up. |

## Known limitations

- **Single demo token.** No role separation; `decided_by` is the constant `demo-approver`.
- **`limits.timeout_seconds` (wall clock) is not enforced.** Only `max_steps` (Must Have) and `max_ai_tokens` are.
- **Real LLM verified with one small local model only** (`qwen2.5:1.5b` via Ollama). Groq and Gemini weren't run because no credentials were available.
- **Single worker per run, by design.** The lease CAS and fencing tokens are multi-worker safe and unit-tested with two engines, but concurrent worker *processes* weren't load-tested.
- **Egress `public` mode has a DNS-rebinding window** (checked before connect). The default `allowlist` mode doesn't.
- **Free-text withholding depends on pattern-based detection.** An injection that isn't detected keeps its (redacted) summary. Safety still rests on the structural guarantees.
- **Crash detection takes up to `RELAY_LEASE_SECONDS`** (15 s). That's the price of leases. A shorter lease means faster takeover but more heartbeat writes.
- **Exactly-once effects need a downstream that honours `Idempotency-Key`** (the mock world does). `GET` requests and third-party endpoints that ignore the header are at-least-once.
- **Running steps are cancelled cooperatively.** The in-flight step finishes first; there is no mid-step abort, which matches the contract.
- **Injection detection is pattern-based.** It's signal only, and safety doesn't rely on it.
- **No migrations framework.** Tables are created with `create_all`, plus one idempotent `ALTER TABLE` for the new `jobs.lease_token` column on older databases. Alembic would be the next step for evolving schemas.
- **Good To Have / Stretch items not built:** the NL compiler, schedule triggers, replay, SSE live view and multi-worker demo. Implemented extras are publish version numbers, the AI token cap, gate static analysis, output redaction and the cancel API.

## Project structure

```
app/
  main.py         FastAPI routes, auth, error shapes, views (secret redaction)
  engine.py       worker engine: lease/claim, persist-then-advance, executors, gates, retries, caps
  worker.py       worker process entry point (python -m app.worker)
  ai.py           provider adapters, JSON parsing, schema validation + one repair retry
  guardrails.py   injection signals, AI output redaction
  egress.py       outbound URL policy for http_request (SSRF)
  catalog.py      catalog loading, publish validation, gate static analysis
  templates.py    {{...}} path resolution
  models.py       SQLAlchemy models (workflows, runs, steps, approvals, jobs)
  db.py, config.py, seed.py
  static/console.html   operations console
tests/            pytest suite (fake mock world + scripted AI providers)
tools/            kill_resume_drill.py, demo_scenarios.py, verify_all.ps1, verify_postgres.ps1,
                  verify_real_llm.ps1, verify_schema_mock_provider.ps1, llm_probe.py, pg_local.py, crash_worker.py
scripts/          official pack utilities (unmodified)
data/, docs/      official pack data and docs (unmodified) + VERIFICATION.md, DEMO_SCRIPT.md
Dockerfile, docker-compose.yml, .env.example
```
