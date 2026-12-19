# AI Job Search OS: local dashboard (Phases 2 to 5)

A browser view over the existing workflow engine. It reads the same files the
Claude Code commands write and re-uses their logic; it re-implements nothing.

```bash
python3 dashboard/server.py --open        # http://127.0.0.1:8765, one-time login link printed in the terminal
```

Standard library only. Stop with Ctrl+C when you are done: stopping the server ends
every session. Each run prints a new login link.

## Pages

| Page | Source |
|---|---|
| Agent | Synthetic demo of the goal-to-recommendation agent (`dashboard/agent.py`), see below |
| Overview | KPIs and recent applications from `tools/report_data.load()`, shortlist and queue counts, packages waiting on you, audit-chain status |
| Jobs | `job_scraper/seen_jobs.json` through `tools/rank_state` (read-only): the ranked shortlist with its location, language and posting-guard verdicts, deadline and staleness flags, earlier applications at the same company, new and unreachable jobs. Each job has a detail page with the strengths and gaps `/rank` recorded |
| Requests | The queue in `requests/` (`tools/request_queue.py`): what you asked for, its status, and the result `/process-requests` recorded |
| Applications | `job_search_tracker.csv` plus each `outcome.md`, through `report_data.load()` (same figures as `/html-report`): follow-ups due, recorded interview dates ahead, days since the last recorded activity and the next action. Each application has a page with its milestones and dated history |
| Approval centre | `approvals/approvals.db` (read-only); each package re-hashed live with `tools/app_package.verify()`. A package's page is its workspace: the journey from draft to outcome, job facts, fit, strengths, gaps and risks from its `review.json`, document names and types, history, and the exact next action |
| Audit log | `approval_store.verify_chain()` and the latest event names (event details are not shown) |
| Profile | Name, location, headline, CV language, languages, target levels, target sectors and deal-breakers from `CLAUDE.md` (contact details and employment status are not shown) |

## Agent (Phase 4 demo): `/agent`

A job-search agent you can watch run, on **synthetic demo data** (`dashboard/agent.py`):
type a goal, optionally filter by title/company, location and employment type, and the
agent parses the goal, plans, searches the synthetic job catalogue, evaluates every hit
against a synthetic candidate profile, ranks them and proposes actions. Each job has an
evaluation page with matched and missing skills, a score breakdown and a recommended
next action.

- **Filters come only from the form.** "Any location" and "Any employment type" mean no
  restriction, even if the goal names a place; a place or type in the goal is a priority
  that breaks ties between equal scores.
- **Exclusions in the goal are enforced** ("no sales", "avoid contract", "exclude Riyadh")
  against title, company, required skills, location and employment type. The execution
  summary counts what each one removed and lists any exclusion it could not enforce.
- **Scoring is deterministic and documented** (shown on the page): 55% required skills,
  15% nice-to-have, 15% experience, 15% location and employment type; Strong match at
  75+ with at least 75% of required skills, Weak below 50 or under half of them.
- **No LLM is called.** Explanations are templates built from the scored facts and are
  labelled so. The governed LLM evaluation lives in the backend (`evaluate_fit`).
- **Approval is explicit and simulated.** "Approve action" (a guarded POST to
  `/agent/decide`: session, Origin and CSRF checks like the request queue) records a
  simulated result in this server's memory. Nothing is written, sent, queued or
  submitted, and weak matches cannot be approved. Restarting the server clears it.

## Candidate workspace (working prototype): `dashboard/workspace.py`

A separate server for demonstrations: sign-in, profile, agent, saved decisions and the administrator's audit log, all
through the real backend API and a throwaway PostgreSQL, with synthetic data only. It never reads the files above.
Start and demo procedure: [`docs/competition/WORKING_PROTOTYPE.md`](../docs/competition/WORKING_PROTOTYPE.md).

## Queued work: the dashboard asks, Claude Code does

Evaluating a job, drafting an application and ranking need judgement, which
lives in the Claude Code commands. The dashboard does not run them. Its
**Evaluate**, **Queue an application draft** and **Queue a ranking run** buttons
each write one request file under `requests/` (gitignored), through
`tools/request_queue.py`. Then, in Claude Code:

```text
/process-requests
```

runs `/apply` Step 0-1 (evaluate, then stop), the full `/apply` (every one of
its confirmations still goes to you), or `/rank`, and records the result, which
appears on the request's page. A queued request can be cancelled from the
dashboard until Claude Code claims it. A request names a job only by its
`seen_jobs.json` key: the title, company and posting URL are copied from that
file, so the browser can never hand Claude Code a URL or an instruction.

## How the workspace decides what to show

`dashboard/progress.py` derives everything from records; it estimates nothing.

- **Approved is not submitted.** "Submitted" appears only when you recorded a
  submission through `/handoff`. The page says "not submitted" until then.
- **A failed integrity check fails closed:** no approve command, no review facts,
  no document list, and the next action is to build a new version.
- **Last activity** is the latest past date in the tracker row, its notes, the
  ticked stages in `outcome.md` and the package history (a code expiring does not
  count). Package times use this computer's time zone. With no readable date it
  says "no date recorded".
- **A follow-up is due only when you wrote the date down**, as "follow up on
  2026-01-31" (or "by", "due") in the tracker notes. Silence alone never makes one due.
- **Not shown:** tracker notes text, the contact person, `outcome.md` notes, form
  answers, declarations and your work-authorization status. Use the files for those.
- **Nothing on these pages is a button.** Next actions are commands for you to
  type; `/outcome`, `/interview`, `/package` and `/handoff` still make every change.

## What it can and cannot do

- **One narrow write.** Apart from the Agent page's in-memory demo decisions, the only thing the dashboard writes is a request file
  under `requests/` (queue one, or cancel a queued one). The approvals
  database is opened in SQLite read-only mode, and `seen_jobs.json`, the
  tracker and `CLAUDE.md` are only read.
- **Cannot approve, send email or submit.** Approval stays in your own terminal
  (`python3 tools/approval_store.py approve ...`), where the dashboard shows the
  exact command. `tests/test_dashboard.py` drives every page with the approve,
  code-issuing, Gmail-drafting, handoff, subprocess and outbound-network
  functions replaced by traps, and checks that no file in the workspace changes;
  `tests/test_dashboard_phase3.py` does the same while queueing and cancelling
  requests, and checks that only files under `requests/` change.
- **Forms are guarded.** POST is accepted on exactly two paths. Each needs the
  session cookie, an `Origin` header equal to the dashboard's own origin (a
  missing or `null` Origin is refused), no cross-site `Sec-Fetch-Site`, a
  per-session CSRF token, a form content type and a body under 4 KB.
- **Local only.** Binds to 127.0.0.1 with no option to change it. Foreign Host
  headers are refused (DNS rebinding), and so are requests from another site
  (a foreign `Origin`, or `Sec-Fetch-Site: cross-site`/`same-site`). A strict
  Content-Security-Policy allows no scripts and no framing, and lets forms post
  only to the dashboard itself. The referrer is sent only to the dashboard's own
  pages (so the browser sends a real `Origin` on its forms); links to postings
  carry `noreferrer`. Every response, error pages included, carries the
  security headers.
- **Serves no files.** No CV, cover letter, posting, approval code or outbox path
  is reachable; the workspace lists document names only. PDF preview was left out
  on purpose: it needs its own security review first (see the cookie risk below).

## Access: one-time link, then an 8-hour session

1. Each run prints a **login link** (`http://127.0.0.1:<port>/?t=<token>`) with a
   fresh 256-bit random token. It works **once**: the first visit uses it up, and
   any later visit with it is refused (or simply sent to `/` if that browser
   already has a session).
2. That first visit sets a **separate session cookie**: a different random value,
   never the link token, marked HttpOnly and SameSite=Strict, valid for 8 hours.
   You are then redirected to `/` so the token leaves the address bar.
3. Sessions live only in the server's memory. After 8 hours, or once you stop the
   server, the cookie stops working; start the server again for a new link.

If the link is refused the first time you open it, your browser may have
preloaded it while you pasted it; restart the server and open the new link.

## Residual risks

- **Other services on 127.0.0.1 receive the session cookie.** Browsers scope
  cookies by host name, not by port, so while a session is valid your browser
  also sends the cookie to any other web server you run on 127.0.0.1 (a dev
  server, a notebook). A malicious one could replay it to *read* the dashboard
  until the cookie expires or you stop the server. Because a program, unlike a
  browser, can send any `Origin` header it likes, it could also read a CSRF token
  from a page and **queue or cancel requests**. That is the whole of its write
  power: a request can only name a job already in `seen_jobs.json`, nothing runs
  until you start `/process-requests` (which lists the queue first), and the
  workflows it runs keep all of their own confirmations. Nothing can be approved,
  emailed or submitted this way. This cannot be fully removed with the
  standard library: the `__Host-` prefix and the Secure flag need HTTPS (a local
  certificate), and a private loopback address such as 127.0.0.2 needs
  administrator commands on macOS, where only 127.0.0.1 is configured. The
  mitigations are the 8-hour lifetime, in-memory sessions and the one-time link.
  Stop the dashboard when you are done, and do not run untrusted local web
  servers while it is open. Note that any program already running under your
  account can read the workspace files directly, without the dashboard.
- **Anyone who sees the login link before you open it can use it instead.** Do not
  paste it anywhere; it is useless once you have opened it.
- **Browser extensions** with access to all sites can read the dashboard pages.
- **HTTP/0.9 requests.** Python's HTTP server sends no headers to HTTP/0.9 clients,
  which is also how it labels a garbled request line. The dashboard answers those
  as HTTP/1.0 instead, so every reply carries the security headers; a genuine
  HTTP/0.9 request has no Host header and is always refused with 421.

- **Request results are model-written text.** They are escaped first;
  only headings, bullets, tables, bold and code are then formatted
  (`dashboard/richtext.py`). Links, images and HTML in them stay plain text. `/process-requests` is told to keep contact details,
  approval codes and document text out of them.

## Not built

PDF preview, rejecting a package from the browser, and editing the tracker (it
needs one locked writer that `/outcome` shares). Multi-user hosting is assessed,
not built, in `docs/SAAS_ARCHITECTURE.md`.
