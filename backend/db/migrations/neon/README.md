# Neon migration profile

PostgreSQL services without superuser access, such as Neon, cannot run migrations
0005–0009 as written: those steps change ownership to `jobsearch_auth_owner`, set the
superuser-only `track_activities`, and revoke built-in function grants. This folder holds
the **neon profile**: a replacement file for each of those steps, and for 0011, which also
changes ownership. Every other migration is shared, and the files in `../` are unchanged,
so superuser-managed PostgreSQL keeps using them exactly as before.

```
python3 -m backend.db.migrate --profile neon --status   # DATABASE_URL = the owner (neondb_owner)
python3 -m backend.db.migrate --profile neon
```

The API, the worker and the test harness read the same choice from `BACKEND_DB_PROFILE`
(`standard` by default, or `neon`). A variant is recorded as `<name>@neon` with its own
checksum, so a database migrated under one profile refuses to be migrated under the other,
and `backend/app/db.py` refuses connections whose role settings do not match the profile.

## What each variant changes

| File | Change from the original |
|---|---|
| `0005_trusted_auth_boundary.sql` | The migration role takes a temporary membership (INHERIT, SET) in `jobsearch_auth_owner` around the ownership changes, revokes it at the end, and a final check refuses to commit while it remains. |
| `0006_tenant_context_integrity.sql` | As 0005, and the membership check also accepts the one membership PostgreSQL 16+ always leaves when a non-superuser creates a role: its creator, ADMIN OPTION only (no INHERIT, no SET), granted by the bootstrap superuser. It cannot be revoked without a superuser. Only the migration role itself is accepted, never a runtime role. |
| `0007_bound_tenant_capabilities.sql` | As 0006, plus CREATE on the schema for `jobsearch_auth_owner` while objects are dropped, replaced and re-owned. |
| `0008_runtime_login_hardening.sql` | Rewritten; see N-1 to N-3 below. |
| `0009_job_update_and_signal_limits.sql` | N-5 (the restrictive job-update policy) is kept, identical. N-4 is not reproduced: the known limitation below. |
| `0011_reissue_activation.sql` | As 0005. |

`0005`–`0007` and `0011` are generated from the originals by exact, checked text edits
(each anchor must match once), so the differences are only the ones listed. Review them
with `diff -u ../0006_tenant_context_integrity.sql 0006_tenant_context_integrity.sql`.

## How each guarantee is kept

| Guarantee | Standard profile | Neon profile |
|---|---|---|
| Forced row-level security, tenant isolation, bound tenant capabilities | 0002, 0006, 0007 | Identical policies, functions and grants |
| Separate app, auth and worker logins; restricted runtime permissions | 0005, 0007 | Identical roles, attributes and grants |
| Trusted `SECURITY DEFINER` functions owned by `jobsearch_auth_owner`, fixed `search_path`, exact grants | 0005–0009 | Identical; ownership changed under a temporary membership that is revoked and checked |
| N-1: tenant data never readable in `pg_stat_activity` by another backend of the same login | `track_activities=off` on every runtime login | `track_activities` cannot be set without a superuser. The driver (psycopg 3) sends parameter values separately from the SQL text, so the activity view shows `$1` placeholders, never values. Tested on both profiles. |
| N-2: a login that sets its own role defaults is refused | Expected settings: exactly `track_activities=off` | Expected settings: none at all. Any other value fails closed, as before. |
| N-3: no login can stall another tenant through a lock | EXECUTE on advisory-lock functions revoked from PUBLIC | The revoke is impossible. Instead, nothing the application waits on is an advisory lock: `app_tenant_lock` and `auth_rate_limit` take row locks in `tenant_locks` and `auth_rate_limit_buckets`, which belong to `jobsearch_auth_owner` and are unreadable to every runtime role. The migration runner locks `schema_migrations`. A final check refuses any function that still calls an advisory-lock function. |
| N-4: a login cannot cancel or end other backends | EXECUTE on `pg_cancel_backend`/`pg_terminate_backend` revoked from PUBLIC | **Known limitation.** See below. |
| N-5: only the worker holding a job may update it | 0009 | Identical |

## Known limitation (N-4)

Without a superuser, EXECUTE on `pg_cancel_backend` and `pg_terminate_backend` cannot be
revoked from PUBLIC. PostgreSQL still allows a role to signal only backends of a role whose
privileges it has, so a runtime login can cancel or disconnect **other connections of the
same login** (for example, one API connection ending another), and none of any other login.
It exposes no data and needs SQL execution as a runtime login in the first place, but it is
an availability risk that the standard profile does not have. The test
`BackendSignalTests` asserts this exact boundary on the neon profile.

Two caveats in `backend/README.md` apply as before: runtime logins cannot be confined to one
database without `pg_hba.conf`, and a login can change its own password (Neon offers no
certificate login for custom roles).

## Evidence

* `tests/test_backend_neon_profile.py` migrates a superuser cluster with the standard
  profile and a managed-style cluster (owner without superuser) with the neon profile, then
  compares tables, columns, constraints, indexes, row-level security, policies, triggers,
  functions (source, owner, `SECURITY DEFINER`, settings), every grant, roles, memberships
  and role settings. Every difference must be in its reviewed list; on 2026-12-20: 754
  identical catalog rows, 145 intended differences in the four categories above, 0
  unexpected. `python3 tests/test_backend_neon_profile.py --report` prints them.
* The whole backend suite runs on both profiles (`BACKEND_DB_PROFILE=neon` makes the test
  clusters managed-style, so every migration and test runs without superuser rights).
* `tests/test_backend_pooler.py` runs the API through PgBouncer in transaction mode, as
  Neon's pooled endpoint does.

Tested locally on PostgreSQL 16; Neon runs PostgreSQL 18. Run `--status` and the readiness
check against Neon before relying on it.

## Credentials

| Variable | Login | Used by | Neon endpoint |
|---|---|---|---|
| `DATABASE_URL` | `neondb_owner` | Migrations only. Never in Vercel or the worker. | direct |
| `APP_DATABASE_URL` | `jobsearch_app_login` | API, worker | pooled (API), direct (worker) |
| `AUTH_DATABASE_URL` | `jobsearch_auth_login` | API only | pooled |
| `WORKER_DATABASE_URL` | `jobsearch_worker_login` | Worker only | direct (the lease lives in one session) |

Migrations create the logins without passwords. Set each password as a SCRAM verifier
computed on your own computer, so that the password itself never reaches the SQL editor's
history, and always connect with `sslmode=require`.
