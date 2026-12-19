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
| `app/db.py` | `Database.tenant(org_id, grant)`: every query runs as `jobsearch_app` under a capability bound to that backend and transaction |
| `app/environment.py` | Explicit `BACKEND_ENV` (no default) |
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
`jobsearch_app` (owns no table, cannot bypass RLS) inside a transaction that enters a
tenant capability bound to that exact backend and transaction (migration 0007): the
transaction reports `pg_backend_pid()` and its `xid8`; a trusted login asks PostgreSQL to
issue a capability for them (the issuer verifies in `pg_locks`/`pg_stat_activity` that the
xid is held by that pid as `jobsearch_app_login`); `app_enter_tenant()` consumes it once;
and `app_current_org()` re-checks pid, xid, session or lease during every RLS evaluation.
A capability id is useless to any other backend or transaction, and dies with its
transaction. Runtime logins do not publish their SQL text at all (migration 0008 sets the
superuser-only `track_activities = off` on each), because a client-side driver inlines parameters and
`pg_stat_activity.query` is visible to every backend of the same login. No caller-controlled setting takes part. User capabilities
require a live session and active membership; there is no session-less capability in any
environment (a CHECK constraint forbids one). Worker capabilities require a running job
whose lease this worker's control connection holds. Another
organization's data answers 404, like data that does not exist. Users, organizations
and memberships are created only through trusted provisioning/authentication paths.

**Authentication.** Registration, activation, password login and logout are available
at `POST /api/v1/auth/register`, `/auth/activate`, `/auth/login` and `/auth/logout`.
Passwords use Argon2id; browser sessions are random opaque tokens stored only as
SHA-256 hashes, expire after 12 hours and can be revoked. Cookie writes require
same-origin, a double-submit CSRF header and a CSRF digest bound to the active session.
Login throttling is shared through PostgreSQL across API workers, keyed by HMAC of
account and IP. Password registration creates a disabled account; it becomes active only
through a single-use link (24 hours) sent to that address, and activation creates the
account's personal organization through the trusted provisioning functions. Registration
is throttled (5 per address and 20 per client address an hour, and a service-wide daily
ceiling, `BACKEND_REGISTRATION_DAILY_LIMIT`, default 90, below Resend's free 100 a day).
An address that is already registered gets the same answer and one email: a new link if
it was never verified (earlier links stop working, the first password is kept), otherwise
a notice. If the email cannot be sent, nothing is stored and the request answers 503.
The link opens `GET /auth/verify`, a small page (strict CSP, no referrer) that posts the
token from the URL fragment, which no server or log sees, to `/auth/activate` when the
person presses its button. Outside development and test, registration needs
`BACKEND_PASSWORD_REGISTRATION=1`, a mailer (`EMAIL_PROVIDER=resend`, `RESEND_API_KEY`,
`EMAIL_FROM`) and `BACKEND_PUBLIC_URL`; with the flag but without the rest, the API
refuses to start. In development and test without a mailer, tests inject a synthetic
activation token through a fixture. Platform admins can
activate or deactivate accounts at `POST /api/v1/platform/users/{user_id}/status`;
deactivation revokes existing sessions.

OIDC authorization code flow is implemented with Authlib OAuth2 authorization URL
generation, PKCE S256, one-use database state, browser binding, nonce validation,
trusted discovery metadata checks, JOSERFC signature verification, and issuer, audience,
expiry, issued-at and verified-email checks. A new external subject is never silently
attached to an existing email account. The flow is tested against an offline mock
provider. It is off unless `OIDC_ISSUER` is set (the deployment uses email/password only,
and its OIDC routes answer 404); when set, it needs `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET`,
`OIDC_REDIRECT_URI`, `OIDC_AUTHORIZATION_ENDPOINT`, `OIDC_TOKEN_ENDPOINT` and
`OIDC_JWKS_URI` over HTTPS; `OIDC_METADATA_URL` can override the standard discovery URL.
Production always needs `BACKEND_RATE_LIMIT_SECRET` of at least 32 characters. Supply
secrets through a secrets manager; no provider credentials are included.

Membership roles retain their existing `owner/admin/member/viewer` meanings and remain
the permission ceiling. Existing memberships retain the compatibility `legacy`
application role and keep their prior API permissions until explicitly assigned an
application role. Separate app roles are `candidate`, `recruiter`, and
`organization_admin`; platform admins are explicit rows in `platform_administrators`.
Recruiters can create job sources and postings; candidates can create profiles,
evaluations and applications; organization admins can manage member app roles only
when their legacy membership is also `owner` or `admin`. Platform admins have separate
platform endpoints and do not bypass tenant membership or RLS for tenant data.
Bootstrap the first organization admin and platform admin through the schema-owner
provisioning channel: explicitly set `organization_members.app_role='organization_admin'`
for a verified active owner/admin, and add approved platform user ids to
`platform_administrators`. Those tables are not writable by the API role.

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

**Ownership.** Inside an organization, profiles, resumes, evaluations, applications and
their jobs are visible only to the user who created the profile. This includes owners and
administrators: the API answers 404, as it does for a missing record. The check is in the
SQL of `app/repositories.py`; row-level security still enforces only the organization.
Job postings are shared. An administrator's audit log shows who did what, with
evaluation scores and record ids, but no profile content.

**Free AI provider.** `--provider groq-free` calls `openai/gpt-oss-120b` on Groq's Free
plan, with strict JSON output and the same validation, gates and budget steps as any other
provider. Set `GROQ_API_KEY` and `GROQ_FREE_PLAN=1` in the worker's environment only. The
second is your confirmation that the account is on the Free plan without a payment method:
Groq's API does not say, and a paid account would be billed. There is no fallback to
another model. The quota is small (8,000 tokens a minute), so long postings are refused.
Set `BACKEND_AI_EVALUATION=1` on the API so that the page offers evaluation. The adapter
has been tested against fake responses only, not yet against Groq itself.

**Audit.** Each event's hash covers the previous one; `GET /api/v1/audit-events/verify`
recomputes the chain. The table refuses UPDATE and DELETE. Details carry ids, counts,
verdicts and short labels only; profile data, posting text, notes, emails, names and
credentials are dropped or redacted.

### Endpoints (`/api/v1`)

| Method and path | |
|---|---|
| `GET /health`, `GET /ready` | Liveness; database and migration check (503 when not ready) |
| `POST /auth/register`, `/auth/activate`, `/auth/login`, `/auth/logout` | Account lifecycle and browser sessions |
| `GET /auth/verify` | The page a verification email links to |
| `GET /auth/csrf` | The caller's own CSRF token, for pages on `BACKEND_WEB_ORIGIN` |
| `GET /auth/organizations`, `/me` | Active organizations, caller, organization and roles |
| `GET /platform/admin`; `POST /platform/users/{id}/status` | Platform admin check; activate/deactivate account |
| `POST /organizations/{org}/members/{user}/role` | Organization admin role assignment |
| `GET /auth/oidc/start`, `/auth/oidc/callback` | OIDC authorization code flow (when configured) |
| `GET, POST /candidate-profiles`; `GET, PATCH, DELETE /candidate-profiles/{id}` | Candidate profiles |
| `GET, POST /candidate-profiles/{id}/resumes` | Resume metadata (no contents) |
| `GET, POST /job-sources` | Where postings come from |
| `GET, POST /job-postings`; `GET /job-postings/{id}` (`?include=text`) | Postings, gated and de-duplicated |
| `POST /job-postings/ingest` | Same, as a background job (202) |
| `GET, POST /evaluations`; `GET /evaluations/{id}` | Queue and read fit evaluations |
| `GET, POST /applications`; `GET /applications/{id}` | Application tracking |
| `GET, POST /applications/{id}/events` | Status changes and notes |
| `GET /jobs/{id}` | Background job status |
| `POST /agent/runs` | Run the Phase 4 agent (`dashboard/agent.py`): synthetic jobs, documented formula, no LLM |
| `GET, POST /agent/decisions` | The caller's approvals and declines, kept in the audit chain; the action itself is simulated |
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
export BACKEND_ENV=development                                # required: production, development or test
export DATABASE_URL="host=/tmp/pgXXXX port=54329 dbname=jobsearch user=postgres"   # from the output
python3 -m backend.db.migrate                                # apply migrations
python3 -m backend.app.provisioning seed-dev                 # synthetic org, owner and viewer ids
export APP_DATABASE_URL="host=/tmp/pgXXXX port=54329 dbname=jobsearch user=jobsearch_app_login"
export AUTH_DATABASE_URL="host=/tmp/pgXXXX port=54329 dbname=jobsearch user=jobsearch_auth_login"
export WORKER_DATABASE_URL="host=/tmp/pgXXXX port=54329 dbname=jobsearch user=jobsearch_worker_login"
BACKEND_DEV_AUTH=1 python3 -m uvicorn backend.api.app:app --port 8000
python3 -m backend.app.worker --loop                         # second terminal; no AI provider
curl -s localhost:8000/api/v1/ready
```

Tests: `python3 -B -m unittest tests.test_backend_platform` (starts and removes its own
throwaway PostgreSQL). Phase 3 authentication tests: `python3 -B -m unittest tests.test_backend_auth`;
capability, worker-identity and role-hardening tests: `python3 -B -m unittest tests.test_backend_capabilities`.
Full suite: `python3 -B -m unittest discover -s tests` (local socket access is required by
the throwaway PostgreSQL and loopback fixture tests).

For session authentication locally, start the API without `BACKEND_DEV_AUTH=1`; password
registration additionally needs `BACKEND_PASSWORD_REGISTRATION=1` and is refused in production. The
registration endpoint intentionally does not return an activation token; automated
authentication tests inject a synthetic token through a fixture and POST it to
`/api/v1/auth/activate`. A local email delivery workflow is still required for manual
password-account activation. After activation, log in and use the returned organization
id in `X-Organization-Id`. The response `Set-Cookie` values contain the session and CSRF
cookies. Dev header authentication is for local tests only and is refused in production.

### Database roles and migrations

| Role | Kind | Used by | May do |
|---|---|---|---|
| `jobsearch_app_login` | LOGIN, NOINHERIT | API and worker data access | `SET ROLE jobsearch_app` only |
| `jobsearch_app` | NOLOGIN | (assumed by the above) | Tenant tables under FORCE RLS; `app_enter_tenant()`, `app_current_org()`, `app_tenant_lock()`, `app_holds_job()` |
| `jobsearch_auth_login` | LOGIN, NOINHERIT | API authentication component only | Authentication functions, membership lookups, user-session capability issuance |
| `jobsearch_worker_login` | LOGIN, NOINHERIT | Worker control connection only | `worker_claim_job()`, `worker_issue_tenant_context()`; no table access |
| `jobsearch_auth_owner` | NOLOGIN, NOINHERIT | Nobody (owner) | Owns every SECURITY DEFINER function and `auth_tenant_contexts` |

All are NOSUPERUSER, NOCREATEDB, NOCREATEROLE, NOBYPASSRLS and NOREPLICATION; the only
membership is `jobsearch_app_login` → `jobsearch_app`. Migrations refuse unsafe
pre-existing roles, and every API and worker transaction re-reads its login's identity,
attributes and memberships (`Database._check_login`) and fails closed on any change.
Startup verifies every configured login. Migration 0007 checks that every SECURITY
DEFINER function is owned by `jobsearch_auth_owner`, pins `search_path`, has no PUBLIC
execution and exactly the expected grantee.

A login can change its own role-level defaults (`ALTER ROLE <itself> SET ...`) and
PostgreSQL cannot forbid it. The only default a runtime login may have is
`track_activities=off` (0008): any other, in the catalog or in the settings a session
started with, makes `_check_login` refuse and discard the connection, and makes
migration 0008 refuse to run. Review such a setting as a sign of compromise, then
`ALTER ROLE <login> RESET <name>` as a superuser (never `RESET ALL`, which also removes
`track_activities`); the processes recover on their next connection.

No runtime role can take a PostgreSQL advisory lock (0008 revokes them from PUBLIC):
they are database-wide, so any login could have held another tenant's key and stalled
its writes. Tenant code locks through `app_tenant_lock(scope[, key])`, which only locks
keys of the caller's current tenant and gives up after 5 seconds.

Only the transaction of the worker holding a job may update that job (0009, a restrictive
row-level policy): a user can queue and read jobs but not change their status or lease.
Runtime logins cannot cancel or terminate other backends either. PostgreSQL scopes that
revoke to one database, so give the runtime logins access to this database only: one
`pg_hba.conf` line per login naming it, or `REVOKE CONNECT` from PUBLIC on every other
database of the cluster, `postgres` and `template1` included.

The worker never holds the authentication login. Its identity is a 256-bit key that its
control backend generates server-side (`jobsearch.worker_lease_key`, never in SQL text,
unreadable by other backends); claims store its hash on the lease. A reconnect is a new
identity: leases held under the old one cannot be entered and are retried after expiry.

**Migration privileges.** Migrations create roles, change function ownership and
reference cluster-wide roles. The standard profile runs them as a superuser
(`DATABASE_URL`). Managed PostgreSQL without a superuser, such as Neon, uses the **neon
profile** (`migrate.py --profile neon`, `BACKEND_DB_PROFILE=neon` for the API and worker):
replacement files for the steps that need a superuser, which allow-list exactly the
migration role's own irrevocable ADMIN-only membership and take a temporary membership in
`jobsearch_auth_owner` that they revoke and check. It keeps every guarantee by other means
except one documented limitation; see `db/migrations/neon/README.md`. Roles are
cluster-wide: use one cluster per environment, or distinct credentials per database.

**Driver.** psycopg 3 with server-side parameter binding: parameter values never appear in
the SQL text, so `pg_stat_activity.query` shows `$1` placeholders. Automatic prepared
statements are off, so the API also runs through a transaction-mode pooler (Neon's pooled
endpoint); the worker needs a direct connection, because its lease lives in one session.

`DATABASE_URL` remains a migration/provisioning connection and must never be used as
the production API or worker runtime connection. Production must set `BACKEND_ENV=production`
(there is no default: a missing or unknown value refuses to start), `APP_DATABASE_URL`,
`AUTH_DATABASE_URL` (API), `WORKER_DATABASE_URL` (worker) and `BACKEND_RATE_LIMIT_SECRET`
(at least 32 random characters); `BACKEND_DB_PROFILE=neon` on Neon. Production cookies
are always `Secure`.

To let the website call the API from the browser, set `BACKEND_WEB_ORIGIN` to its one exact
HTTPS origin (for example `https://www.example.com`); unset, only same-origin pages can.
Session cookies stay `SameSite=Lax`, so the website and the API must share a registrable
domain (`www.example.com` and `api.example.com`). A `*.b12sites.com` address cannot use them.

Provision credentials for the three login roles outside the migration process;
migrations intentionally create no credentials. A login can always change its own
password in PostgreSQL, so production should authenticate runtime logins by client
certificate or cloud IAM (`pg_hba.conf` `cert`, RDS/Cloud SQL IAM), where a changed
password has no effect, and alert on role changes in the server log
(`log_statement = 'ddl'`). With `track_activities` off, `pg_stat_activity` shows these
logins' backends and states but not their queries; use `pg_stat_statements` or the log
for query-level monitoring.

**Upgrading to 0008.** Stop the API and the worker first: code from before 0008 takes
advisory locks directly and is refused afterwards. 0008 needs a superuser, and refuses
to run while a runtime login has role-level settings it may have set itself. 0009 also needs
a superuser. Local ephemeral
PostgreSQL uses trust authentication, so the role-specific DSNs above need no
password. In development without a mailer, account activation is synthetic; production
password registration stays disabled until email delivery and `BACKEND_PUBLIC_URL` are
configured.
