"""Run the demo journey over real HTTP: sign in, run the agent, approve, check the audit chain.

Starts a throwaway PostgreSQL (real migrations, restricted logins) and the real API under
uvicorn on 127.0.0.1, then removes both. Accounts, jobs and candidate are synthetic.
Run from the repo root: python3 docs/competition/demo_journey.py
"""
import secrets
import sys
import threading
import time
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import httpx  # noqa: E402
import psycopg2  # noqa: E402
import uvicorn  # noqa: E402

from backend.api import app as api_module  # noqa: E402
from backend.api.auth import SessionAuthenticator, new_session_token  # noqa: E402
from backend.app.db import Database  # noqa: E402
from backend.db import ephemeral, migrate  # noqa: E402
from dashboard.agent import CANDIDATE  # noqa: E402

PORT = 8765
BASE = f"http://127.0.0.1:{PORT}/api/v1"
SITE = "http://127.0.0.1:4321"  # stands in for the website's origin
GOAL = "AI roles in Dubai. Exclude sales and night shifts"


def step(label, ok, detail=""):
    print(f"{'PASS' if ok else 'FAIL'}  {label}{': ' + str(detail) if detail != '' else ''}")
    if not ok:
        raise SystemExit(1)


def account(name):
    """Register, activate and sign in. The activation token is injected: no email provider exists."""
    email, password, token = f"{name}@example.test", secrets.token_urlsafe(18), new_session_token()
    http = httpx.Client(headers={"origin": SITE}, timeout=20)
    with patch.object(api_module, "new_session_token", return_value=token):
        registered = http.post(f"{BASE}/auth/register", json={"email": email, "display_name": name, "password": password})
    activated = http.post(f"{BASE}/auth/activate", json={"token": token})
    login = http.post(f"{BASE}/auth/login", json={"email": email, "password": password})
    step(f"{name}: register, activate, sign in", (registered.status_code, activated.status_code, login.status_code) == (202, 200, 200))
    http.headers["x-csrf-token"] = http.get(f"{BASE}/auth/csrf").json()["csrf_token"]
    http.headers["x-organization-id"] = login.json()["organizations"][0]["organization_id"]
    return http


def journey(make_admin):
    anonymous = httpx.post(f"{BASE}/agent/runs", json={"goal": GOAL})
    step("agent refuses a caller who is not signed in", anonymous.status_code == 401)
    one, two = account("candidate-one"), account("candidate-two")
    step("without a saved profile the agent does not score", one.post(f"{BASE}/agent/runs", json={"goal": GOAL}).status_code == 409)
    save = lambda who, data: who.post(f"{BASE}/candidate-profiles", json={
        "display_name": "Synthetic", "data": data, "is_synthetic": True}).status_code
    step("both candidates save a profile", {save(one, CANDIDATE), save(two, {"skills": ["Python", "PyTorch", "MLOps", "Kubernetes"], "years": 4})} == {201})
    run = one.post(f"{BASE}/agent/runs", json={"goal": GOAL}).json()
    top = run["results"][0]
    step("agent run", bool(run["synthetic_data"]) and not run["llm_used"], f"{len(run['results'])} ranked, {run['excluded']} excluded")
    for x in run["exclusions"]:
        print(f"      exclusion {x['term']!r}: {'removed ' + str(x['removed']) if x['enforced'] else 'cannot be checked, user is told'}")
    for r in run["results"][:3]:
        print(f"      {r['score']:>3}  {r['band']}: {r['job']['title']} | missing: {', '.join(r['missing']) or 'none'}")
    engineer = two.post(f"{BASE}/agent/runs", json={}).json()["results"][0]
    step("the second candidate is scored on their own profile", engineer["job"]["id"] == "j04", engineer["job"]["title"])
    filtered = one.post(f"{BASE}/agent/runs", json={"goal": "AI", "location": "Remote", "employment_type": "Contract"}).json()
    step("location and type filters", {(r["job"]["location"], r["job"]["employment_type"]) for r in filtered["results"]} == {("Remote", "Contract")})
    approve = one.post(f"{BASE}/agent/decisions", json={"job_id": top["job"]["id"], "decision": "approved"})
    step("approve the top match", approve.status_code == 201, approve.json().get("result"))
    other = run["results"][1]["job"]["id"]
    step("decline the second", one.post(f"{BASE}/agent/decisions", json={"job_id": other, "decision": "declined"}).status_code == 201)
    step("a weak match cannot be approved", one.post(f"{BASE}/agent/decisions", json={"job_id": "j10", "decision": "approved"}).status_code == 409)
    items = one.get(f"{BASE}/agent/decisions").json()["items"]
    step("decision history, with audit numbers", [i["decision"] for i in items] == ["declined", "approved"],
         [i["audit_seq"] for i in items])
    step("the full audit log is closed to a candidate", one.get(f"{BASE}/audit-events").status_code == 403)
    make_admin(one.headers["x-organization-id"])  # set directly in the throwaway database
    actions = [e["action"] for e in one.get(f"{BASE}/audit-events").json()["items"]]
    step("as organization admin: audit events recorded", {"agent.decision_approved", "agent.decision_declined"} <= set(actions))
    step("audit chain verifies", one.get(f"{BASE}/audit-events/verify").json()["ok"] is True)
    step("the other account sees none of it", two.get(f"{BASE}/agent/decisions").json()["items"] == [])
    forged = two.get(f"{BASE}/agent/decisions", headers={"x-organization-id": one.headers["x-organization-id"]})
    step("the other account cannot name this organization", forged.status_code == 403)
    step("a forged CSRF token is refused", one.post(f"{BASE}/agent/runs", json={}, headers={"x-csrf-token": "x"}).status_code == 403)
    step("another website is refused", one.post(f"{BASE}/agent/runs", json={}, headers={"origin": "https://evil.test"}).status_code == 403)
    step("sign out", one.post(f"{BASE}/auth/logout").status_code == 200)
    step("the session is dead after sign-out", one.get(f"{BASE}/agent/decisions").status_code == 401)


def main():
    pg = ephemeral.EphemeralPostgres().start()
    db = server = None
    try:
        dsn = pg.create_database("demo")
        conn = psycopg2.connect(dsn)
        migrate.migrate(conn)
        conn.close()
        login = lambda role: dsn.replace("user=postgres", f"user=jobsearch_{role}_login")
        db = Database(login("app"), auth_dsn=login("auth"), worker_dsn=login("worker"), verify_logins=True)
        app = api_module.create_app(db, authenticator=SessionAuthenticator(), environment="development",
                                    password_registration=True, web_origin=SITE)
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=PORT, log_level="warning"))
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        while not server.started and thread.is_alive():
            time.sleep(0.05)

        def make_admin(org):
            with psycopg2.connect(dsn) as owner, owner.cursor() as cur:
                cur.execute("UPDATE organization_members SET app_role='organization_admin' WHERE org_id=%s", (org,))
            owner.close()

        journey(make_admin)
    finally:
        if server:
            server.should_exit = True
            thread.join(10)
        if db:
            db.close()
        pg.stop()


if __name__ == "__main__":
    main()
