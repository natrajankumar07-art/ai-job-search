"""Server-rendered HTML for the local dashboard. Every value is escaped; no scripts are emitted.

Scraped titles, companies, scoring notes and request results are third-party or
model-written text: they are always escaped and never turned into links, except
a posting URL that starts with http(s), which opens in a new tab without a referrer."""

from __future__ import annotations

from html import escape
from urllib.parse import quote

from dashboard import richtext

NAV = [("/", "Overview"), ("/agent", "Agent"), ("/jobs", "Jobs"), ("/requests", "Requests"), ("/pipeline", "Applications"),
       ("/packages", "Approval centre"), ("/audit", "Audit log"), ("/profile", "Profile")]
REQUEST_LABEL = {"evaluate": "Evaluate fit", "apply": "Draft application", "rank": "Rank new jobs"}

CSS = """
:root{--ink:#1d2330;--muted:#5d6675;--line:#dde2ea;--bg:#f6f7f9;--card:#fff;--navy:#1f3a6b;
--ok:#1e7a46;--warn:#9a6200;--bad:#b42318;--info:#2e5597}
*{box-sizing:border-box}body{margin:0;font:15px/1.5 -apple-system,"Segoe UI",Roboto,sans-serif;color:var(--ink);background:var(--bg)}
header{background:var(--navy);color:#fff;padding:14px 28px;display:flex;gap:28px;align-items:center;flex-wrap:wrap}
header strong{font-size:16px;letter-spacing:.3px}header nav a{color:#cfd9ec;text-decoration:none;margin-right:18px}
header nav a.on,header nav a:hover{color:#fff;text-decoration:underline}
main{max-width:1180px;margin:0 auto;padding:24px 28px 60px}h1{font-size:22px;margin:0 0 4px}
.sub{color:var(--muted);margin:0 0 22px}h2{font-size:16px;margin:28px 0 10px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px}
.kpi{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:14px}
.kpi b{display:block;font-size:24px}.kpi span{color:var(--muted);font-size:13px}
table{width:100%;border-collapse:collapse;background:var(--card);border:1px solid var(--line);border-radius:8px;overflow:hidden}
th,td{text-align:left;padding:9px 12px;border-bottom:1px solid var(--line);vertical-align:top;font-size:14px}
th{background:#eef1f5;font-weight:600;color:var(--muted);font-size:12px;text-transform:uppercase;letter-spacing:.4px}
tr:last-child td{border-bottom:0}a{color:var(--info)}
.badge{display:inline-block;padding:1px 8px;border-radius:10px;font-size:12px;font-weight:600;background:#e8ebf0;color:var(--muted)}
.ok{background:#e3f3e9;color:var(--ok)}.warn{background:#fdf1dc;color:var(--warn)}.bad{background:#fde7e5;color:var(--bad)}
.info{background:#e5ecf8;color:var(--info)}
.card{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:16px 18px;margin-bottom:12px}
code,pre{font:13px/1.45 ui-monospace,Menlo,monospace}pre{background:#0f1726;color:#e8eefc;padding:12px 14px;border-radius:6px;overflow:auto}
.muted{color:var(--muted)}.note{border-left:4px solid var(--info);background:#eef3fb;padding:10px 14px;border-radius:4px;margin:14px 0}
dl{display:grid;grid-template-columns:200px 1fr;gap:6px 16px;margin:0}dt{color:var(--muted)}dd{margin:0}
footer{color:var(--muted);font-size:12px;text-align:center;margin-top:40px}
form.inline{display:inline;margin:0}button{font:inherit;font-size:13px;padding:4px 10px;border-radius:6px;
border:1px solid var(--navy);background:#fff;color:var(--navy);cursor:pointer}button.primary{background:var(--navy);color:#fff}
.url{overflow-wrap:anywhere}td .url{display:inline-block;min-width:190px}
.result{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:16px 18px;
font:14px/1.55 -apple-system,"Segoe UI",Roboto,sans-serif;overflow-wrap:anywhere}
.result h3{font-size:16px;margin:18px 0 8px}.result h4{font-size:14px;margin:16px 0 6px}
.result p{margin:0 0 10px}.result ul{margin:0 0 10px;padding-left:20px}.result .scroll{overflow-x:auto;margin:0 0 12px}
.result td,.result th{overflow-wrap:normal}
ul.plain{margin:4px 0 0;padding-left:18px}
ol.journey{list-style:none;display:grid;grid-template-columns:repeat(auto-fit,minmax(125px,1fr));gap:8px;padding:0;margin:0 0 14px}
ol.journey li{background:var(--card);border:1px solid var(--line);border-top:4px solid var(--line);border-radius:6px;padding:8px 10px;font-size:13px;font-weight:600}
ol.journey small{display:block;font-weight:400;color:var(--muted)}ol.journey .todo{color:var(--muted);font-weight:400}
ol.journey .done{border-top-color:var(--ok)}ol.journey .current{border-top-color:var(--warn);background:#fdf1dc}
ol.journey .failed,ol.journey .stopped{border-top-color:var(--bad);background:#fde7e5}
form.agentform{display:grid;grid-template-columns:2fr 1fr 1fr 1fr auto;gap:10px;align-items:end;background:var(--card);
border:1px solid var(--line);border-radius:8px;padding:14px;margin:0 0 18px}
form.agentform label{display:flex;flex-direction:column;font-size:12px;color:var(--muted);gap:4px}
form.agentform .wide{grid-column:1/-1}form.agentform textarea{font:inherit;padding:6px 8px;border:1px solid var(--line);border-radius:6px;resize:vertical}
form.agentform input,form.agentform select{font:inherit;padding:6px 8px;border:1px solid var(--line);border-radius:6px}
form.agentform button{padding:8px 14px}
meter{width:70px;vertical-align:middle}.pipe{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:12px}
.pipe small{display:block;color:var(--muted)}.barrow{display:grid;grid-template-columns:210px 1fr 50px 1fr;gap:10px;
align-items:center;padding:4px 0}.barrow progress{width:100%}
.who{margin-left:auto;display:flex;gap:12px;align-items:center;font-size:13px}
form.login{max-width:380px;display:grid;gap:12px}form.login label{display:grid;gap:4px;font-size:13px;color:var(--muted)}
form.profile{max-width:640px}form.login input,form.login textarea{font:inherit;padding:8px 10px;border:1px solid var(--line);border-radius:6px}form.login button{padding:9px 14px}
.job{display:grid;grid-template-columns:1fr auto;gap:6px 18px}.job h3{margin:0;font-size:16px}.job p,.job .actions{margin:0;grid-column:1/-1}.actions{display:flex;gap:8px;align-items:center}
:focus-visible{outline:3px solid #7aa7ee;outline-offset:2px}
@media(max-width:800px){.who{margin-left:0}dl{grid-template-columns:1fr}.job{grid-template-columns:1fr}header nav a{display:inline-block;padding:3px 0}form.agentform{grid-template-columns:1fr}.barrow{grid-template-columns:1fr}
main{padding:16px}table{display:block;overflow-x:auto}}
"""

STATUS_CLASS = {
    "pending_approval": "warn", "approved": "ok", "handed_off": "info", "submitted": "ok",
    "prepared": "info", "approval_expired": "warn", "rejected": "bad", "invalidated": "bad",
    "superseded": "", "submission_failed": "bad",
    "queued": "warn", "in_progress": "info", "done": "ok", "failed": "bad", "cancelled": "",
    "Drafted": "", "Active": "info", "Interview": "warn", "Offer": "ok", "Hired": "ok", "Rejected/Closed": "bad",
}
ACTION_STATES = ("prepared", "pending_approval", "approval_expired", "approved", "handed_off")


def e(value) -> str:
    return escape("" if value is None else str(value), quote=True)


def badge(text) -> str:
    return f'<span class="badge {STATUS_CLASS.get(str(text), "")}">{e(text)}</span>'


def ext_link(url) -> str:
    url = str(url or "")
    if not url.lower().startswith(("http://", "https://")):
        return e(url) or '<span class="muted">-</span>'
    return f'<a class=url href="{e(url)}" rel="noopener noreferrer" target="_blank">{e(url)}</a>'


FOOTER = "Local only. This dashboard can queue work for Claude Code; it cannot approve, send email or submit an application."


def page(title: str, body: str, active: str = "/", links=NAV, aside: str = "", footer: str = FOOTER,
         css: str = "/static/app.css") -> str:
    nav = "".join(f'<a href="{href}"{" class=on" if href == active else ""}>{e(label)}</a>' for href, label in links)
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="referrer" content="same-origin">
<title>{e(title)} · AI Job Search OS</title><link rel="stylesheet" href="{e(css)}"></head>
<body><header><strong>AI Job Search OS</strong><nav>{nav}</nav>{aside}</header><main>{body}
<footer>{e(footer)}</footer>
</main></body></html>"""


def table(headers, rows, empty="Nothing here yet.") -> str:
    if not rows:
        return f'<p class="muted">{e(empty)}</p>'
    head = "".join(f"<th>{e(h)}</th>" for h in headers)
    body = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows)
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def form(action: str, csrf: str, label: str, fields: dict | None = None, primary: bool = False) -> str:
    hidden = "".join(f'<input type="hidden" name="{e(k)}" value="{e(v)}">' for k, v in (fields or {}).items())
    return (f'<form class="inline" method="post" action="{e(action)}"><input type="hidden" name="csrf" value="{e(csrf)}">'
            f'{hidden}<button type="submit"{" class=primary" if primary else ""}>{e(label)}</button></form>')


def job_href(key) -> str:
    return "/jobs/" + quote(str(key), safe="")


def job_link(j) -> str:
    return f'<a href="{job_href(j["key"])}">{e(j.get("title") or j["key"])}</a>'


def flags(j) -> str:
    return " ".join(f'<span class="badge {cls}">{e(text)}</span>' for cls, text in j.get("flags", []))


def request_link(r) -> str:
    return f'<a href="/requests/{quote(r["id"])}">{e(REQUEST_LABEL.get(r["kind"], r["kind"]))}</a>'


JOURNEY_WORD = {"done": "Done", "current": "Now", "todo": "Not yet", "failed": "Failed", "stopped": "Stopped here"}


def journey(steps) -> str:
    return '<ol class=journey>' + "".join(
        f'<li class="{s["state"]}">{e(s["label"])}<small>{JOURNEY_WORD[s["state"]]}</small></li>' for s in steps) + "</ol>"


def next_action(step) -> str:
    body = f'<h2>Next action</h2><div class=note>{e(step["text"])}</div>'
    if step["command"]:
        body += f'<p class=muted>Type this {e(step["where"])}:</p><pre>{e(step["command"])}</pre>'
    return body


def bullets(items) -> str:
    return "<ul class=plain>" + "".join(f"<li>{e(x)}</li>" for x in items) + "</ul>" if items else '<span class=muted>none recorded</span>'


def application_link(r) -> str:
    return f'<a href="/pipeline/{quote(r["id"])}">{e(r["company"])}</a>'


def package_link(p) -> str:
    return f'<a href="/packages/{quote(p["package_id"])}/{int(p["version"])}">{e(p["company"])} · v{int(p["version"])}</a>'


# ---------------------------------------------------------------- pages

def overview(pipe: dict, packages: list[dict], audit: dict, profile: dict, jobs: dict | None = None,
             queue: dict | None = None) -> str:
    name = profile.get("fields", {}).get("Name") if profile.get("available") else None
    body = f"<h1>Overview</h1><p class=sub>{e('Workspace of ' + name) if name else 'Your job search workspace'}</p>"
    if "error" in pipe:
        body += f'<div class=note>{e(pipe["error"])}</div>'
    else:
        c = pipe["counts"]
        kpis = [("Applications sent", sum(v for k, v in c.items() if k != "Drafted")), ("Drafted", c["Drafted"]),
                ("Active", c["Active"]), ("Interviewing", c["Interview"]), ("Offers", c["Offer"] + c["Hired"]),
                ("Reached interview", pipe["progress_rate"])]
        if jobs and "error" not in jobs:
            kpis.append(("Shortlisted jobs", len(jobs["groups"]["shortlist"])))
        if queue is not None:
            kpis.append(("Requests waiting", sum(1 for r in queue["requests"] if r["status"] == "queued")))
        body += '<div class=grid>' + "".join(f'<div class=kpi><b>{e(v)}</b><span>{e(k)}</span></div>' for k, v in kpis) + "</div>"
    needs = [p for p in packages if p["status"] in ACTION_STATES]
    body += "<h2>Packages needing your attention</h2>" + table(
        ["Package", "Role", "Status", "Updated"],
        [[package_link(p), e(p["role"]), badge(p["status"]), e(p["updated_at"])] for p in needs],
        "No package is waiting on you.")
    if audit.get("available"):
        ch = audit["chain"]
        state = '<span class="badge ok">intact</span>' if ch["ok"] else '<span class="badge bad">BROKEN</span>'
        body += f'<h2>Audit log</h2><div class=card>{state} {e(ch["rows"])} events recorded. <a href="/audit">View</a></div>'
    if "error" not in pipe:
        body += "<h2>Recent applications</h2>" + table(
            ["Date", "Company", "Role", "Status", "Furthest stage"],
            [[e(r["date"]), e(r["company"]), e(r["role"]), badge(r["bucket"]), e(r["stage"])] for r in pipe["rows"][:8]])
    return page("Overview", body, "/")


def pipeline(pipe: dict) -> str:
    body = "<h1>Applications</h1><p class=sub>From job_search_tracker.csv and each application's outcome.md.</p>"
    if "error" in pipe:
        return page("Applications", body + f'<div class=note>{e(pipe["error"])}</div>', "/pipeline")
    funnel = " → ".join(f"{e(k)} <b>{e(v)}</b>" for k, v in pipe["funnel"])
    body += f'<div class=card>{funnel}<br><span class=muted>Reached interview: {e(pipe["progress_rate"])} · ' \
            f'Rejection rate (closed): {e(pipe["rejection_rate"])}</span></div>'
    if pipe["unknown_statuses"]:
        body += f'<div class=note>Unrecognised tracker statuses: {e(", ".join(pipe["unknown_statuses"]))}</div>'
    due = [r for r in pipe["rows"] if r["info"]["follow_up_due"]]
    body += "<h2>Follow-ups due</h2>" + table(
        ["Due", "Company", "Role"],
        [[e(r["info"]["follow_ups"][0]), application_link(r), e(r["role"])] for r in due],
        "None. Only a date you recorded counts, for example 'follow up on 2026-01-31' in the tracker notes.")
    upcoming = [(m, r) for r in pipe["rows"] for m in r["info"]["planned"]]
    if upcoming:
        body += "<h2>Recorded interview dates ahead</h2>" + table(
            ["Date", "Stage", "Company", "Role"],
            [[e(m["date"]), e(m["label"]), application_link(r), e(r["role"])]
             for m, r in sorted(upcoming, key=lambda x: x[0]["date"])])
    body += "<h2>All applications</h2>" + table(
        ["Date", "Company", "Role", "Status", "Stage", "Fit", "Last activity", "Next action"],
        [[e(r["date"]), application_link(r), e(r["role"]), badge(r["bucket"]), e(r["stage"]), e(r["fit_rating"]),
          activity(r["info"]), e(r["next"]["text"])] for r in pipe["rows"]],
        "No applications in the tracker yet.")
    return page("Applications", body, "/pipeline")


def activity(info) -> str:
    if info["last_activity"] is None:
        return '<span class=muted>no date recorded</span>'
    days = info["days_since"]
    return f'{e(info["last_activity"])}<br><span class=muted>{days} day{"" if days == 1 else "s"} ago</span>'


def application_detail(r: dict) -> str:
    info, outcome, pkg = r["info"], r["outcome"], r["package"]
    last = info["status"].replace("_", " ") if info["closed"] else "none yet"
    if outcome["status"] and outcome["status"] != "in_progress":
        last = outcome["status"].replace("_", " ") + (f' on {outcome["resolved"]}' if outcome["resolved"] else "")
    body = f"<h1>{e(r['company'])} · {e(r['role'])}</h1><p class=sub>Application record</p>"
    body += f"""<div class=card><dl>
<dt>Status</dt><dd>{badge(r['bucket'])} <span class=muted>tracker: {e(r['status'])}</span></dd>
<dt>Furthest stage</dt><dd>{e(r['stage'])}</dd>
<dt>Last recorded activity</dt><dd>{activity(info)}</dd>
<dt>Last recorded outcome</dt><dd>{e(last)}</dd>
<dt>Follow-up dates recorded</dt><dd>{e(', '.join(str(d) for d in info['follow_ups']) or 'none')}</dd>
<dt>Fit rating</dt><dd>{e(r['fit_rating'] or '-')}</dd><dt>Channel</dt><dd>{e(r['channel'] or '-')}</dd>
<dt>Deadline</dt><dd>{e(r['deadline'] or 'none recorded')}</dd><dt>Posting</dt><dd>{ext_link(r['source'])}</dd>
<dt>Package</dt><dd>{package_link(pkg) + ' ' + badge(pkg['status']) if pkg else '<span class=muted>none</span>'}</dd>
</dl></div>"""
    body += next_action(r["next"])
    body += "<h2>Interviews and milestones</h2>" + table(
        ["Stage", "Date", "State"],
        [[e(m["label"]), e(m["date"] or "no date recorded"),
          badge("reached") if m["reached"] else badge("planned" if m in info["planned"] else "not reached")]
         for m in info["milestones"]], "None recorded in outcome.md.")
    body += "<h2>History</h2>" + table(
        ["Date", "Event", "Source"],
        [[e(h["date"]), e(h["text"]), e(h["source"])] for h in reversed(info["history"])], "No dated records.")
    body += "<p class=muted>Only recorded dates are shown. To change anything, use the command above in Claude Code.</p>"
    return page(r["company"], body, "/pipeline")


def packages(items: list[dict]) -> str:
    body = ("<h1>Approval centre</h1><p class=sub>Every application package and its approval state. "
            "Approval happens only in your own terminal with the code from your review email.</p>")
    body += table(["Package", "Role", "Status", "Package hash", "Updated"],
                  [[package_link(p), e(p["role"]), badge(p["status"]), f'<code>{e(p["package_hash"][:16])}…</code>',
                    e(p["updated_at"])] for p in items],
                  "No packages yet. /package builds one after /apply.")
    return page("Approval centre", body, "/packages")


def package_detail(p: dict) -> str:
    integ = p["integrity"]
    integ_html = ('<span class="badge ok">verified</span> every file matches the recorded hash' if integ["ok"]
                  else f'<span class="badge bad">FAILED</span> {e(integ["reason"])}')
    body = f"<h1>{e(p['company'])} · {e(p['role'])}</h1><p class=sub>Package {e(p['package_id'])} version {e(p['version'])}</p>"
    body += journey(p["journey"])
    submitted = "submitted" in (p["status"], p["recorded_status"])
    if p["status"] in ("approved", "handed_off"):
        body += "<div class=note><b>Approved is not submitted.</b> No application has been recorded as sent. You submit it yourself.</div>"
    if submitted and not integ["ok"]:
        body += "<div class=note>The submission is recorded, but the package files on disk have changed or gone since.</div>"
    body += next_action(p["next"])
    body += "<h2>Package</h2>"
    body += f"""<div class=card><dl>
<dt>Approval status</dt><dd>{badge(p['status'])}</dd>
<dt>Submission</dt><dd>{'recorded as submitted by you' if submitted else 'not submitted'}</dd>
<dt>Tracker status</dt><dd>{e((p['tracker_status'] or 'not in the tracker').replace('_', ' '))}</dd>
<dt>Integrity (checked now)</dt><dd>{integ_html}</dd>
<dt>Package hash</dt><dd><code>{e(p['package_hash'])}</code></dd>
<dt>Official posting</dt><dd>{ext_link(p['vacancy_url'])}</dd>
<dt>Created</dt><dd>{e(p['created_at'])}</dd><dt>Last update</dt><dd>{e(p['updated_at'])}</dd>
</dl></div>"""
    rv = p["review"]
    if rv:
        fit, seen = rv["fit"], rv["verification"]
        body += f"""<h2>Job and employer</h2><div class=card><dl>
<dt>Employer</dt><dd>{e(p['company'])}</dd><dt>Role</dt><dd>{e(p['role'])}</dd>
<dt>Location</dt><dd>{e(rv['location'] or 'not stated')}</dd>
<dt>Employment type</dt><dd>{e((rv['employment_type'] or 'not stated').replace('_', ' '))}</dd>
<dt>Salary in posting</dt><dd>{e(rv['salary'] or 'not stated')}</dd>
<dt>Posted</dt><dd>{e(rv['posted_date'] or 'not stated')}</dd><dt>Deadline</dt><dd>{e(rv['deadline'] or 'not stated')}</dd>
<dt>Vacancy check at packaging</dt><dd>{e(seen['status'].replace('_', ' '))}, {e(seen['checked_at'])} ({e(seen['method'])})</dd>
</dl></div><h2>Fit assessment</h2><div class=card><dl>
<dt>Score</dt><dd>{e(fit['score'])} / 100{' · ' + e(fit['verdict']) if fit['verdict'] else ''}</dd>
<dt>Why</dt><dd>{e(fit['explanation'])}</dd>
<dt>Strengths</dt><dd>{bullets(fit['strengths'])}</dd><dt>Gaps</dt><dd>{bullets(fit['gaps'])}</dd>
<dt>Risks</dt><dd>{bullets(fit['risks'])}</dd>
<dt>Needs your answer</dt><dd>{e(p['needs_input'])} form answer(s), {e(p['declarations'])} declaration(s) at approval</dd>
</dl></div>"""
    else:
        body += "<h2>Fit assessment</h2><p class=muted>Not shown: review facts are read only from a package that passes its integrity check.</p>"
    body += "<h2>Documents</h2>" + table(["Document", "File", "Type"],
                                           [[e(d["label"]), f'<code>{e(d["name"])}</code>', e(d["type"])] for d in p["documents"]],
                                           "Not listed: the integrity check failed.")
    body += "<p class=muted>Names only. The dashboard does not open or serve any document.</p>"
    body += "<h2>History</h2>" + table(["#", "Time (UTC)", "Event"],
                                         [[e(ev["seq"]), e(ev["at"]), e(ev["event"])] for ev in p["events"]])
    return page(p["company"], body, "/packages")


def audit(data: dict) -> str:
    body = "<h1>Audit log</h1><p class=sub>Hash-chained record of every package, approval and handoff event.</p>"
    if not data.get("available"):
        return page("Audit log", body + "<p class=muted>No approvals database yet.</p>", "/audit")
    ch = data["chain"]
    if ch["ok"]:
        body += f'<div class=card><span class="badge ok">chain intact</span> {e(ch["rows"])} events · head <code>{e((ch.get("head") or "")[:16])}…</code></div>'
    else:
        body += (f'<div class=card><span class="badge bad">chain broken</span> at event {e(ch["broken_at"])}: {e(ch["reason"])}. '
                 'Stop approving and follow the recovery steps in tools/README_APPROVALS.md.</div>')
    body += "<h2>Latest events</h2>" + table(
        ["#", "Time (UTC)", "Event", "Package"],
        [[e(ev["seq"]), e(ev["at"]), e(ev["event"]),
          (package_link({"package_id": ev["package_id"], "version": ev["version"], "company": ev["package_id"]})
           if ev["package_id"] and ev["version"] is not None else '<span class=muted>-</span>')] for ev in data["events"]])
    return page("Audit log", body, "/audit")


def profile(data: dict) -> str:
    body = "<h1>Profile</h1><p class=sub>Summary from CLAUDE.md. Contact details are not shown here. Edit with /setup.</p>"
    if not data.get("available"):
        return page("Profile", body + "<p class=muted>CLAUDE.md not found.</p>", "/profile")
    rows = "".join(f"<dt>{e(k)}</dt><dd>{e(v)}</dd>" for k, v in data["fields"].items())
    if data["languages"]:
        rows += "<dt>Languages</dt><dd>" + "<br>".join(f"{e(l)}: {e(v)}" for l, v in data["languages"]) + "</dd>"
    if data["target_levels"]:
        rows += f"<dt>Target levels</dt><dd>{e(data['target_levels'])}</dd>"
    for key, label in (("sectors", "Target sectors"), ("deal_breakers", "Deal-breakers")):
        if data.get(key):
            rows += f"<dt>{label}</dt><dd><ul class=plain>" + "".join(f"<li>{e(x)}</li>" for x in data[key]) + "</ul></dd>"
    body += f"<div class=card><dl>{rows}</dl></div>"
    body += ('<div class=note>/rank and /apply score every job against this profile and the framework in '
             '04-job-evaluation.md. To change it, run /setup in Claude Code.</div>')
    return page("Profile", body, "/profile")


# ---------------------------------------------------------------- jobs and requests

JOB_GROUPS = [
    ("shortlist", "Ranked shortlist", "Triage scores from the posting text only. /apply re-evaluates with company research."),
    ("new", "New, not yet ranked", "Found by /scrape. Queue a ranking run, or evaluate one directly."),
    ("vetoed", "Excluded by a location or language gate", "Ranked, but a deal-breaker gate failed."),
    ("unreachable", "Could not be fetched yet", "/rank retries these on its next runs."),
]


def jobs(data: dict, csrf: str) -> str:
    body = "<h1>Jobs</h1><p class=sub>Discovered by /scrape and scored by /rank (job_scraper/seen_jobs.json).</p>"
    if "error" in data:
        return page("Jobs", body + f'<div class=note>{e(data["error"])}</div>', "/jobs")
    g = data["groups"]
    body += (f'<div class=card>{e(data["total"])} jobs seen · {len(g["shortlist"])} shortlisted · {len(g["new"])} new · '
             f'{len(g["unreachable"])} unreachable · {len(g["expired"])} expired · {len(g["skipped"])} skipped '
             f'&nbsp; {form("/requests/new", csrf, "Queue a ranking run", {"kind": "rank"}, primary=True)}</div>')
    for key, title, note in JOB_GROUPS:
        rows = []
        for j in g[key]:
            actions = "" if j["status"] == "expired" else form("/requests/new", csrf, "Evaluate", {"kind": "evaluate", "job": j["key"]})
            score = f'{e(j["rank_score"])} · {e(j["rank_verdict"])}' if j["rank_score"] is not None else e(j.get("fit") or "-")
            rows.append([score, job_link(j), e(j["company"]), e(j["place"]), e(j["deadline"]), flags(j),
                         ext_link(j["url"]), actions])
        body += f"<h2>{e(title)}</h2><p class=muted>{e(note)}</p>" + table(
            ["Score / fit", "Title", "Company", "Location", "Deadline", "Checks", "Posting", ""], rows, "None.")
    rest = g["expired"] + g["skipped"] + g["other"]
    if rest:
        body += "<h2>Expired and skipped</h2>" + table(
            ["Status", "Title", "Company", "Reason"],
            [[badge(j["status"]), job_link(j), e(j["company"]), e(j.get("skip_reason") or j.get("last_fetch_error") or "")]
             for j in rest])
    return page("Jobs", body, "/jobs")


def job_detail(j: dict, csrf: str) -> str:
    body = f"<h1>{e(j['title'] or j['key'])}</h1><p class=sub>{e(j['company'])}{' · ' + e(j['place']) if j['place'] else ''}</p>"
    score = f"{e(j['rank_score'])} ({e(j['rank_verdict'])}, ranked {e(j['rank_date'])})" if j["rank_score"] is not None else "not ranked"
    body += f"""<div class=card><dl>
<dt>Status</dt><dd>{badge(j['status'])}</dd>
<dt>Triage score</dt><dd>{score}</dd>
<dt>Checks</dt><dd>{flags(j) or '<span class=muted>none</span>'}</dd>
<dt>Location gate</dt><dd>{e(j['location_verdict'] or '-')}</dd>
<dt>Language gate</dt><dd>{e(j['language_gate'] or '-')}{' · ' + e(j['language_note']) if j['language_note'] else ''}</dd>
<dt>Posting guard</dt><dd>{e(j['guard'] or '-')}</dd>
<dt>Deadline</dt><dd>{e(j['deadline'] or '-')}</dd><dt>Posted</dt><dd>{e(j['posted_date'] or '-')}</dd>
<dt>Employment type</dt><dd>{e(j['employment_type'] or '-')}</dd>
<dt>Posting</dt><dd>{ext_link(j['url'])}</dd>
</dl></div>"""
    if j["prior"]:
        p = j["prior"]
        body += (f'<div class=note>Earlier application at {e(p["company"])}: {e(p["role"])}, {e(p["status"])}, '
                 f'{e(p["date"] or "date unknown")}. Check for a re-application cool-down.</div>')
    for key, label in (("strengths", "Strengths"), ("gaps", "Gaps")):
        if j[key]:
            body += f"<h2>{label} (from /rank)</h2><ul>" + "".join(f"<li>{e(x)}</li>" for x in j[key]) + "</ul>"
    if j["status"] != "expired":
        body += ("<h2>Next step</h2><p>" + form("/requests/new", csrf, "Queue a fit evaluation", {"kind": "evaluate", "job": j["key"]}, True)
                 + " " + form("/requests/new", csrf, "Queue an application draft", {"kind": "apply", "job": j["key"]})
                 + "</p><p class=muted>Queued work runs only when you start /process-requests in Claude Code. "
                   "Drafting stops at every confirmation /apply asks for.</p>")
    body += "<h2>Requests for this job</h2>" + table(
        ["Request", "Status", "Created"], [[request_link(r), badge(r["status"]), e(r["created_at"])] for r in j["requests"]], "None yet.")
    return page(j["title"] or "Job", body, "/jobs")


def requests(data: dict, csrf: str) -> str:
    body = ("<h1>Requests</h1><p class=sub>Work queued for Claude Code. Run <code>/process-requests</code> "
            "in Claude Code to carry it out; results appear here.</p>")
    if data.get("invalid"):
        body += (f'<div class=note>{e(data["invalid"])} malformed request file(s) skipped and left untouched in requests/: '
                 f'{e(", ".join(data.get("invalid_files", [])))}</div>')
    rows = []
    for r in data["requests"]:
        job = r.get("job") or {}
        action = form(f"/requests/{r['id']}/cancel", csrf, "Cancel") if r["status"] == "queued" else ""
        rows.append([request_link(r), e(job.get("title") or "-"), e(job.get("company") or "-"), badge(r["status"]),
                     e(r["created_at"]), e(r["updated_at"]), action])
    body += table(["Request", "Job", "Company", "Status", "Created (UTC)", "Updated (UTC)", ""], rows,
                  "Nothing queued. Use Evaluate on the Jobs page.")
    return page("Requests", body, "/requests")


def request_detail(r: dict, csrf: str) -> str:
    job = r.get("job") or {}
    title = REQUEST_LABEL.get(r["kind"], r["kind"])
    body = f"<h1>{e(title)}</h1><p class=sub>{e(r['id'])}</p>"
    job_html = (f'<a href="{job_href(job["key"])}">{e(job.get("title"))}</a> · {e(job.get("company"))}' if job.get("key")
                else '<span class=muted>none</span>')
    body += f"""<div class=card><dl>
<dt>Status</dt><dd>{badge(r['status'])}</dd>
<dt>Job</dt><dd>{job_html}</dd>
<dt>Posting</dt><dd>{ext_link(job.get('url'))}</dd>
<dt>Created (UTC)</dt><dd>{e(r['created_at'])}</dd><dt>Updated (UTC)</dt><dd>{e(r['updated_at'])}</dd>
</dl></div>"""
    if r["status"] == "queued":
        body += ('<div class=note>Waiting. Run <code>/process-requests</code> in Claude Code to carry it out.</div>'
                 + form(f"/requests/{r['id']}/cancel", csrf, "Cancel this request"))
    if r["status"] == "failed" and r.get("error"):
        body += f'<div class=note>Stopped: {e(r["error"])}</div>'
    if r.get("result"):
        body += ("<h2>Result</h2><p class=muted>Recorded by /process-requests. Model-written text: check it before relying on it.</p>"
                 f'<div class=result>{richtext.render(r["result"])}</div>')
    body += "<h2>History</h2>" + table(["Time (UTC)", "Status", "By"],
                                         [[e(h.get("at")), badge(h.get("status")), e(h.get("by"))] for h in r["history"]])
    return page(title, body, "/requests")


def message(title: str, text: str, back: str = "/requests") -> str:
    return page(title, f'<h1>{e(title)}</h1><div class=note>{e(text)}</div><p><a href="{e(back)}">Back</a></p>')


def not_found() -> str:
    return page("Not found", "<h1>Not found</h1><p class=sub>That page does not exist.</p>")


def forbidden() -> str:
    return page("Locked", "<h1>Locked</h1><p class=sub>Open the dashboard with the link printed in your terminal.</p>")
