"""Generates the neon-profile variants of migrations 0005, 0006, 0007 and 0011 from the
originals, by exact text edits: each anchor must occur exactly once, or generation fails.
0008 and 0009 are written by hand (see migrations/neon/README.md).

    python3 -m backend.db.neon_variants --check   # the committed files match the generator
    python3 -m backend.db.neon_variants --write   # regenerate them
"""

from __future__ import annotations

import sys
from pathlib import Path

MIGRATIONS = Path(__file__).resolve().parent / "migrations"

GRANT = """-- neon: a migration role without superuser may change an object's owner to
-- jobsearch_auth_owner, or replace or drop an object that role owns, only while it is a
-- member of that role. Granted here for this migration only and revoked below; the
-- final check refuses to finish while it remains.
GRANT jobsearch_auth_owner TO CURRENT_USER WITH INHERIT TRUE, SET TRUE;
"""
REVOKE = """-- neon: end of the temporary membership granted above.
REVOKE jobsearch_auth_owner FROM CURRENT_USER;
"""
NO_TEMP = """    -- neon: the temporary membership must be gone before this migration commits.
    IF EXISTS (SELECT 1 FROM pg_auth_members m
                WHERE m.roleid = 'jobsearch_auth_owner'::regrole AND m.member = CURRENT_USER::regrole
                  AND (m.inherit_option OR m.set_option)) THEN
        RAISE EXCEPTION 'the migration role still holds a usable membership in jobsearch_auth_owner';
    END IF;
"""
# The one membership PostgreSQL 16+ always leaves when a non-superuser creates a role:
# its creator, with ADMIN OPTION only (no INHERIT, no SET), granted by the bootstrap
# superuser. It cannot be revoked without a superuser. Only the migration role itself
# (CURRENT_USER) is accepted, and never a runtime role.
CREATOR_EDGE = """(m.member = CURRENT_USER::regrole AND m.admin_option AND NOT m.inherit_option
                    AND NOT m.set_option AND (SELECT g.rolsuper FROM pg_roles g WHERE g.oid = m.grantor))"""

def header(note):
    return ("-- NEON PROFILE VARIANT of the migration of the same name in ../ (see README.md).\n"
            "-- Applied instead of the original only by `migrate.py --profile neon`, by a migration\n"
            f"-- role without superuser (Neon's neondb_owner). {note}\n--\n")

def edit(text, old, new, count=1):
    found = text.count(old)
    if found != count:
        raise ValueError(f"anchor found {found} times, expected {count}: {old[:70]!r}")
    return text.replace(old, new)



# The edits, file by file. Run by build() with M = the migrations folder and OUT = {}.
STEPS = r'''
# 0005 ---------------------------------------------------------------------------------
s = (M / "0005_trusted_auth_boundary.sql").read_text()
s = header("Differences: a temporary SET/INHERIT membership in\n-- jobsearch_auth_owner around the ownership changes, and a check that it is gone.") + s
s = edit(s, "GRANT jobsearch_app TO jobsearch_app_login;\n", GRANT + "\nGRANT jobsearch_app TO jobsearch_app_login;\n")
s = edit(s, """DO $$
BEGIN
    IF pg_has_role('jobsearch_app', 'jobsearch_auth_login', 'MEMBER')""", REVOKE + """
DO $$
BEGIN
    IF pg_has_role('jobsearch_app', 'jobsearch_auth_login', 'MEMBER')""")
s = edit(s, """        RAISE EXCEPTION 'application roles must not inherit trusted authentication privileges';
    END IF;
""", """        RAISE EXCEPTION 'application roles must not inherit trusted authentication privileges';
    END IF;
""" + NO_TEMP)
OUT["0005_trusted_auth_boundary.sql"] = s

# 0006 ---------------------------------------------------------------------------------
s = (M / "0006_tenant_context_integrity.sql").read_text()
s = header("Differences: the membership check also accepts the creator's\n-- ADMIN-only membership that PostgreSQL 16+ leaves on every role a non-superuser creates,\n-- and a temporary SET/INHERIT membership in jobsearch_auth_owner around the ownership changes.") + s
s = edit(s, """          AND NOT (m.member = app_login_oid AND m.roleid = app_oid)
    ) THEN
        RAISE EXCEPTION 'unexpected membership involving a Phase 3 database role';""",
"""          AND NOT (m.member = app_login_oid AND m.roleid = app_oid)
          -- neon: the creator's irrevocable ADMIN-only membership, and nothing else.
          AND NOT (m.roleid IN (app_oid, app_login_oid, auth_login_oid, auth_owner_oid)
                   AND """ + CREATOR_EDGE + """)
    ) THEN
        RAISE EXCEPTION 'unexpected membership involving a Phase 3 database role';""")
s = edit(s, "GRANT USAGE, CREATE ON SCHEMA public TO jobsearch_auth_owner;\n",
         GRANT + "GRANT USAGE, CREATE ON SCHEMA public TO jobsearch_auth_owner;\n")
s += "\n" + REVOKE + "\nDO $$\nBEGIN\n" + NO_TEMP + "END $$;\n"
OUT["0006_tenant_context_integrity.sql"] = s

# 0007 ---------------------------------------------------------------------------------
s = (M / "0007_bound_tenant_capabilities.sql").read_text()
s = header("Differences: the membership check also accepts the creator's\n-- ADMIN-only membership (as in the neon 0006), a temporary SET/INHERIT membership in\n-- jobsearch_auth_owner and CREATE on the schema while objects it owns are dropped, replaced\n-- and re-owned, and a check that the membership is gone.") + s
s = edit(s, """          AND NOT (m.member = 'jobsearch_app_login'::regrole AND m.roleid = 'jobsearch_app'::regrole)
    ) THEN""", """          AND NOT (m.member = 'jobsearch_app_login'::regrole AND m.roleid = 'jobsearch_app'::regrole)
          -- neon: the creator's irrevocable ADMIN-only membership, and nothing else.
          AND NOT (m.roleid IN (SELECT oid FROM pg_roles WHERE rolname IN ('jobsearch_app', 'jobsearch_app_login',
                       'jobsearch_auth_login', 'jobsearch_worker_login', 'jobsearch_auth_owner'))
                   AND """ + CREATOR_EDGE + """)
    ) THEN""")
s = edit(s, "-- --- retire the bearer-capability functions and the development issuer -----------------\n",
         GRANT + "GRANT USAGE, CREATE ON SCHEMA public TO jobsearch_auth_owner;\n\n"
         "-- --- retire the bearer-capability functions and the development issuer -----------------\n")
s = edit(s, "ALTER FUNCTION worker_issue_tenant_context(uuid, integer, xid8) OWNER TO jobsearch_auth_owner;\n",
         "ALTER FUNCTION worker_issue_tenant_context(uuid, integer, xid8) OWNER TO jobsearch_auth_owner;\n"
         "REVOKE CREATE ON SCHEMA public FROM jobsearch_auth_owner;\n")
s = edit(s, "-- --- final assertions ----", REVOKE + "\n-- --- final assertions ----")
s = edit(s, """        RAISE EXCEPTION 'runtime roles must not access auth_tenant_contexts directly';
    END IF;
""", """        RAISE EXCEPTION 'runtime roles must not access auth_tenant_contexts directly';
    END IF;
""" + NO_TEMP)
OUT["0007_bound_tenant_capabilities.sql"] = s

# 0011 ---------------------------------------------------------------------------------
s = (M / "0011_reissue_activation.sql").read_text()
s = header("Differences: a temporary SET/INHERIT membership in\n-- jobsearch_auth_owner and CREATE on the schema around the ownership change, and a check\n-- that the membership is gone.") + s
s = edit(s, "CREATE FUNCTION auth_reissue_activation(", GRANT + "GRANT USAGE, CREATE ON SCHEMA public TO jobsearch_auth_owner;\n\nCREATE FUNCTION auth_reissue_activation(")
s = edit(s, "-- Fail the migration unless the result is exactly as intended.\n",
         "REVOKE CREATE ON SCHEMA public FROM jobsearch_auth_owner;\n" + REVOKE + "\n-- Fail the migration unless the result is exactly as intended.\n")
s = edit(s, """        RAISE EXCEPTION 'auth_reissue_activation has unexpected grantees: %', coalesce(bad, 'jobsearch_auth_login is missing');
    END IF;
""", """        RAISE EXCEPTION 'auth_reissue_activation has unexpected grantees: %', coalesce(bad, 'jobsearch_auth_login is missing');
    END IF;
""" + NO_TEMP)
OUT["0011_reissue_activation.sql"] = s
'''


def build(folder: Path = MIGRATIONS) -> dict[str, str]:
    """The variant files, by name, generated from the originals in folder."""
    scope = {"M": folder, "OUT": {}, "edit": edit, "header": header, "GRANT": GRANT, "REVOKE": REVOKE,
             "NO_TEMP": NO_TEMP, "CREATOR_EDGE": CREATOR_EDGE}
    exec(compile(STEPS, "neon_variants.STEPS", "exec"), scope)  # noqa: S102 - our own constant text
    return scope["OUT"]


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv not in (["--check"], ["--write"]):
        print(__doc__, file=sys.stderr)
        return 2
    built = build()
    if argv == ["--write"]:
        for name, text in built.items():
            (MIGRATIONS / "neon" / name).write_text(text)
        print("wrote " + ", ".join(sorted(built)))
        return 0
    stale = [n for n, t in built.items() if (MIGRATIONS / "neon" / n).read_text() != t]
    if stale:
        print("neon variants differ from the generator: " + ", ".join(stale), file=sys.stderr)
        return 1
    print("neon variants match the generator: " + ", ".join(sorted(built)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
