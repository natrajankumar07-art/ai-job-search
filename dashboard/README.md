# AI Job Search OS: local dashboard (Phase 2, read-only)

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
| Overview | KPIs and recent applications from `tools/report_data.load()`, packages waiting on you, audit-chain status |
| Applications | `job_search_tracker.csv` plus each `outcome.md`, through `report_data.load()` (same figures as `/html-report`) |
| Approval centre | `approvals/approvals.db` (read-only); each package re-hashed live with `tools/app_package.verify()` |
| Audit log | `approval_store.verify_chain()` and the latest event names (event details are not shown) |
| Profile | Name, location, headline, CV language, languages and target levels from `CLAUDE.md` (contact details and employment status are not shown) |

## What it can and cannot do

- **Read-only.** The approvals database is opened in SQLite read-only mode; only
  GET and HEAD are served. Nothing on disk changes when you use it.
- **Cannot approve, send email or submit.** Approval stays in your own terminal
  (`python3 tools/approval_store.py approve ...`), where the dashboard shows the
  exact command. `tests/test_dashboard.py` drives every page with the approve,
  code-issuing, Gmail-drafting, handoff, subprocess and outbound-network
  functions replaced by traps, and checks that no file in the workspace changes.
- **Local only.** Binds to 127.0.0.1 with no option to change it. Foreign Host
  headers are refused (DNS rebinding), and so are requests from another site
  (a foreign `Origin`, or `Sec-Fetch-Site: cross-site`/`same-site`). A strict
  Content-Security-Policy allows no scripts, forms or framing, and every
  response, error pages included, carries the security headers.
- **Serves no files.** No CV, cover letter, posting, approval code or outbox path
  is reachable. PDF preview is planned for Phase 4 with an allowlist.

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
  until the cookie expires or you stop the server; it could not change anything,
  because the dashboard has no write path. This cannot be fully removed with the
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

## Roadmap

Phase 3 profile, discovery and ranking views plus a request queue for LLM steps
(run by Claude Code); Phase 4 approval centre actions (review, reject; approval
stays in the terminal); Phase 5 tracking and outcomes through one locked tracker
writer; Phase 6 a written multi-user SaaS assessment.
