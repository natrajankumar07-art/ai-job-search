"""The neon migration profile produces the same database as the standard profile, except for
an explicit, reviewed list of differences.

Two throwaway clusters are migrated side by side: a standard one, by a superuser, and a
managed-style one (backend/db/ephemeral.py, managed=True), by an owner without superuser
rights, like Neon's neondb_owner. Their catalogs (tables, columns, constraints, indexes,
row-level security, policies, functions and their source, ownership, every grant, roles,
memberships and role settings) are compared, and every difference must be one listed in
EXPECTED_DIFFERENCES. Run it with `python3 tests/test_backend_neon_profile.py --report` to
print the comparison.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

try:
    import psycopg
    from backend.db import ephemeral, migrate
    DEPS = ephemeral.available()
except ImportError:  # pragma: no cover
    DEPS = False

RUNTIME_ROLES = ("jobsearch_app", "jobsearch_app_login", "jobsearch_auth_login", "jobsearch_worker_login")
ROLES = RUNTIME_ROLES + ("jobsearch_auth_owner",)

QUERIES = {
    "relation": """
        SELECT c.relname, c.relkind, pg_get_userbyid(c.relowner), c.relrowsecurity, c.relforcerowsecurity
          FROM pg_class c WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r','p','v','m','S','f')
           AND c.relname <> 'schema_migrations'""",
    "relation_grant": """
        SELECT c.relname, coalesce(pg_get_userbyid(nullif(a.grantee, 0)), 'PUBLIC'), a.privilege_type, a.is_grantable
          FROM pg_class c, aclexplode(coalesce(c.relacl, acldefault('r', c.relowner))) a
         WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r','p','v','m','S','f')
           AND c.relname <> 'schema_migrations'""",
    "column": """
        SELECT c.relname, a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull,
               pg_get_expr(d.adbin, d.adrelid)
          FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
          LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
         WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r','p') AND a.attnum > 0
           AND NOT a.attisdropped AND c.relname <> 'schema_migrations'""",
    "column_grant": """
        SELECT c.relname, a.attname, coalesce(pg_get_userbyid(nullif(x.grantee, 0)), 'PUBLIC'), x.privilege_type
          FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid, aclexplode(a.attacl) x
         WHERE c.relnamespace = 'public'::regnamespace AND a.attacl IS NOT NULL""",
    "constraint": """
        SELECT c.relname, k.conname, pg_get_constraintdef(k.oid)
          FROM pg_constraint k JOIN pg_class c ON c.oid = k.conrelid
         WHERE c.relnamespace = 'public'::regnamespace AND c.relname <> 'schema_migrations'""",
    "index": """SELECT tablename, indexname, indexdef FROM pg_indexes
                 WHERE schemaname = 'public' AND tablename <> 'schema_migrations'""",
    "policy": """SELECT tablename, policyname, permissive, roles::text, cmd, qual, with_check
                   FROM pg_policies WHERE schemaname = 'public'""",
    "trigger": """SELECT c.relname, t.tgname, pg_get_triggerdef(t.oid) FROM pg_trigger t
                    JOIN pg_class c ON c.oid = t.tgrelid
                   WHERE c.relnamespace = 'public'::regnamespace AND NOT t.tgisinternal""",
    "function": """
        SELECT p.oid::regprocedure::text, pg_get_userbyid(p.proowner), p.prosecdef, p.provolatile,
               coalesce(p.proconfig, ARRAY[]::text[])::text, md5(p.prosrc)
          FROM pg_proc p WHERE p.pronamespace = 'public'::regnamespace""",
    "function_grant": """
        SELECT p.oid::regprocedure::text, coalesce(pg_get_userbyid(nullif(a.grantee, 0)), 'PUBLIC'), a.privilege_type
          FROM pg_proc p, aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) a
         WHERE p.pronamespace = 'public'::regnamespace""",
    "schema_grant": """
        SELECT coalesce(pg_get_userbyid(nullif(a.grantee, 0)), 'PUBLIC'), a.privilege_type
          FROM pg_namespace n, aclexplode(coalesce(n.nspacl, acldefault('n', n.nspowner))) a
         WHERE n.nspname = 'public'""",
    "role": """
        SELECT rolname, rolsuper, rolinherit, rolcreaterole, rolcreatedb, rolcanlogin, rolreplication, rolbypassrls
          FROM pg_roles WHERE rolname LIKE 'jobsearch\\_%'""",
    "membership": """
        SELECT u.rolname, r.rolname, m.admin_option, m.inherit_option, m.set_option,
               -- who granted it matters only for the creator's link (superuser = the implicit grant)
               CASE WHEN u.rolname LIKE 'jobsearch\\_%' THEN NULL ELSE g.rolsuper END
          FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.roleid JOIN pg_roles u ON u.oid = m.member
          JOIN pg_roles g ON g.oid = m.grantor
         WHERE r.rolname LIKE 'jobsearch\\_%' OR u.rolname LIKE 'jobsearch\\_%'""",
    "role_setting": """
        SELECT r.rolname, s.setconfig::text FROM pg_db_role_setting s JOIN pg_roles r ON r.oid = s.setrole
         WHERE r.rolname LIKE 'jobsearch\\_%'""",
    "catalog_function_execute": """
        SELECT r.rolname, p.proname, bool_or(has_function_privilege(r.oid, p.oid, 'EXECUTE'))
          FROM pg_proc p CROSS JOIN pg_roles r
         WHERE p.pronamespace = 'pg_catalog'::regnamespace
           AND (p.proname LIKE 'pg\\_%advisory\\_%' OR p.proname IN ('pg_terminate_backend', 'pg_cancel_backend'))
           AND r.rolname IN ('jobsearch_app','jobsearch_app_login','jobsearch_auth_login','jobsearch_worker_login')
         GROUP BY 1, 2""",
}

LOCK_TABLES = ("tenant_locks", "auth_rate_limit_buckets")
CHANGED_FUNCTIONS = ("app_tenant_lock(text,text)", "auth_rate_limit(text,integer,integer)")


def snapshot(dsn: str) -> dict[str, set[tuple]]:
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        out = {}
        for name, sql in QUERIES.items():
            cur.execute(sql)
            out[name] = {tuple(row) for row in cur.fetchall()}
        return out


def is_expected(kind: str, side: str, row: tuple) -> str | None:
    """Why a row present on only one side is an intended difference, or None."""
    if kind in ("relation", "relation_grant", "column", "constraint", "index") and side == "neon" \
            and row[0] in LOCK_TABLES:
        return "N-3: row-lock tables replace advisory locks (owned by jobsearch_auth_owner, no runtime grant)"
    if kind == "function" and row[0] in CHANGED_FUNCTIONS:
        return "N-3: same signature, owner, grants and search_path; the advisory lock is a row lock"
    if kind == "membership" and side == "neon" and row[0] == "postgres" and row[2:] == (True, False, False, True):
        return "PostgreSQL 16+: the non-superuser creator's ADMIN-only membership, irrevocable without a superuser"
    if kind == "role_setting" and side == "standard" and row[1] == "{track_activities=off}":
        return "N-1: superuser-only setting; replaced by server-side parameter binding (psycopg 3)"
    if kind == "catalog_function_execute" and row[1].startswith("pg_") and "advisory" in row[1]:
        return "N-3: cannot be revoked without a superuser; nothing the application waits on uses it"
    if kind == "catalog_function_execute" and row[1] in ("pg_terminate_backend", "pg_cancel_backend"):
        return "N-4: KNOWN LIMITATION, cannot be revoked without a superuser (same-login backends only)"
    return None


def compare(standard: dict, neon: dict):
    expected, unexpected = [], []
    for kind in QUERIES:
        for side, rows in (("standard", standard[kind] - neon[kind]), ("neon", neon[kind] - standard[kind])):
            for row in sorted(rows, key=repr):
                reason = is_expected(kind, side, row)
                (expected if reason else unexpected).append((kind, side, row, reason))
    return expected, unexpected


def migrated_snapshots():
    standard = ephemeral.EphemeralPostgres(port=54341, managed=False).start()
    managed = ephemeral.EphemeralPostgres(port=54342, managed=True).start()
    try:
        results = {}
        for name, pg, profile in (("standard", standard, "standard"), ("neon", managed, "neon")):
            dsn = pg.create_database("compare")
            with psycopg.connect(dsn) as conn:
                if pg.managed:  # the migration really runs without superuser rights
                    assert conn.execute("SELECT current_setting('is_superuser')").fetchone()[0] == "off"
                migrate.migrate(conn, profile=profile)
            results[name] = snapshot(dsn)
        return results["standard"], results["neon"]
    finally:
        standard.stop()
        managed.stop()


@unittest.skipUnless(DEPS, "needs psycopg and PostgreSQL server binaries")
class NeonProfileEquivalenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.standard, cls.neon = migrated_snapshots()
        cls.expected, cls.unexpected = compare(cls.standard, cls.neon)

    def test_only_reviewed_differences(self):
        self.assertEqual([(k, s, r) for k, s, r, _ in self.unexpected], [])

    def test_every_listed_difference_actually_occurs(self):
        reasons = {reason.split(":")[0] for *_, reason in self.expected}
        self.assertTrue({"N-1", "N-3", "N-4", "PostgreSQL 16+"} <= reasons, reasons)

    def test_security_invariants_hold_on_both(self):
        for name, snap in (("standard", self.standard), ("neon", self.neon)):
            with self.subTest(profile=name):
                tables = {r[0]: r for r in snap["relation"] if r[1] == "r"}
                for table in ("organizations", "organization_members", "candidate_profiles", "background_jobs",
                              "audit_events", "usage_records"):
                    self.assertTrue(tables[table][3] and tables[table][4], f"{table}: RLS enabled and forced")
                for fn in (r for r in snap["function"] if r[2]):  # every SECURITY DEFINER function
                    self.assertEqual(fn[1], "jobsearch_auth_owner", fn[0])
                    self.assertIn("search_path=pg_catalog, public, pg_temp", fn[4], fn[0])
                self.assertFalse({r for r in snap["role"] if r[1] or r[7] and r[0] != "jobsearch_auth_owner"})
                self.assertFalse({r for r in snap["role_setting"] if name == "neon"})
                memberships = {(r[0], r[1]) for r in snap["membership"]
                               if r[0].startswith("jobsearch_") and (r[3] or r[4])}
                self.assertEqual(memberships, {("jobsearch_app_login", "jobsearch_app")})
                # The application role reaches the lock tables only through the trusted functions.
                self.assertFalse({r for r in snap["relation_grant"] if r[0] in LOCK_TABLES and r[1] in RUNTIME_ROLES})


class NeonVariantFilesTests(unittest.TestCase):
    """The generated variants are exactly the originals plus the listed edits."""

    def test_committed_variants_match_the_generator(self):
        from backend.db import neon_variants
        built = neon_variants.build()
        self.assertEqual(sorted(built), ["0005_trusted_auth_boundary.sql", "0006_tenant_context_integrity.sql",
                                         "0007_bound_tenant_capabilities.sql", "0011_reissue_activation.sql"])
        for name, text in built.items():
            with self.subTest(name=name):
                self.assertEqual((neon_variants.MIGRATIONS / "neon" / name).read_text(), text)

    def test_every_variant_replaces_an_existing_original(self):
        from backend.db import migrate as m
        variants = [x for x in m.discover(profile="neon") if x.variant]
        self.assertEqual([x.version for x in variants], [5, 6, 7, 8, 9, 11])
        self.assertEqual([x.version for x in m.discover(profile="neon")], [x.version for x in m.discover()])


def report() -> None:
    standard, neon = migrated_snapshots()
    expected, unexpected = compare(standard, neon)
    print(f"Catalog rows compared: standard {sum(map(len, standard.values()))}, neon {sum(map(len, neon.values()))}")
    print(f"Identical: {sum(len(standard[k] & neon[k]) for k in QUERIES)}")
    print(f"\nIntended differences ({len(expected)}):")
    for kind, side, row, reason in expected:
        print(f"  [{kind}] only in {side}: {row}\n      -> {reason}")
    print(f"\nUnexpected differences: {len(unexpected)}")
    for kind, side, row, _ in unexpected:
        print(f"  [{kind}] only in {side}: {row}")


if __name__ == "__main__":
    if "--report" in sys.argv:
        report()
    else:
        unittest.main()
