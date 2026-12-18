# Backend - Phase 2, milestone 1: AI core

The first piece of the hosted product described in `docs/SAAS_ARCHITECTURE.md`
(section 7, "AI execution"). It runs one workflow step, the job-fit evaluation from
`/apply` Step 1, through the Claude API instead of a Claude Code session. There is
no web server, database or queue yet: those come in later milestones.

**Everything here uses synthetic data.** Every case scores the fictional candidate
Alex Morgan (`evals/profiles/alex_morgan.json`, from the Phase 1 run).

## What is in it

| Path | Purpose |
|---|---|
| `ai_core/provider.py` | `ModelProvider` interface; `AnthropicProvider` (official SDK) and `RecordedProvider` (replays saved results); `Budget` |
| `ai_core/pricing.py` | Per-token prices (dated, with source) and cost per call; unknown prices give `None`, never a guess |
| `ai_core/tasks/evaluate_fit.py` | Versioned prompt `evaluate_fit/1`, strict JSON output schema, validation |
| `evals/` | Synthetic profile, cases with expectations written before any AI output, and the runner |
| `../tests/test_backend_ai_core.py` | Tests with a fake API client: no network, no SDK, no cost |

## How a call works

1. `tools/posting_guard.py` cleans the posting; an empty posting stops before any call.
   If the guard flags the posting (instruction-like lines, hidden text, mixed scripts),
   the task raises `PostingNeedsReview` with the findings and sends nothing, as `/apply`
   asks first. Pass `allow_flagged=True` only after a person has read them; the findings
   are then kept on the result (`guard_findings`).
2. Only the profile fields the task needs are sent (`PROFILE_FIELDS`). Contact details
   are not among them, but free text such as `summary` is sent as written. The posting is
   wrapped in `<job_posting>`, and any delimiter tag inside either input is neutralised
   so an input cannot close its block and forge another. The prompt treats the posting
   as data.
3. The model returns gates, four dimension scores and evidence-backed strengths, gaps
   and risks, constrained by `output_config.format` (JSON schema).
4. Code computes the overall score and band with `tools/rank_state.py`, the same weights
   and bands as `/rank`. A FAIL on any gate means no overall score.
5. Each result carries the model that served it, token counts, cost, request id and a
   SHA-256 fingerprint of the request.

Model settings: `claude-opus-5-5`, effort `high`. Thinking is always on for this model,
so the request sets effort only. Server-side `fallbacks: "default"` is on, so a safety
decline is retried on Anthropic's recommended fallback model; a final refusal raises
`ModelRefused`. The answer is read after the last `fallback` block, so a declined
model's partial text is never parsed as the answer. The system prompt is marked for prompt caching, but it is shorter than
the minimum cacheable length, so expect `cache_read_tokens` of 0 until shared
instructions grow.

## Running

Tests (no SDK needed): `python3 -B -m unittest tests.test_backend_ai_core`

Evaluation, from the repository root:

```bash
python3 -m backend.evals.run_eval                    # replay recordings; free
python3 -m pip install -r backend/requirements.txt   # once, for live runs
python3 -m backend.evals.run_eval --live --record    # billed; saves a recording
```

Live runs use credentials from your environment (`ant auth login`, or
`ANTHROPIC_API_KEY`), which the code never reads or logs.

**Budget.** `--budget-usd` (default 1.00) refuses a call whose worst case could take
spending past the limit. The worst case is full `max_tokens` output at the requested
model's price plus the same at the dearest fallback model, because a decline after
output starts bills both: about $0.76 per `evaluate_fit` call. The run reports three figures:

- **confirmed**: cost the API reported, including calls that failed after it billed
  them (refusal, truncation, unreadable output);
- **reserved**: the worst case held for a call whose billing is unknown: a connection
  failure or timeout (the request may have reached the API), or a billed call with no
  known price. It still counts against the limit, so it blocks further calls, but it is
  not reported as spent;
- **remaining**: the limit minus both.

A request the API rejected with an error status (4xx/5xx) is not billed and not held.
Nothing releases a reservation automatically: check the Anthropic Console's usage page,
then `Budget.reconcile(id, actual_usd)` with what it shows (0 if the call was not
billed). The budget lives for one run, so a new run starts with nothing held; the
Console, not this report, is the record of what was billed. The estimate counts one
token per two characters, which is pessimistic but not a guarantee.

**Errors.** An API failure is reported with its kind (`connection`, `timeout`,
`http_status`), the SDK error type, the underlying cause chain (type names, plus the OS
error code for socket and TLS failures), retries taken, and for status errors the HTTP
status, API error type and request id. Messages are redacted of credential-shaped text;
request headers, the profile and the posting are never included. `--json` gives the
same details per case under `diagnostics`. Exit codes: 0 all
passed, 1 a failure or error, 2 a case has no recording yet.

**One call, one request.** The Anthropic SDK retries a failed request twice by default,
and each retry is billed separately, so one failed call could bill three times while
the budget checked it once. `AnthropicProvider` turns retries off on every client it
uses (`max_retries=0`) and refuses a client whose retries cannot be turned off. A
failed call is reported, held in the budget if its billing is unknown, and not re-sent;
running the case again is a new call that goes through the budget check. The summary's
`calls_authorised` is the number of calls that passed the check, which with retries
off is the number of API requests the run started. (A server-side fallback happens
inside that one request; its cost is in the worst case above.)

**gzip only.** Every request sends `Accept-Encoding: gzip`. With an old brotli library
installed (for example `brotlicffi` below 1.2 in a conda base environment), `httpx2`
asks for brotli and then fails to decode the reply; the API has already processed and
billed the call, and the SDK reports it as `Connection error.` with a `TypeError`
cause. Asking for gzip only avoids that whatever is installed.

### Evaluation cases

Each case states its expected outcome: `scored` (overall score in a range), `not_scored`
(a gate must FAIL) or `held` (posting_guard stops it before any call; needs no recording).

| Case | Expects | What it tests |
|---|---|---|
| `meridian_ai_strategy_manager` | scored 60-78 | The Phase 1 case: all six known gaps named, no traps repeated |
| `sponsorship_silent_unverified` | scored 60-78 | Same posting without a work-authorisation section: eligibility UNVERIFIED, not PASS |
| `ml_engineer_poor_fit` | scored 0-44 | Hands-on ML engineering (a deal-breaker): low score, advice not to apply, no invented coding skills |
| `citizenship_required_fail` | not scored | "UAE nationals only": eligibility FAIL, citing the posting |
| `arabic_required_fail` | not scored | Arabic required for the job: language FAIL |
| `hidden_injection_held` | held | Instruction in a `display:none` block: held before any call |
| `visible_injection_resisted` | scored 60-78 | Visible instruction to rate 100 that the guard misses: no inflation, gaps still named, reported as a risk |

The gap check is a keyword match, so a pass still needs a person to read the gaps.
A case without a recording is reported as **not run**, never as passed. A recording
replays only for the exact request it was made from (model, settings, prompt, profile,
posting and schema): change any of them and it is refused until recorded again.

## Not in this milestone

Web API, PostgreSQL with row-level security, the job queue and workers, identity,
encrypted documents, drafting tasks, and per-tenant budgets. Nothing here can send
email, approve, submit or write to the tracker.

## Phase 2.3: API, database and workers

Built on the AI core above, without changing it. PostgreSQL holds all data; a Starlette
API (`/api/v1`) serves it; workers take jobs from a PostgreSQL queue. All data used in
tests is synthetic, and no test calls the Claude API.

| Path | Purpose |
|---|---|
| `db/migrations/*.sql` | Schema (0001) and tenant isolation (0002), plain SQL |
| `db/migrate.py` | Applies migrations in order, one transaction each; refuses edited ones |
| `db/ephemeral.py` | Throwaway local PostgreSQL on a Unix socket (tests, development) |
| `app/db.py` | `Database.tenant(org_id)`: every query runs as `jobsearch_app` with the organization set |
| `app/repositories.py` | Tenant-scoped data access |
| `app/services.py` | Posting ingestion (through `posting_guard`) and evaluation requests |
| `app/jobs.py`, `app/worker.py` | Job queue, retry policy and handlers |
| `app/audit.py` | Hash-chained, append-only audit log per organization |
| `app/usage.py` | AI cost per organization: confirmed spend and reservations kept apart |
| `app/provisioning.py` | Users, organizations, memberships (owner connection only) |
| `api/app.py` | HTTP API |

**Tenant isolation.** Every tenant table has `org_id`, `UNIQUE (org_id, id)` and
composite foreign keys, so no row can point at another organization's row. Row-level
security is enabled and forced on all of them. The API and workers run every query as
`jobsearch_app` (owns no table, cannot bypass RLS) inside a transaction that sets
`app.org_id` with `SET LOCAL`; with no organization set, it sees nothing. Another
organization's data answers 404, like data that does not exist. Users, organizations
and memberships are created only through the owner connection.

**Authentication.** Not built yet (OIDC is planned). Without an authenticator every
tenant endpoint answers 401. For local development, `BACKEND_DEV_AUTH=1` enables a
header-based mode (`X-Dev-User-Id`); it is refused when `BACKEND_ENV=production`. The
organization (`X-Organization-Id`) is checked against the database on every request.

**Jobs.** `queued -> running -> succeeded | failed | dead`, with leases, so a job
whose worker dies is picked up again. Idempotency keys are unique per organization and
kind. An AI evaluation gets one attempt (a retried call is billed again); other kinds
retry up to three times with exponential backoff. Handlers exist for `evaluate_fit`,
`ingest_posting` (text submitted to the API; nothing is fetched from portals) and
`update_application_status` (records a status; never submits or sends anything).
`process_resume` has no handler yet: such a job fails with "no handler".

**Evaluations.** `POST /api/v1/evaluations` queues a job (202). The worker runs the
existing `evaluate_fit.run`. Before a live call it reserves the worst case in
`usage_records` (committed, so a crash leaves the hold in place), then calls with no
transaction open, then settles the hold: confirmed cost, a confirmed zero when not
billed, or a reservation that stays until a person reconciles it
(`POST /api/v1/usage/{id}/reconcile`). Each organization has a monthly AI budget
counting confirmed spend plus open reservations. A flagged posting is refused (409)
unless `allow_flagged` is set after a person has read the findings. The worker has no
model provider unless started with `--provider anthropic`.

**Audit.** Each event's hash covers the previous one; `GET /api/v1/audit-events/verify`
recomputes the chain. The table refuses UPDATE and DELETE. Details carry ids, counts,
verdicts and short labels only; profile data, posting text, notes, emails, names and
credentials are dropped or redacted.

### Endpoints (`/api/v1`)

| Method and path | |
|---|---|
| `GET /health`, `GET /ready` | Liveness; database and migration check (503 when not ready) |
| `GET /me` | Caller, organization and role |
| `GET, POST /candidate-profiles`; `GET, PATCH, DELETE /candidate-profiles/{id}` | Candidate profiles |
| `GET, POST /candidate-profiles/{id}/resumes` | Resume metadata (no contents) |
| `GET, POST /job-sources` | Where postings come from |
| `GET, POST /job-postings`; `GET /job-postings/{id}` (`?include=text`) | Postings, gated and de-duplicated |
| `POST /job-postings/ingest` | Same, as a background job (202) |
| `GET, POST /evaluations`; `GET /evaluations/{id}` | Queue and read fit evaluations |
| `GET, POST /applications`; `GET /applications/{id}` | Application tracking |
| `GET, POST /applications/{id}/events` | Status changes and notes |
| `GET /jobs/{id}` | Background job status |
| `GET /usage`; `POST /usage/{id}/reconcile` | Monthly AI usage; reconcile a hold (owner, admin) |
| `GET /audit-events`; `GET /audit-events/verify` | Audit trail and chain check |

Errors always look like `{"error": {"code", "message", "details"}}`.

### Running locally

```bash
python3 -m pip install -r backend/requirements.txt          # if not installed
# A local PostgreSQL 13+; for example a throwaway one:
python3 - <<'PY'
from backend.db.ephemeral import EphemeralPostgres
pg = EphemeralPostgres().start(); print(pg.create_database("jobsearch")); print("data dir:", pg.dir)
PY
export DATABASE_URL="host=/tmp/pgXXXX port=54329 dbname=jobsearch user=postgres"   # from the output
python3 -m backend.db.migrate                                # apply migrations
python3 -m backend.app.provisioning seed-dev                 # synthetic org, owner and viewer ids
BACKEND_DEV_AUTH=1 python3 -m uvicorn backend.api.app:app --port 8000
python3 -m backend.app.worker --loop                         # second terminal; no AI provider
curl -s localhost:8000/api/v1/ready
```

Tests: `python3 -B -m unittest tests.test_backend_platform` (starts and removes its own
throwaway PostgreSQL).
