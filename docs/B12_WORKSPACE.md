# B12 workspace: architecture and status

The candidate-facing product is the `/app/` page of the existing B12 site. `b12/src/` is the tracked copy of the files
that make it up; B12 hosts and builds them. It is not a second frontend.

## What lives where

| Part | Where | Why |
|---|---|---|
| Pages, forms, layout, the API client | B12 (Astro and React) | B12 serves static pages and browser code |
| Accounts, sessions, tenants, data, audit, jobs, matching, AI evaluation | Python API and PostgreSQL in `backend/` | B12 cannot run Python or host this database |
| Scores, exclusions, permissions | API only | The page shows what the API returns and decides nothing |

## Connection

- `PUBLIC_API_BASE` holds the API address. While it is empty, the page says it is not connected and makes no requests.
- The session cookie is HttpOnly and `SameSite=Lax`, so the site and the API need one registrable domain, such as
  `www.example.com` and `api.example.com`. A `*.b12sites.com` address cannot sign in. Weakening the cookie is not an option.
- The API accepts one exact origin, `BACKEND_WEB_ORIGIN`. There is no wildcard CORS.
- Sign-in sends no CSRF token, because none exists before a session. Every later POST and PATCH does.

## Endpoints added for it

| Endpoint | Purpose |
|---|---|
| `GET /capabilities` | Job boards available, and whether AI evaluation is switched on (`BACKEND_AI_EVALUATION=1`) |
| `GET`, `POST /discovery/runs` | Search history; search up to 5 employer boards and store up to 20 postings |
| `GET /matches` | Stored postings ranked against the caller's own profile, with evidence and exclusions |
| `GET /dashboard` | Counts, profile completeness and follow-ups, all from stored rows |

## Ranking

1. Deal-breakers run first, in code (`backend/app/matching.py`). An excluded job gets no score.
2. The match score counts words the posting and the profile share. It uses no AI and shows its evidence.
3. The AI evaluation is the existing `evaluate_fit` task, run by the worker. Its score is shown separately and never
   changes an exclusion.

Discovery uses Greenhouse's public Job Board API: no key, no login, no cost. The host and the list of employers are fixed
in `backend/app/discovery.py`, so a caller cannot make the server fetch an address of their choice.

## Ideas taken from other projects

Read for ideas only; no code was copied. Both are MIT licensed.

| Idea | Seen in | Problem it solves | Here | Needed for the MVP |
|---|---|---|---|---|
| Evidence beside every claim | REA: results carry their evidence and limits | Scores nobody can check | Each matched skill quotes the posting; unread parts are named | Yes, done |
| Observed, inferred and unknown kept apart | REA's method | Guesses shown as facts | Unstated years are left out of the score; unchecked deal-breakers are listed | Yes, done |
| Gates before scoring | ai-job-search `/rank`, `/apply` | High scores on impossible jobs | Deal-breakers run first | Yes, done |
| Draft, review, revise | ai-job-search `/apply` | Weak first drafts | Not in the web product yet; works in Claude Code | Next |

## Not built in the web product

CV file upload and extraction, CV and cover-letter drafting, ATS checks, interview preparation, rejecting a live job,
email reminders. The Claude Code commands still do most of these locally.

Members of one organization cannot open each other's profiles, evaluations or applications; administrators cannot either.
The rule is enforced in the API's queries. Row-level security in the database still separates organizations only.

## Status

The `/app/` page is saved as a draft in B12 and is not published. The public site is not connected to the API. Connecting
it needs a domain and hosting, which are on hold.

Owner and contact: Kumar Natrajan, natrajan@iitkalumni.org

## Run it locally

Real data, real worker, real provider (nothing seeded or synthetic):

```bash
# Terminal 1: PostgreSQL (kept in ~/.ai-job-search/pg), migrations, API on :8770, worker
export GROQ_API_KEY=...  GROQ_FREE_PLAN=1        # or ANTHROPIC_API_KEY and --provider anthropic
python3 tools/local_stack.py run --provider groq-free
# Terminal 2: one account (asks for the password)
python3 tools/local_stack.py create-account --email you@example.com --name "Your Name"
# Terminal 3: the workspace page, built from the unchanged b12/src files
cd b12/local && npm install && echo "PUBLIC_API_BASE=http://127.0.0.1:8770" > .env.local && npm run dev
```

Open http://127.0.0.1:4321, sign in, save your profile, search the job boards on Jobs, then Evaluate with AI.
The Agent and Approvals tabs still run on the synthetic catalogue in `dashboard/agent.py` and say so.

The launcher supervises the worker: it restarts it up to 3 times in 5 minutes. After that, `GET /api/v1/ready` returns
503 with `"checks": {"worker": false}`, Evaluate with AI is refused with a `worker_unavailable` error, and a queued
evaluation the page is waiting on is reported as stuck. Queued evaluations stay in the database and run after a restart.
The database socket folder (`~/.ai-job-search/pg` by default) must belong to you; the launcher sets it to 700 on every
start and creates the socket owner-only. Tests: `python3 -B -m unittest tests.test_local_stack`.

`python3 dashboard/workspace.py --web-origin http://127.0.0.1:4321` is the older prototype: synthetic accounts and a
throwaway database.
