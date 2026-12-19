# Create AI Agents Championship: submission pack (draft)

Source: the official Submission Guide PDF. **Portal closes 4 January 2027.**
`[KUMAR]` marks facts only the founder can supply. Never fill one with an invented answer.

## Status of the four parts

| Part | Guide's requirement | Status |
|---|---|---|
| Prototype | Link, access or controlled demo that judges can use until the Championship ends | Agent and API work locally; no public host yet |
| Pitch deck | 12 slides plus cover and closing, demo embedded on slide 4 | Draft deck built, 14 slides; amber boxes need your facts |
| Demo video | Max 2 min, real screen recording, participant in a corner webcam overlay | Script ready; needs recording |
| Pitch video | Max 6 min (2 demo + 4 pitch), face visible throughout, 1080p, unlisted link | `[KUMAR]` records |

## Agent Card

1. **Task:** turn a job-search goal into a ranked, explained shortlist that waits for the candidate's decision.
2. **Trigger:** the candidate submits a goal, with optional keyword, location and employment-type filters.
3. **Workflow:** parse priorities and exclusions; search; remove excluded jobs; score each job; rank; explain with skill gaps; propose an action; wait for approval; record the decision.
4. **Tools:** `parse_goal`, `search_jobs`, `evaluate_job`, `record_decision`. Python API, PostgreSQL. No LLM is called in this workflow.
5. **Data:** 10 synthetic jobs and one synthetic candidate.
6. **Shape:** one agent.
7. **Human approval:** every proposed action. Weak matches cannot be approved at all.
8. **When unsure:** an exclusion it cannot enforce is reported to the user; an empty search is widened and labelled, without bringing excluded jobs back.
9. **Data handling:** tenant isolation by PostgreSQL row-level security, hashed session tokens, Argon2 password hashes, append-only hash-chained audit log. Self-service account deletion is not built.
10. **Cost per task:** model usage USD 0 (no model call). Hosting cost: not measured, no host yet.
11. **Built:** goal parsing, filters, scoring, explanations, approval, audit trail, accounts and sessions. **Planned:** live job sources, use of the candidate's own profile, real application drafts after approval.
12. **Limits:** synthetic jobs only; skills match by exact name; English goals only; approvals are simulated; nothing is submitted to employers.
13. **Links:** `[after hosting]`

## Evidence (measured, reproducible with `agent_eval.py`)

| Test | Result |
|---|---|
| First run, 20 goals | 17 passed, 3 failed |
| What broke | "Sales is a deal-breaker", "anything but engineering" and "nothing in Saudi Arabia" were ignored without telling the user |
| After the fix, 8 new goals | 5 passed, 3 failed |
| After the second fix, all 28 goals | 28 passed. All are now known cases, so this is not an accuracy claim |
| Agent run time | About 1 ms median, 10 synthetic jobs, 200 local runs |
| Demo journey over HTTP | Every step passed: sign-in, run, approve, decline, audit, tenant isolation, CSRF (`demo_journey.py`) |
| Full automated suite | 1,513 passed, 46 skipped, 0 failed |

Not measured: time saved against a manual search, user outcomes, hosting cost.

## Slides

| Slide | Content | Still needed |
|---|---|---|
| Cover | AI Job Search OS. "Stop applying randomly. Start managing your career strategically." | |
| 1 Concept | Career workspace for professionals; the agent does the shortlisting and shows its reasoning | |
| 2 Problem | Candidates sift many postings by hand and cannot see why a tool ranks a job | `[KUMAR]` evidence: interviews or cited research |
| 3 Customers | User and payer: professionals changing roles, UAE/GCC first | `[KUMAR]` persona; sourced TAM, SAM, SOM |
| 4 Demo | Workflow diagram and the 2-minute video | Video |
| 5 Safety | Website, API, agent, PostgreSQL; approval point marked | Diagram |
| 6 Metrics | Evidence table above, failures included | Hosting cost; timed manual comparison |
| 7 Validation | | `[KUMAR]` real user conversations and what changed |
| 8 Competition | Differences: visible formula, enforced exclusions, approval before action | Checked comparison with 2-3 named products |
| 9 Revenue | Website lists a Pro plan at USD 19 a month; no payment is collected | Confirm pricing; unit costs |
| 10 Go-to-market | | `[KUMAR]` first channels and budget |
| 11 Roadmap | Live job source; agent on the candidate's own profile; pilot | `[KUMAR]` dates |
| 12 Founder | | `[KUMAR]` story, photo, how gaps are covered |
| Close | Link or QR to the prototype | Public link |

Scripts for both videos: `PITCH_SCRIPT.md`. Deck: `AI_Job_Search_OS_pitch.pptx` (built by `build_deck.py`).

## Before submitting

- Ask the organisers about originality: the repository began from an MIT-licensed template. The agent, dashboard and backend were written for this project.
- The portal's final published instructions override this file.
