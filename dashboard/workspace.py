"""Candidate workspace: server-rendered pages over the real backend API, on one origin.

Run:  python3 dashboard/workspace.py        (needs backend/requirements.txt and PostgreSQL binaries)

Every page calls /api/v1 in-process with the browser's own session, so the API alone decides
who is signed in, which organization they see and what their role allows. No score, record or
permission is decided here. The launcher starts a throwaway PostgreSQL with synthetic accounts,
listens on 127.0.0.1 only, and deletes the database when it stops.
"""

from __future__ import annotations

import argparse
import secrets
import signal
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlencode

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx  # noqa: E402
from starlette.applications import Starlette  # noqa: E402
from starlette.middleware import Middleware  # noqa: E402
from starlette.middleware.trustedhost import TrustedHostMiddleware  # noqa: E402
from starlette.responses import HTMLResponse, RedirectResponse, Response  # noqa: E402
from starlette.routing import Mount, Route  # noqa: E402

from dashboard import views  # noqa: E402
from dashboard.agent_views import band, bar, meter, reasons, select  # noqa: E402
from dashboard.server import SECURITY_HEADERS  # noqa: E402
from dashboard.views import badge, e, form, table  # noqa: E402

NAV = [("/", "Agent"), ("/decisions", "Decisions"), ("/profile", "Profile"), ("/audit", "Audit log")]
FOOTER = "Prototype on synthetic jobs and accounts. Decisions are saved; no application is ever sent to an employer."
SESSION, CSRF = "workspace_session", "workspace_csrf"
BANNER = ('<div class=note><b>Synthetic data.</b> Jobs are invented and scored against your saved profile with a fixed '
          'formula; no LLM is called. Your decision is <b>saved</b>; the application itself is <b>simulated</b>.</div>')
INPUTS = ("goal", "q", "location", "type")


class SignedOut(Exception):
    pass


class Refused(Exception):
    def __init__(self, status: int, message: str, code: str = ""):
        super().__init__(message)
        self.status, self.message, self.code = status, message, code


class Session:
    """The browser's API session: forwards its cookies and returns what the API says."""

    def __init__(self, api, request):
        self.request = request
        self.origin = f"{request.url.scheme}://{request.headers['host']}"
        # The caller's address is passed on, so the API's login throttle still sees it.
        self.http = httpx.AsyncClient(base_url=f"{self.origin}/api/v1", transport=httpx.ASGITransport(
            app=api, client=(request.client.host if request.client else "unknown", 0)))
        self.headers = {"origin": self.origin}
        cookies = [f"{name}={request.cookies[ours]}" for name, ours in (("session", SESSION), ("csrf_token", CSRF))
                   if ours in request.cookies]
        if cookies:
            self.headers["cookie"] = "; ".join(cookies)

    async def call(self, method: str, path: str, json=None, csrf: str | None = None) -> httpx.Response:
        headers = {**self.headers, **({"x-csrf-token": csrf} if csrf is not None else {})}
        answer = await self.http.request(method, f"{self.origin}/api/v1{path}", json=json, headers=headers)
        if answer.status_code == 401 and path != "/auth/login":
            raise SignedOut
        return answer

    async def data(self, method: str, path: str, json=None, csrf: str | None = None) -> dict:
        answer = await self.call(method, path, json, csrf)
        if answer.status_code >= 400:
            error = answer.json()["error"]
            raise Refused(answer.status_code, error["message"], error["code"])
        return answer.json()

    async def enter(self) -> "Session":
        """Pick the organization. The API checks membership again on every call."""
        orgs = (await self.data("GET", "/auth/organizations"))["items"]
        if not orgs:
            raise Refused(403, "this account belongs to no active organization")
        self.org = next((o for o in orgs if o["application_role"] == "organization_admin"), orgs[0])
        self.headers["x-organization-id"] = self.org["organization_id"]
        self.csrf = self.request.cookies.get(CSRF, "")
        return self


def inputs(source) -> dict:
    return {k: source[k].strip() for k in INPUTS if source.get(k, "").strip()}


async def run_agent(s: Session, given: dict) -> dict:
    if len(given.get("goal", "")) > 4000:
        raise Refused(422, "your goal is longer than 4,000 characters. Shorten it so that no instruction is lost")
    return await s.data("POST", "/agent/runs", csrf=s.csrf, json={
        "goal": given.get("goal", ""), "q": given.get("q", ""), "location": given.get("location", ""),
        "employment_type": given.get("type", "")})


async def latest_decisions(s: Session) -> dict:
    items = (await s.data("GET", "/agent/decisions"))["items"]
    return {d["job_id"]: d for d in reversed(items)}  # newest first, so the newest wins


def shell(s: Session, title: str, body: str, active: str, status: int = 200) -> HTMLResponse:
    who = (f'<div class=who><span>{e(s.org["organization_name"])} · {e(s.org["application_role"].replace("_", " "))}</span>'
           + form("/logout", s.csrf, "Sign out") + "</div>")
    return HTMLResponse(views.page(title, body, active, NAV, who, FOOTER, "/workspace.css"), status)


def decision_controls(r: dict, given: dict, csrf: str, decided: dict) -> str:
    done = decided.get(r["job"]["id"])
    if r["band"] == "Weak match":
        return "<span class=muted>Weak match: no action proposed</span>"
    fields = {"job": r["job"]["id"]}
    current = f'{decided_badge(done["decision"])} <span class=muted>audit #{done["audit_seq"]}</span>' if done else ""
    return current + "".join(
        form("/decide", csrf, label, {**fields, "decision": choice}, primary=choice == "approved")
        for choice, label in (("approved", "Approve"), ("declined", "Reject")) if not done or done["decision"] != choice)


def decided_badge(decision: str) -> str:
    return badge("approved") if decision == "approved" else badge("rejected")


def agent_body(run: dict | None, options: dict, given: dict, csrf: str, decided: dict) -> str:
    body = ("<h1>Job search agent</h1><p class=sub>Say what you want and what you refuse. The agent ranks and explains; "
            "you decide.</p>" + BANNER + f"""<form class=agentform method=get action="/">
<label class=wide>Job-search goal<textarea name=goal rows=3
 placeholder="AI roles in Dubai. Exclude sales-only roles and deep ML research">{e(given.get('goal', ''))}</textarea></label>
<label>Title or company<input name=q maxlength=80 value="{e(given.get('q', ''))}"></label>
{select('location', options['locations'], given.get('location', ''), 'location')}
{select('type', options['employment_types'], given.get('type', ''), 'employment type')}
<input type=hidden name=run value=1><button type=submit class=primary>Run agent</button></form>""")
    if run is None:
        return body
    results, waiting = run["results"], 0
    cards = ""
    for i, r in enumerate(results, 1):
        j = r["job"]
        waiting += r["band"] != "Weak match" and j["id"] not in decided
        cards += (f'<div class="card job"><h3>{i}. <a href="/job/{e(j["id"])}?{e(urlencode(given))}">{e(j["title"])}</a></h3>'
                  f'<div>{meter(r["score"])} {band(r["band"])}</div>'
                  f'<p class=muted>{e(j["company"])} · {e(j["location"])} · {e(j["employment_type"])}</p>'
                  f'<p><b>Matches:</b> {e(", ".join(r["matched"]) or "none")}<br>'
                  f'<b>Missing:</b> {e(", ".join(r["missing"]) or "none")}</p>'
                  f'<div class=actions>{decision_controls(r, given, csrf, decided)}</div></div>')
    p = run["profile"]
    body += (f'<p class=muted>Scored against <a href="/profile">{e(p["display_name"])}</a>: {e(p["years"])} years; '
             f'{e(", ".join(p["skills"]))}. Locations: {e(", ".join(p["locations"]) or "any")}. '
             f'Types: {e(", ".join(p["employment_types"]) or "any")}.</p>')
    body += "<div class=grid>" + "".join(f"<div class=kpi><b>{v}</b><span>{k}</span></div>" for k, v in (
        ("Jobs searched", run["catalogue_size"]), ("Matched the search", run["matched"]),
        ("Removed by your exclusions", run["excluded"]), ("Waiting for you", waiting))) + "</div>"
    unchecked = [x["phrase"] for x in run["exclusions"] if not x["enforced"]]
    if unchecked:
        body += (f'<div class=note><b>Could not check: {e(", ".join(unchecked))}.</b> No posting mentions this, so the agent '
                 'cannot exclude it. Please check these jobs yourself.</div>')
    if run["shortened"]:
        body += ("<div class=note role=alert><b>Your goal was too long and its end was not read.</b> "
                 "Shorten it and run again, or an exclusion may be missed.</div>")
    if run["widened"]:
        body += "<div class=note>No job matched your goal's words, so the search was widened.</div>"
    body += "<h2>Ranked recommendations</h2>" + (cards or "<p class=muted>No job is left. Clear a filter or an exclusion.</p>")
    body += "<h2>Excluded jobs</h2>" + table(["Job", "Company", "Location", "Why it was excluded"], [
        [e(x["job"]["title"]), e(x["job"]["company"]), e(x["job"]["location"]), reasons(x)]
        for x in run["removed"]], "No job was removed by an exclusion.")
    body += "<h2>What the agent did</h2>" + table(["Step", "Input", "Output"], [
        [e(a["step"]), e(a["input"]), e(a["output"])] for a in run["activity"]])
    return body + "<h2>How scoring works</h2><div class=card><ul class=plain>" + "".join(
        f"<li>{e(m)}</li>" for m in run["method"]) + "</ul></div>"


def job_body(r: dict, weights: dict, given: dict, csrf: str, decided: dict) -> str:
    j, parts = r["job"], r["parts"]
    skills = [[e(s), kind, f'<span class="badge {"ok" if s in have else "bad"}">{"in profile" if s in have else "missing"}</span>']
              for kind, names, have in (("Required", j["required"], r["matched"]), ("Nice to have", j["nice"], r["nice_matched"]))
              for s in names]
    detail = {"required": f'{len(r["matched"])} of {len(j["required"])}', "nice": f'{len(r["nice_matched"])} of {len(j["nice"])}',
              "experience": "meets the minimum" if not r["experience_gap"] else f'{r["experience_gap"]} year(s) short',
              "location": f'location {"fits" if r["location_ok"] else "outside preferences"}, type {"fits" if r["type_ok"] else "not preferred"}'}
    label = {"required": "Required skills", "nice": "Nice to have", "experience": "Experience", "location": "Location and type"}
    return (f'<p><a href="/?{e(urlencode({**given, "run": "1"}))}">&larr; Back to recommendations</a></p><h1>{e(j["title"])}</h1>'
            f'<p class=sub>{e(j["company"])} · {e(j["location"])} · {e(j["employment_type"])} · {e(j["min_years"])}+ years · synthetic job</p>'
            f'<div class=card><p>{meter(r["score"])} / 100 {band(r["band"])}</p><p>{e(r["explanation"])}</p>'
            f'<div class=actions>{decision_controls(r, given, csrf, decided)}</div></div>'
            "<h2>Score breakdown</h2><div class=card>"
            + "".join(bar(f"{label[k]} ({round(100 * weights[k])}%)", parts[k], detail[k]) for k in label)
            + "</div><h2>Skills</h2>" + table(["Skill", "Kind", "Candidate"], skills))


def profile_form(p: dict | None, csrf: str) -> str:
    data = p["data"] if p else {}
    text = lambda key: e(", ".join(map(str, data[key])) if isinstance(data.get(key), list) else data.get(key, ""))
    return (f'<div class=card><form class="login profile" method=post action="/profile"><input type=hidden name=csrf value="{e(csrf)}">'
            f'<label>Name<input name=display_name maxlength=200 required value="{e(p["display_name"] if p else "")}"></label>'
            f'<label>Headline<input name=headline maxlength=200 value="{text("headline")}"></label>'
            f'<label>Years of experience<input name=years type=number min=0 max=80 step=any required value="{text("years")}"></label>'
            f'<label>Skills, separated by commas<textarea name=skills rows=4 required>{text("skills")}</textarea></label>'
            f'<label>Preferred locations (empty: any)<input name=locations value="{text("locations")}"></label>'
            f'<label>Employment types (empty: any)<input name=employment_types value="{text("employment_types")}"></label>'
            '<button class=primary type=submit>Save profile</button></form></div>')


def create_workspace(api) -> Starlette:
    """The pages plus the API itself under /api, on one origin."""

    def login_page(error="", status=200):
        body = ("<h1>Sign in</h1><p class=sub>Your workspace, shortlist and decisions are private to your account.</p>"
                + (f'<div class=note role=alert>{e(error)}</div>' if error else "")
                + '<div class=card><form class=login method=post action="/login">'
                  '<label>Email<input name=email type=email autocomplete=username required></label>'
                  '<label>Password<input name=password type=password autocomplete=current-password required></label>'
                  '<button class=primary type=submit>Sign in</button></form></div>'
                  '<p class=muted>Registration is closed in this prototype because no verification email service is set up. '
                  'Use a synthetic account shown in the terminal.</p>')
        return HTMLResponse(views.page("Sign in", body, "", [], "", FOOTER, "/workspace.css"), status)

    async def read_form(request) -> dict:
        """A form is accepted only from our own page; the API then checks the CSRF token."""
        if request.headers.get("origin") != f"{request.url.scheme}://{request.headers['host']}":
            raise Refused(403, "cross-site request refused")
        if int(request.headers.get("content-length") or 0) > 8192:
            raise Refused(413, "form is too large")
        return {k: v[0] for k, v in parse_qs((await request.body())[:8192].decode("utf-8", "replace"), max_num_fields=10).items()}

    def set_session(response, answer):
        for theirs, ours in (("session", SESSION), ("csrf_token", CSRF)):
            # Loopback HTTP only, hence no Secure flag; both cookies stay unreadable to scripts.
            response.set_cookie(ours, answer.cookies[theirs], httponly=True, samesite="strict", max_age=43200)
        return response

    def signed_out():
        response = RedirectResponse("/login", 303)
        response.delete_cookie(SESSION)
        response.delete_cookie(CSRF)
        return response

    async def login(request):
        if request.method == "GET":
            return login_page()
        sent = await read_form(request)
        s = Session(api, request)
        s.headers.pop("cookie", None)  # a stale cookie must not block signing in
        answer = await s.call("POST", "/auth/login", {"email": sent.get("email", ""), "password": sent.get("password", "")})
        if answer.status_code != 200:
            invalid = answer.status_code == 422
            return login_page("Enter your email and password." if invalid else
                              answer.json()["error"]["message"].capitalize() + ".", answer.status_code)
        return set_session(RedirectResponse("/", 303), answer)

    async def logout(request):
        sent = await read_form(request)
        await Session(api, request).data("POST", "/auth/logout", csrf=sent.get("csrf", ""))
        return signed_out()

    async def home(request):
        s = await Session(api, request).enter()
        given = inputs(request.query_params)
        wanted = bool(given) or "run" in request.query_params
        run = await run_agent(s, given)  # also supplies the filter options for the empty form
        decided = await latest_decisions(s) if wanted else {}
        return shell(s, "Job search agent", agent_body(run if wanted else None, run["options"], given, s.csrf, decided), "/")

    async def job(request):
        s = await Session(api, request).enter()
        given = inputs(request.query_params)
        run = await run_agent(s, given)
        r = next((x for x in run["results"] if x["job"]["id"] == request.path_params["job_id"]), None)
        if r is None:
            raise Refused(404, "this job is not among the current recommendations")
        return shell(s, r["job"]["title"], job_body(r, run["weights"], given, s.csrf, await latest_decisions(s)), "/")

    async def decide(request):
        sent = await read_form(request)
        s = await Session(api, request).enter()
        await s.data("POST", "/agent/decisions", csrf=sent.get("csrf", ""),
                     json={"job_id": sent.get("job", ""), "decision": sent.get("decision", "")})
        return RedirectResponse("/decisions?saved=1", 303)

    async def decisions(request):
        s = await Session(api, request).enter()
        items = (await s.data("GET", "/agent/decisions"))["items"]
        saved = ('<div class=note role=status><b>Decision saved.</b> The application step is simulated: nothing was sent to an '
                 'employer.</div>' if "saved" in request.query_params and items else "")
        return shell(s, "Decisions", "<h1>Your decisions</h1><p class=sub>Saved in the database and the audit log. Newest first.</p>"
                     + saved + table(["Audit #", "When (UTC)", "Job", "Company", "Score", "Decision", "Application"], [
                         [e(d["audit_seq"]), e(d["created_at"][:19].replace("T", " ")), e(d["title"]), e(d["company"]),
                          f'{e(d["score"])} {band(d["band"])}', decided_badge(d["decision"]),
                          "Simulated, not sent" if d["decision"] == "approved" else "None"] for d in items],
                         "No decisions yet. Run the agent and approve or reject a recommendation."), "/decisions")

    async def own_profile(s):
        """The profile the API scores with: the newest this user created. Plus the organization's others."""
        me = (await s.data("GET", "/me"))["user_id"]
        rows = (await s.data("GET", "/candidate-profiles?limit=100"))["items"]
        own = next((r for r in rows if r["created_by"] == me), None)
        others = [r["display_name"] for r in rows if r["created_by"] != me]
        return (await s.data("GET", f"/candidate-profiles/{own['id']}") if own else None), others

    async def profile(request):
        if request.method == "POST":
            sent = await read_form(request)
            s = await Session(api, request).enter()
            own, _ = await own_profile(s)
            names = lambda key: [x.strip() for x in sent.get(key, "").replace("\n", ",").split(",") if x.strip()]
            try:
                years = float(sent.get("years", ""))
            except ValueError:
                raise Refused(422, "years of experience must be a number") from None
            if not 0 <= years <= 80:
                raise Refused(422, "years of experience must be between 0 and 80")
            data = {**(own["data"] if own else {}), "headline": sent.get("headline", "").strip(),
                    "years": int(years) if years.is_integer() else years,
                    **{k: names(k) for k in ("skills", "locations", "employment_types")}}
            if not data["skills"]:
                raise Refused(422, "list at least one skill")
            new = {"display_name": sent.get("display_name", "").strip(), "data": data}
            await s.data("PATCH" if own else "POST", f"/candidate-profiles/{own['id']}" if own else "/candidate-profiles",
                         csrf=sent.get("csrf", ""), json=new)
            return RedirectResponse("/profile?saved=1", 303)
        s = await Session(api, request).enter()
        own, others = await own_profile(s)
        body = ("<h1>Profile and preferences</h1><p class=sub>The agent scores every job against this profile. "
                "It is stored in your organization's private workspace.</p>"
                + ("<div class=note role=status><b>Profile saved.</b> The next agent run uses it.</div>"
                   if "saved" in request.query_params and own else "")
                + ("" if own else "<div class=note>No profile yet. Save one to use the agent.</div>")
                + profile_form(own, s.csrf)
                + (f"<p class=muted>Other profiles in this organization, not used for your scores: {e(', '.join(others))}.</p>"
                   if others else ""))
        return shell(s, "Profile", body, "/profile")

    async def audit(request):
        s = await Session(api, request).enter()
        answer = await s.call("GET", "/audit-events?limit=200")
        if answer.status_code == 403:
            return shell(s, "Audit log", "<h1>Audit log</h1><div class=note><b>Administrators only.</b> Your own decisions and "
                         "their audit numbers are under <a href=\"/decisions\">Decisions</a>.</div>", "/audit", 403)
        events, check = answer.json()["items"], await s.data("GET", "/audit-events/verify")
        state = (f'<span class="badge ok">chain intact</span> {check["count"]} event(s) checked' if check["ok"] else
                 f'<span class="badge bad">chain broken</span> at event {e(check["broken_at_seq"])}')
        return shell(s, "Audit log", f"<h1>Audit log</h1><p class=sub>{state}</p>" + table(
            ["#", "When (UTC)", "Action", "Job", "Score", "Hash"], [
                [e(x["seq"]), e(x["created_at"][:19].replace("T", " ")), e(x["action"]), e(x["details"].get("job_ref", "-")),
                 e(x["details"].get("score", "-")), f'<code>{e(x["hash"][:12])}</code>'] for x in reversed(events)]), "/audit")

    async def css(request):
        return Response(views.CSS, media_type="text/css")

    async def on_signed_out(request, exc):
        return signed_out()

    async def on_refused(request, exc):
        return HTMLResponse(views.page("Not done", f'<h1>Not done</h1><div class=note role=alert>{e(exc.message.capitalize())}.</div>'
                                       + ('<p><a href="/profile">Open your profile</a></p>' if exc.code == "profile_required"
                                          else '<p><a href="/">Back to the agent</a></p>'), "", NAV, "", FOOTER, "/workspace.css"), exc.status)

    app = Starlette(routes=[
        Route("/", home), Route("/job/{job_id}", job), Route("/decisions", decisions), Route("/profile", profile, methods=["GET", "POST"]),
        Route("/audit", audit), Route("/workspace.css", css), Route("/login", login, methods=["GET", "POST"]),
        Route("/logout", logout, methods=["POST"]), Route("/decide", decide, methods=["POST"]), Mount("/", app=api)],
        middleware=[Middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])],
        exception_handlers={SignedOut: on_signed_out, Refused: on_refused})

    async def with_headers(scope, receive, send):
        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                message["headers"] = [*message["headers"], *((k.lower().encode(), v.encode()) for k, v in SECURITY_HEADERS.items())]
            await send(message)
        await app(scope, receive, send_with_headers)

    return with_headers


def seed(db, owner_dsn: str) -> list[tuple[str, str, str]]:
    """Two candidates with different profiles, and one administrator of the first one's organization. All synthetic."""
    import json  # noqa: PLC0415

    import psycopg2  # noqa: PLC0415

    from backend.api.auth import hash_password, new_session_token, session_digest  # noqa: PLC0415
    from dashboard.agent import CANDIDATE  # noqa: PLC0415
    accounts, orgs = [], []
    for name in ("candidate", "other", "admin"):
        email, password, token = f"{name}@example.test", secrets.token_urlsafe(12), session_digest(new_session_token())
        with db.auth() as cur:
            cur.execute("SELECT auth_register_pending(%s,%s,%s,%s)", (email, f"Synthetic {name}", hash_password(password), token))
        with db.auth() as cur:
            cur.execute("SELECT auth_activate(%s) AS org", (token,))
            orgs.append(cur.fetchone()["org"])
        accounts.append((name, email, password))
    owner = psycopg2.connect(owner_dsn)
    with owner, owner.cursor() as cur:
        for org, name in zip(orgs, ("Candidate workspace", "Other candidate workspace", "Admin workspace")):
            cur.execute("UPDATE organizations SET name=%s WHERE id=%s", (name, org))
        cur.execute("INSERT INTO organization_members (org_id,user_id,role,app_role) "
                    "SELECT %s,id,'admin','organization_admin' FROM users WHERE email='admin@example.test'", (orgs[0],))
        profiles = (("candidate", orgs[0], "Demo Strategist", {k: v for k, v in CANDIDATE.items() if k != "name"}),
                    ("other", orgs[1], "Demo Engineer", {
                        "headline": "Machine learning engineer, computer vision", "years": 4,
                        "locations": ["Riyadh", "Remote"], "employment_types": ["Full-time"],
                        "skills": ["Python", "PyTorch", "MLOps", "Kubernetes", "LLM applications", "SQL"]}))
        for name, org, title, data in profiles:
            cur.execute("INSERT INTO candidate_profiles (org_id,display_name,data,is_synthetic,created_by) "
                        "SELECT %s,%s,%s,true,id FROM users WHERE email=%s",
                        (org, title, json.dumps(data), f"{name}@example.test"))
    owner.close()
    return accounts


def main(argv=None) -> int:
    import psycopg2  # noqa: PLC0415
    import uvicorn  # noqa: PLC0415

    from backend.api.app import create_app  # noqa: PLC0415
    from backend.api.auth import SessionAuthenticator  # noqa: PLC0415
    from backend.app.db import Database  # noqa: PLC0415
    from backend.db import ephemeral, migrate  # noqa: PLC0415
    ap = argparse.ArgumentParser(description="Candidate workspace prototype (127.0.0.1 only, synthetic data).")
    ap.add_argument("--port", type=int, default=8770)
    ap.add_argument("--web-origin", help="one website origin that may call the API with cookies, for local testing of the B12 app")
    args = ap.parse_args(argv)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # a plain kill must also delete the database
    pg = ephemeral.EphemeralPostgres().start()
    db = None
    try:
        dsn = pg.create_database("workspace")
        conn = psycopg2.connect(dsn)
        migrate.migrate(conn)
        conn.close()
        role = lambda name: dsn.replace("user=postgres", f"user=jobsearch_{name}_login")
        db = Database(role("app"), auth_dsn=role("auth"), worker_dsn=role("worker"), verify_logins=True)
        app = create_workspace(create_app(db, authenticator=SessionAuthenticator(), environment="development",
                                           web_origin=args.web_origin or ""))
        accounts = seed(db, dsn)
        print(f"\nAI Job Search OS workspace: http://127.0.0.1:{args.port}\nSynthetic accounts for this run only:")
        for name, email, password in accounts:
            print(f"  {name:10} {email:24} {password}")
        print("Ctrl+C stops it and deletes this run's database.\n", flush=True)
        uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")
    except KeyboardInterrupt:
        pass
    finally:
        if db:
            db.close()
        pg.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
