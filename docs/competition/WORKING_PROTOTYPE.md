# Working prototype: how to run and demonstrate it

The primary demo is the **candidate workspace** (`dashboard/workspace.py`): server-rendered pages in which every
operation calls the real API and PostgreSQL. All jobs, accounts and candidate profiles are synthetic.

## Start

Needs Python 3.12+ and the PostgreSQL 16 programs (`initdb`, `pg_ctl`) on `PATH`.

```bash
python3 -m venv .venv && .venv/bin/pip install -r backend/requirements.txt
.venv/bin/python dashboard/workspace.py          # http://127.0.0.1:8770
```

The terminal prints three synthetic accounts with passwords generated for that run. Ctrl+C stops the server and
deletes its database, so each start is a clean demo. Saved decisions last for the run, across sign-outs.

## Demo procedure (about 3 minutes)

1. Open <http://127.0.0.1:8770>. Signed out, every page leads to **Sign in**.
2. Sign in as `candidate@example.test`. Open **Profile**: the skills, experience and preferences the agent scores with. They can be edited here.
3. Open **Agent**, enter `AI roles in Dubai. Exclude sales and night shifts` and run it.
   Expect 12 jobs searched, 11 matched, 1 removed, and a note that "night shifts" could not be checked.
4. Scroll to **Excluded jobs**: the sales role, with the reason.
5. Open **AI Transformation Manager** for the explanation and score breakdown. **Approve** it.
6. Go back to **Agent**, run again and **Reject** Founder's Office Associate. **Decisions** lists both.
7. Open **Audit log**: refused, administrators only. Sign out.
8. Sign in as `other@example.test`: no decisions, because it is a separate organization, and a machine learning engineer's
   profile. Run the agent with an empty goal: **Machine Learning Engineer** now ranks first.
9. Sign in as `admin@example.test`: **Audit log** shows both events and that the hash chain is intact.

## Limits to state openly

- Skills are matched by exact name, so a profile must use the posting's wording.
- Exclusions are judged by fixed word rules on the job's responsibilities, title and category.
- Scoring is a fixed formula. No LLM is called.
- Approval saves a decision. No application is prepared or sent.
- Registration is closed: there is no verification email service. The launcher creates the accounts.
- It runs on this computer over HTTP only. The B12 website is a separate preview and is not connected to it.

## Tests

```bash
BACKEND_PLATFORM_TESTS_REQUIRED=1 .venv/bin/python -m unittest tests.test_workspace
```
