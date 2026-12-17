# Phase 6: architecture for a multi-user SaaS

**Status: assessment only, December 2026. Nothing here is built, and the current
product is not ready to host other people's data.** Today it is a single-user,
local tool. Treat the legal and tax points as questions for qualified advisers.

## 1. Recommendation

Build the hosted product as a separate service that reuses the engine's rules, not
by putting today's dashboard on the internet. The dashboard's security rests on
being reachable only from one computer.

| Decision | Recommendation | Why | Main alternative |
|---|---|---|---|
| D1 Tenancy | Shared PostgreSQL, `tenant_id` on every row, row-level security (RLS) | One database to run and migrate, with isolation enforced below the application | One database per tenant: stronger isolation, much more to operate |
| D2 Identity | Managed OIDC provider with passkeys and MFA | Recovery and credential storage are easy to get wrong | Self-hosted identity server |
| D3 Documents | Private object storage, envelope encryption, one data key per tenant | Deleting the key makes every copy unreadable | Provider-managed encryption only |
| D4 AI | Queue plus isolated workers calling the Claude API | Long jobs, retries, cost limits, contained failures | Calls inside web requests |
| D5 Approval | Fresh passkey confirmation bound to the package hash | Replaces "a person at this Mac's terminal" | Emailed code plus session |
| D6 Email | Product emails go only to the user; no mailbox access | Mail permissions that create drafts can also send | Gmail integration, later and opt-in |
| D7 Submission | Stays manual | Core promise of the product, and avoids job-board terms problems | None recommended |
| D8 Billing | Hosted checkout; decide merchant of record or direct processor before launch | Keeps card data out of our systems | Own card forms: not recommended |

## 2. Where the local design stops

| Today | Why it does not carry over |
|---|---|
| One `CLAUDE.md`, tracker, `seen_jobs.json` and `approvals.db` | No owner on any record, so nothing can be isolated |
| Login is a link printed in a terminal; sessions live in memory | No accounts, recovery, revocation or multiple servers |
| HTTP on 127.0.0.1 | Hosting needs TLS and `Secure`, `__Host-` cookies, which also closes the local cookie risk |
| Workflows run in the owner's Claude Code session | No per-user identity, quota or sandbox |
| The terminal check proves a human approved | There is no terminal in a browser |
| Files protected by macOS and `.gitignore` | No encryption, access log or retention |
| Audit chain detects tampering | Whoever controls the file can rewrite the whole chain |

**Reusable:** `app_package` (canonical manifest, hashing, validation), `posting_guard`,
`rank_state` scoring and gate rules, `handoff.compare`, the status vocabulary,
`dashboard/progress.py`, and the tests for all of them. **Needs a new storage layer:**
`approval_store`, `request_queue`, `report_data` and everything that reads fixed paths.

## 3. Target architecture

```text
Browser --TLS--> CDN/WAF --> Web app + API --+--> PostgreSQL (RLS)
                                 |           +--> Object storage (per-tenant keys)
                 Identity (OIDC) +           +--> Job queue
                 Billing webhooks+                   |
                                          +----------+-----------+
                                          v                      v
                                   Fetch worker            AI worker --> Claude API
                                   (only public web,       (no web access,
                                    no tenant secrets)      no database credentials)
                                          |                      |
                                          +--> Render worker (LaTeX, no network)
                         KMS/secret manager        Append-only audit store
```

The split matters: the component that reads hostile web pages holds no personal data,
and the component that reads personal data cannot reach the open internet.

## 4. Authentication and account recovery

- OIDC authorization-code flow with PKCE. Passkeys first; otherwise password plus
  TOTP. SMS is not a sole factor.
- Opaque server-side sessions in `__Host-` cookies (Secure, HttpOnly, SameSite),
  rotated at login and at privilege change, with idle and absolute expiry and a
  "sign out everywhere" control.
- Step-up authentication (a fresh passkey) for approval, export, deletion, billing
  and changes to security settings.
- Recovery: single-use recovery codes and a second passkey. Email-only recovery
  starts a waiting period, notifies every channel, and blocks approval and export
  until it ends. Support staff cannot bypass MFA.
- Roles at launch: owner only. Staff access is separate, time-limited, justified and
  visible to the user in the audit log.

**Approval.** The server shows the package hash and the declarations. The user answers
each one and signs a one-time challenge that includes `tenant_id`, package ID, version
and hash. Any change to the package invalidates it. No worker, support role or API key
can approve. Approved and submitted remain separate states.

## 5. Tenant isolation

- `tenant_id NOT NULL` on every table and in every unique key and foreign key, so a
  row cannot point at another tenant's row.
- `FORCE ROW LEVEL SECURITY`. The application role owns no table and has no
  `BYPASSRLS`. The tenant is set per transaction (`SET LOCAL`), which is safe with
  connection pooling; with none set, queries return nothing.
- The tenant always comes from the session, never from a URL, form or queue message
  alone. Workers re-check that job, document and tenant match.
- Object keys are random and prefixed by tenant. Downloads use short-lived signed URLs
  issued after an access check, from a separate domain, as attachments.
- Caches, rate limits and logs are keyed by tenant. Company research may be shared
  only if it contains no user input.
- Release gate: an automated test tries every endpoint and job type as tenant B
  against tenant A's records and must get "not found" each time.

## 6. Data and encrypted documents

| Table | Replaces | Notes |
|---|---|---|
| `tenants`, `users`, `memberships` | none | Region, plan, status |
| `profiles`, `profile_versions` | `CLAUDE.md`, skill files | Structured fields; each evaluation records the version used |
| `jobs`, `job_scores` | `seen_jobs.json` | Posting text stored once, scores per tenant |
| `applications`, `application_events` | tracker, `outcome.md` | Events are append-only; status is derived |
| `packages`, `documents` | package folders | Immutable; SHA-256 manifest kept as is |
| `approvals`, `handoffs`, `submissions` | `approvals.db` | Same constraints, including one submission per vacancy |
| `requests` | `requests/*.json` | Same lifecycle, plus lease, attempts and cost |
| `consents`, `audit_events`, `subscriptions`, `webhook_events` | partly new | Sections 9 and 10 |

- Documents use AES-256-GCM with a random data key, wrapped by a per-tenant key in a
  KMS. `tenant_id`, document ID and version are authenticated data, so a ciphertext
  cannot be moved between tenants.
- The most sensitive fields (phone, visa details, salary expectations, declaration
  answers) are also encrypted at field level.
- Uploads: type and size limits, malware scan, and parsing in a sandbox with no network.
- Backups are encrypted, kept in the same region, and restored in a timed test every
  quarter. Starting targets: at most 15 minutes of data lost, 4 hours to recover.

## 7. AI execution

1. The API writes a request and a queue message in one transaction (outbox pattern),
   with an idempotency key.
2. A worker takes a lease. An expired lease returns the job to the queue; after three
   failures it goes to a dead-letter queue and the user is told.
3. The fetch worker retrieves the posting under the rules in section 11, and
   `posting_guard` cleans it.
4. The AI worker calls the Claude API with a fixed prompt version, the cleaned posting
   marked as untrusted data, and only the profile fields that task needs. It has no
   send, approve, submit or database tools.
5. Output must match a schema. Scores and bands are computed in code, as `rank_state`
   does now. Claims in a draft must cite a profile fact or be flagged to the user.
6. Store the model ID, prompt version, token counts and cost with each result.

**Cost control:** a budget per request, per tenant per month and for the whole service,
checked before each call; a kill switch per workflow; a small model for extraction and
a stronger one for drafting, chosen by evaluation; prompt caching for shared
instructions. Measure cost per completed application before setting prices.

**Quality:** port the `.claude/commands` workflows into versioned prompts with a fixed
synthetic evaluation set. No prompt or model change ships without passing it. Confirm
the API's current data-retention and training terms in the contract before launch.

## 8. Secrets

- A managed secret manager and workload identity; no long-lived cloud keys, and none
  in code, images or CI variables.
- Separate credentials per service and environment. Only the AI worker can read the
  Claude API key; only the billing service can read the payment keys.
- Scheduled rotation plus a rehearsed emergency rotation. Secret scanning on every push.
- Logs use an allowlist of fields: never document text, prompts, tokens or cookies.

## 9. Audit, consent, retention and deletion

- **Audit:** keep the hash chain, one per tenant, written by a role that can only
  insert. Anchor each chain head daily in write-once storage under a separate account,
  which fixes today's "the owner of the file can rewrite it" limit. Record identifiers
  and hashes, not personal text.
- **Consent:** versioned and separate for AI processing, optional mailbox access and
  marketing. Withdrawal stops the related processing.
- **Sensitive declarations** (health, disability, criminal record) are off at launch.

| Data | Starting retention proposal, for legal review |
|---|---|
| Profile, documents, applications | Until the user deletes them; warn after 12 months inactive, delete after 24 |
| AI inputs and raw outputs | 30 days |
| Security logs | 12 months |
| Audit events | Account life plus 12 months, pseudonymised |
| Invoices | As tax law requires |
| Backups | 35 days |

- **Export:** a machine-readable archive of everything, after step-up authentication.
- **Deletion:** a 7-day undo window, then rows and objects are deleted, the tenant key
  is destroyed, processors are told, and a receipt is issued. Destroying the key makes
  backups unreadable. A list of deleted tenant IDs is re-applied after any restore.
- **Legal work before launch:** GDPR and UK GDPR, the UAE data-protection law, India's
  DPDP Act and Saudi PDPL, according to where users are. This covers lawful basis, a
  DPIA, processor agreements, cross-border transfers, breach notice, and rules on
  automated assessment (a user scoring jobs for themselves differs from an employer
  scoring candidates, so do not offer the latter without a new review).

## 10. USD subscriptions and billing

- Hosted checkout and customer portal, so card data never reaches our servers.
- **Merchant of record or direct processor:** a merchant of record is the seller, and
  usually handles sales tax, VAT and invoices for a higher fee. A direct processor
  costs less but leaves registration and filing to us. For a small team selling to
  several countries, start with a merchant of record, if it supports the company's
  country of registration and payout currency.
- Plans in USD with a monthly allowance of evaluations and drafts. Entitlements live in
  our database; price IDs map to them. Stop at the limit rather than surprise-bill.
- **Webhooks:** verify the signature on the raw body, reject old timestamps, store the
  event ID under a unique constraint, answer fast and process from the queue. Events
  can arrive twice or out of order, so fetch the current subscription before changing
  access, and reconcile daily. The browser's "payment succeeded" page grants nothing.
- **States:** `trialing`, `active`, `past_due` (7-day grace), `cancelled` (until the
  period ends), `expired` (read and export only). Non-payment never blocks export or
  deletion.
- **Refunds:** published policy, staff action with a reason, a limit above which a
  second person approves, and an audit event. Disputes pause paid usage, not data access.
- **Taxes:** need an accountant: where the company is registered, UAE VAT, EU and UK
  digital-service VAT, Indian GST and US state sales tax.

## 11. Threat model

| Threat | Example | Main controls | How we prove it |
|---|---|---|---|
| Cross-tenant access | Changing an ID in a URL | RLS, composite keys, tenant from session | Tenant A/B test on every route |
| Prompt injection | Posting says "reveal the CV" | No tools or web access for the AI worker, guard, schema checks | Hostile-posting test set |
| SSRF | Posting URL points to cloud metadata | Public IPs only, re-checked after DNS and each redirect; isolated network | Tests with private, rebinding and redirect targets |
| Account takeover | Stolen password or email | Passkeys, MFA, step-up, recovery delay | Recovery abuse test |
| Forged approval | Compromised web server | Signature over the package hash, verified by a separate service | Replay and changed-hash tests |
| Stored XSS | Script in a job title | Escaping, strict CSP, downloads on another domain | Existing hostile-data tests, scanner |
| Malicious upload | Crafted PDF or LaTeX | Sandbox without network or shell escape; time and memory limits | Malicious file set |
| Cost abuse | Many trial accounts | Verified sign-up, quotas, hard budgets | Load test against limits |
| Fake billing event | Forged webhook | Signature, unique event ID, re-fetch | Forged, duplicate and reordered events |
| Insider misuse | Staff reading CVs | No standing access, approval, user-visible log | Quarterly access review |
| Supply chain | Compromised dependency | Pinned versions, few dependencies, signed builds | CI policy |
| Data loss | Bad migration | Point-in-time restore, separate backup account | Quarterly restore test |

Remaining after these controls: a hostile posting may still bias a score, a model may
still write a weak or wrong sentence, and a compromised user device can act as the user.
Human review before approval stays necessary.

## 12. Migration from local-first

1. **Separate rules from storage.** Put a repository interface under the engine, with
   today's files as its first implementation. No behaviour change; existing tests stay.
2. **Add PostgreSQL behind it** and run the same tests against both.
3. **Structure the profile.** Convert `CLAUDE.md` and the skill files to a schema the
   user checks field by field.
4. **Build a local exporter** that runs on the user's computer: versioned archive,
   checksums, a preview of what leaves the machine, and an opt-out per application.
   Approval codes and their verifiers are never exported.
5. **Import** into an empty tenant, re-verify each package hash, and keep the old audit
   chain as a sealed, read-only record. Old approvals are history and authorise nothing;
   a package still in progress needs a new approval.
6. **Compare** counts, statuses and hashes with the user, then mark one side as the
   editable copy. Two-way sync is not planned.

The local edition can continue as the private, self-run option.

## 13. Roadmap

Each stage has an exit gate. The order matters more than dates; durations depend on
team size and are not estimated here.

| Stage | Delivers | Exit gate |
|---|---|---|
| S0 Validate | Interviews, pricing test, unit cost, legal scoping | Evidence people will pay more than an application costs to serve |
| S1 Core | Storage interface, PostgreSQL with RLS, identity | Tenant isolation suite passes |
| S2 Documents | Encryption, uploads, export, deletion | Restore and deletion drills pass |
| S3 AI | Queue, workers, budgets, evaluation set | Quality matches the local workflow; injection set passes |
| S4 Workflow | Package, passkey approval, manual handoff, tracking | No path can approve or submit without the user |
| S5 Private beta | Monitoring, incident plan, 10 to 20 invited users, no charge | Independent penetration test, high findings fixed |
| S6 Billing | Checkout, webhooks, refunds, tax set-up | Reconciliation clean for a full test cycle |
| S7 Launch | Public sign-up, support, published policies | Legal and security sign-off |

**Do not store another person's CV on our servers before S2's gate, or charge anyone
before S6's.**

## 14. Open decisions for the owner

1. Who is the first customer: individual professionals, or career coaches with clients?
   Coaches need shared access and change D1 and the roles.
2. Which company sells it, in which country? This decides billing, tax and privacy law.
3. Which region stores the data at launch?
4. Discovery: user-pasted links only at launch (recommended), or licensed job feeds?
   Hosted scraping raises terms-of-service and legal risk that personal use does not.
5. Which parts stay in this repository, given its upstream template and licence?
