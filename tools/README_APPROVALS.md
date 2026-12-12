# Application approval workflow

Every application package is reviewed and explicitly approved by the user before
anything can be handed off for submission. This file documents the design, the
security model and the operating procedures for `tools/app_package.py` and
`tools/approval_store.py`, driven by `/package`, `/approve` and `/reject`.

**Release status.** Packaging, the approval store and audit log, the review
email (dry run and Gmail draft with the code as an attachment) and the manual
submission handoff are implemented. Sending email is not implemented, and nothing
in this workflow submits an application: the user always submits by hand. `/scrape`, `/rank` and `/apply` are unchanged.
The LinkedIn portal stays `enabled: false`, and no NaukriGulf automation exists.

## Lifecycle

```
/apply (unchanged) -> /package -> prepared -> issue code -> pending_approval
                                                   |-> approve (terminal) -> approved
                                                   |-> reject            -> rejected
                                                   |-> no decision       -> approval_expired (re-issue allowed)
any file or posting change ------------------------> invalidated (rebuild as v<N+1>)
new version built for the same vacancy ------------> older versions superseded
```

A package with no decision stays pending. Opening an email, clicking a link or
replying never counts: approval exists only as a recorded `approve` decision.

## Package and hash

`app_package.py build` writes `documents/applications/<company>_<role>/package/v<N>/`
(gitignored), files read-only:

| File | Content |
|---|---|
| `posting.md` | the cleaned posting text from `/apply` (posting_guard output) |
| `cv.pdf`, `cover_letter.pdf` | the compiled, verified documents |
| `answers.json` | proposed answers, each `proposed` with a profile source, or `needs_input` |
| `declarations.json` | questions only the user may answer, all `requires_confirmation: true`, `final: false` |
| `review.json` | what the review email shows: location, employment type, salary, posting date, deadline, vacancy verification (`open`/`likely_closed`/`unverified`; a `closed` vacancy is refused), work authorization and sponsorship, fit score, explanation, strengths, gaps, risks |
| `manifest.json` | canonical JSON: package id, version, employer, role, vacancy URL/id/key, posting fingerprint, SHA-256 of every file |
| `manifest.sha256` | SHA-256 of the canonical manifest: **the package hash** |

`verify` recomputes everything from disk and does not trust `manifest.sha256`.
Any byte change to any file, an extra file, or a non-canonical manifest fails.

## Declarations are never auto-finalized

Categories `personal`, `legal`, `eligibility`, `work_authorization`,
`visa_sponsorship`, `salary`, `criminal_background`, `consent`,
`disability_diversity`, `relocation`, `prior_application`, `references` and
`other_sensitive` can only appear in `declarations.json`. The builder refuses
them in `answers.json`, refuses any declaration that claims `final: true`, and
`approve` refuses to complete until the user has typed an answer for every
declaration. A proposed answer is shown as "not final". The user's answers are
bound into the decision hash.

## Approval codes

- `secrets.token_urlsafe(32)`: 256 random bits, single-use, default expiry 7 days
  (`--ttl-days`, 1-30).
- Stored only as `HMAC-SHA256(key=code, msg=canonical{package_id, version, package_hash})`.
  A code therefore verifies only for that exact package version and hash; compared
  with `hmac.compare_digest`.
- The code itself is never written to the database, the audit log, stdout or an
  error message. `issue` writes it to `approvals/outbox/<package_id>-v<N>.code`
  (mode 0600, gitignored) for the phase 3 email step to consume.
- Five wrong codes revoke the code. Issuing a new code revokes the previous one.
- `approve` re-hashes the package first; a mismatch invalidates the package and
  the approval is refused.

## Security model (what local approval does and does not prove)

Local approval verifies **possession of the emailed code by someone using this
machine account in an interactive terminal**. It depends on:

1. **The local macOS account.** Anyone who can use your logged-in account can run
   the approval prompt. Lock the screen; keep FileVault on.
2. **The review mailbox** (`natrajan@iitkalumni.org`). The code travels by email;
   anyone who reads that mailbox before the code is used or expires holds it.
3. **The terminal-only rule.** `approve` reads the code from a hidden prompt and
   refuses to run when stdin or stdout is not a terminal. An agent's shell tool has
   no terminal, so an agent cannot approve, even though the Gmail connector could
   let it read the review email. Agents are also instructed never to read the code
   file or the review email's code.

It does not prove identity beyond that, and it is not a substitute for account
security. A hosted signed-link interface would need its own authentication and is
out of scope for this release.

## Audit log: tamper-evident, not tamper-proof

Every event (`prepared`, `token_issued`, `approval_failed`, `token_revoked`,
`approved`, `rejected`, `expired`, `invalidated`, `review_rendered`, `backup`, `restored`) is an
append-only row whose hash covers its content and the previous row's hash.
`verify-chain` recomputes the chain and reports the first broken row.

This makes edits, deletions and reordering **evident**. It does **not** make them
impossible: anyone with write access to `approvals/approvals.db` can rewrite the
entire chain consistently. Off-machine backups, whose head hash you can compare
against the live chain, are what make such a rewrite detectable.

## Backup and recovery

```bash
python3 tools/approval_store.py verify-chain          # before and after anything unusual
python3 tools/approval_store.py backup                # -> ~/Backups/ai-job-search/approvals/
python3 tools/approval_store.py backup --dest /Volumes/<drive>/approvals --keep 30
python3 tools/approval_store.py restore ~/Backups/ai-job-search/approvals/approvals-<UTC>.db
```

> **Windows:** run these tools as `python`, not `python3`.

- **Backup** refuses a broken chain, takes a consistent SQLite snapshot (safe while
  in use), writes a `.sha256` sidecar, keeps the newest 30, and refuses any
  destination inside the repository. Run it after each approval session; Time
  Machine also covers the default location. For tamper evidence, copy snapshots
  off the machine periodically.
- **Recovery** (`restore`) checks the sidecar checksum and the backup's own chain,
  copies the current database to `approvals.db.pre-restore-<UTC>`, then replaces it
  and records a `restored` event. Events after the backup are lost from the live
  log but remain in the pre-restore copy for investigation.
- **If `verify-chain` fails:** stop approving; do not issue new codes. Back up the
  damaged file as evidence, compare it with the newest good backup, restore, and
  re-issue codes for packages still pending.

## Review email (phase 3)

`tools/review_email.py render <package_id> --version N --out <dir>` builds the
email only from the package's hashed files and its store record, and writes
`review.html`, `review.txt` and `review.eml` (CV and cover letter attached) to a
directory outside the repository. The tool has no network code. A dry run issues
no approval code; its code slot holds `DRY-RUN-NO-CODE-ISSUED`, so the file can
never approve anything. Third-party text is HTML-escaped and stripped of invisible
characters; the email has no images, scripts, remote content or document links;
the only link is the official application URL, shown as itself. Each render is
recorded as a `review_rendered` audit event with the `.eml` SHA-256. The recipient
comes from `approvals/config.json` (`{"review_email": "..."}`, gitignored) or `--to`.

### Gmail draft (code as an attached file)

`review_email.py prepare-draft <package_id> --version N --out <dir>` issues a code
into `approvals/outbox/<package_id>-v<N>.code` (0600) and renders code-free
`draft.txt` / `draft.html`. It prints only paths and SHA-256 values. The agent
then creates a Gmail **draft** (never a send) with the bodies and three
attachments given as Gmail connector file references
(`sha256:<hex>:<absolute path>`): `cv.pdf`, `cover_letter.pdf` and
`approval-code.txt`. The connector reads the code file itself, so the code never
enters the agent's context or transcript. `record-draft ... --draft-id ID` then
audits the draft id and deletes the local code file, leaving the draft as the only
copy. Do not open the draft's attachments through the connector.

## Manual handoff (phase 4)

`tools/handoff.py`, driven by `/handoff`. The user submits; the tool never does.

1. **`check`** refuses unless the package is `approved`, its files still hash to
   the approved hash, the stored decision hash (covering the user's declaration
   answers) verifies, no submission is recorded for the vacancy, and
   `job_search_tracker.csv` has no non-draft row for the same company and role.
2. It then **re-verifies the vacancy immediately**: it fetches the official URL
   itself through `tools/fetch_page.py` (GET only, robots.txt enforced) and stops on
   - **closed:** HTTP 404/410, or closed-posting wording on the page;
   - **unreachable:** transport failure or any non-200 status;
   - **cannot_verify:** robots.txt refuses, or the page has too little text to
     compare (for example JavaScript-rendered);
   - **changed (strict):** any significant line (6+ words, else 3+) of the
     approved posting is missing from the live page after case, punctuation,
     markdown and line-wrap folding. Extra page content is ignored.
3. On **open**, the package becomes `handed_off` for 24 hours and a 0600
   `handoff-<id>-v<N>.md` is written outside the repo: official URL, the exact
   files to upload, the approved answers, the user's confirmed declaration answers
   and stop rules (unexpected questions, CAPTCHA, errors).
4. **`attest-open`** (terminal-only) lets the user, after viewing the posting
   themselves, attest it open and unchanged when the automated check was
   `unreachable` or `cannot_verify`. It is refused after `closed` or `changed`.
5. **`record-submitted [--reference]`** records the manual submission (one per
   vacancy, enforced by a unique index), flags a record made after the 24-hour
   handoff expired, and sets `submitted`. **`record-failed --reason`** records the
   failure and returns the package to `approved`; a retry needs a fresh `check`.

Every check, stop, handoff and result is an audit event (`handoff_stopped`,
`handoff_ready`, `submitted`, `submission_failed`). The tracker is not edited
here: `/outcome` moves the row from `drafted` to `applied`, as before.

## Not implemented yet (separate authorization)

- **Sending** the review email, and submission notification emails.
- **Phase 4, manual handoff:** immediately before handing a package over, the
  vacancy is re-verified; the handoff stops if the posting is closed, likely
  closed, changed (strict: any difference in the normalized posting text),
  unreachable or cannot be verified. The user submits through the employer's
  official channel and records the result and reference number. The
  `submissions` table already enforces one submitted application per vacancy.
