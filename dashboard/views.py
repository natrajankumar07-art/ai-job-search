"""Server-rendered HTML for the local dashboard. Every value is escaped; no scripts are emitted."""

from __future__ import annotations

from html import escape
from urllib.parse import quote

NAV = [("/", "Overview"), ("/pipeline", "Applications"), ("/packages", "Approval centre"),
       ("/audit", "Audit log"), ("/profile", "Profile")]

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
"""

STATUS_CLASS = {
    "pending_approval": "warn", "approved": "ok", "handed_off": "info", "submitted": "ok",
    "prepared": "info", "approval_expired": "warn", "rejected": "bad", "invalidated": "bad",
    "superseded": "", "submission_failed": "bad",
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
    return f'<a href="{e(url)}" rel="noopener noreferrer" target="_blank">{e(url[:60])}</a>'


def page(title: str, body: str, active: str = "/") -> str:
    nav = "".join(f'<a href="{href}"{" class=on" if href == active else ""}>{e(label)}</a>' for href, label in NAV)
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="referrer" content="no-referrer">
<title>{e(title)} · AI Job Search OS</title><link rel="stylesheet" href="/static/app.css"></head>
<body><header><strong>AI Job Search OS</strong><nav>{nav}</nav></header><main>{body}
<footer>Local and read-only. This dashboard cannot approve, send email or submit an application.</footer>
</main></body></html>"""


def table(headers, rows, empty="Nothing here yet.") -> str:
    if not rows:
        return f'<p class="muted">{e(empty)}</p>'
    head = "".join(f"<th>{e(h)}</th>" for h in headers)
    body = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows)
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def package_link(p) -> str:
    return f'<a href="/packages/{quote(p["package_id"])}/{int(p["version"])}">{e(p["company"])} · v{int(p["version"])}</a>'


# ---------------------------------------------------------------- pages

def overview(pipe: dict, packages: list[dict], audit: dict, profile: dict) -> str:
    name = profile.get("fields", {}).get("Name") if profile.get("available") else None
    body = f"<h1>Overview</h1><p class=sub>{e('Workspace of ' + name) if name else 'Your job search workspace'}</p>"
    if "error" in pipe:
        body += f'<div class=note>{e(pipe["error"])}</div>'
    else:
        c = pipe["counts"]
        kpis = [("Applications sent", sum(v for k, v in c.items() if k != "Drafted")), ("Drafted", c["Drafted"]),
                ("Active", c["Active"]), ("Interviewing", c["Interview"]), ("Offers", c["Offer"] + c["Hired"]),
                ("Reached interview", pipe["progress_rate"])]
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
    body += table(["Date", "Company", "Role", "Status", "Stage", "Fit", "Deadline", "Posting"],
                  [[e(r["date"]), e(r["company"]), e(r["role"]), badge(r["bucket"]), e(r["stage"]),
                    e(r["fit_rating"]), e(r["deadline"]), ext_link(r["source"])] for r in pipe["rows"]],
                  "No applications in the tracker yet.")
    return page("Applications", body, "/pipeline")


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
    body += f"""<div class=card><dl>
<dt>Status</dt><dd>{badge(p['status'])}</dd>
<dt>Integrity (checked now)</dt><dd>{integ_html}</dd>
<dt>Package hash</dt><dd><code>{e(p['package_hash'])}</code></dd>
<dt>Official posting</dt><dd>{ext_link(p['vacancy_url'])}</dd>
<dt>Created</dt><dd>{e(p['created_at'])}</dd><dt>Last update</dt><dd>{e(p['updated_at'])}</dd>
</dl></div>"""
    if p["approve_command"]:
        body += ("<h2>To approve</h2><div class=note>Open your review email, then run this in your own terminal "
                 "and enter the code from its attachment. The dashboard cannot approve.</div>"
                 f"<pre>{e(p['approve_command'])}</pre>")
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
    return page("Profile", body + f"<div class=card><dl>{rows}</dl></div>", "/profile")


def not_found() -> str:
    return page("Not found", "<h1>Not found</h1><p class=sub>That page does not exist.</p>")


def forbidden() -> str:
    return page("Locked", "<h1>Locked</h1><p class=sub>Open the dashboard with the link printed in your terminal.</p>")
