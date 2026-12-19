"""Pages for the job-search agent demo (dashboard/agent.py). Server-rendered, escaped, no scripts."""

from __future__ import annotations

from urllib.parse import urlencode

from dashboard import agent
from dashboard.views import badge, e, form, page, table

BAND_CLASS = {"Strong match": "ok", "Potential match": "warn", "Weak match": "bad"}
BANNER = ('<div class=note><b>Demo mode.</b> Jobs and candidate are <b>synthetic demo data</b>. Scores come from a '
          'documented deterministic formula; explanations are templates built from those facts. <b>No LLM was '
          'called</b> and no external system is contacted. Approving an action records a <b>simulated</b> result '
          'in this server\'s memory only.</div>')


def band(text) -> str:
    return f'<span class="badge {BAND_CLASS.get(text, "")}">{e(text)}</span>'


def meter(score) -> str:
    return f'<meter min=0 max=100 low=50 high=75 optimum=100 value="{int(score)}"></meter> <b>{int(score)}</b>'


def query(run) -> dict:
    return {k: v for k, v in (("goal", run["goal"]), ("q", run["q"]), ("location", run["location"]),
                              ("type", run["employment_type"])) if v} or {"run": "1"}


def decision_forms(ev, run, csrf, decisions) -> str:
    done = decisions.get(ev["job"]["id"])
    if done:
        return badge("approved" if done["decision"] == "approved" else "rejected") + \
            f' <span class=muted>{e(done["decision"])}</span>'
    if ev["band"] == "Weak match":
        return '<span class=muted>no action proposed</span>'
    fields = {"job": ev["job"]["id"], **query(run)}
    return (form("/agent/decide", csrf, "Approve action", {**fields, "decision": "approved"}, primary=True) + " "
            + form("/agent/decide", csrf, "Decline", {**fields, "decision": "declined"}))


def job_link(ev, run) -> str:
    qs = urlencode(query(run))
    return f'<a href="/agent/job/{e(ev["job"]["id"])}{"?" + e(qs) if qs else ""}">{e(ev["job"]["title"])}</a>'


def select(name, options, chosen, label) -> str:
    opts = f'<option value="">Any {e(label)}</option>' + "".join(
        f'<option value="{e(o)}"{" selected" if o == chosen else ""}>{e(o)}</option>' for o in options)
    return f'<label>{e(label.capitalize())}<select name="{e(name)}">{opts}</select></label>'


def reasons(removed) -> str:
    return "<br>".join(f'You excluded "{e(r["phrase"])}": {e(r["reason"])}' for r in removed["reasons"])


def agent_page(run: dict | None, csrf: str, decisions) -> str:
    r = run or {"goal": "", "q": "", "location": "", "employment_type": ""}
    body = ("<h1>Job search agent</h1><p class=sub>Goal in, ranked and explained recommendations out; "
            "nothing happens outside this page until you approve it.</p>" + BANNER)
    body += f"""<form class=agentform method=get action="/agent">
<label class=wide>Job-search goal<textarea name=goal rows=3
 placeholder="e.g. AI strategy or agentic AI roles in Dubai, full-time">{e(r['goal'])}</textarea></label>
<label>Title or company<input name=q maxlength=80 value="{e(r['q'])}"></label>
{select('location', agent.LOCATIONS, r['location'], 'location')}
{select('type', agent.EMPLOYMENT_TYPES, r['employment_type'], 'employment type')}
<button type=submit class=primary>Run agent</button></form>"""
    if run is None:
        body += candidate_card() + method_card()
        return page("Job search agent", body, "/agent")

    res = run["results"]
    counts = {b: sum(1 for x in res if x["band"] == b) for b in BAND_CLASS}
    decided = decisions.all()
    waiting = sum(1 for x in res if x["band"] != "Weak match" and not decisions.get(x["job"]["id"]))
    body += '<div class=grid>' + "".join(
        f'<div class=kpi><b>{v}</b><span>{e(k)}</span></div>' for k, v in (
            ("Jobs searched", len(agent.JOBS)), ("Matched search", run["matched"]), ("Removed by exclusions", run["excluded"]),
            ("Strong matches", counts["Strong match"]), ("Potential matches", counts["Potential match"]),
            ("Weak matches", counts["Weak match"]), ("Awaiting your approval", waiting))) + "</div>"

    body += "<h2>Agent activity</h2>" + table(
        ["#", "Step", "Tool", "Input", "Output"],
        [[str(i), e(s), f"<code>{e(t)}</code>", e(inp), e(out)] for i, (s, t, inp, out) in enumerate(run["log"], 1)]
        + [[str(len(run["log"]) + 1), "Human approval", "<code>candidate</code>", "proposed actions",
            e(f"{len(decided)} decision(s) recorded, {waiting} waiting")]])

    rows = []
    for i, ev in enumerate(res, 1):
        j = ev["job"]
        rows.append([str(i), meter(ev["score"]), band(ev["band"]), job_link(ev, run), e(j["company"]),
                     e(j["location"]), e(j["employment_type"]),
                     f'{len(ev["matched"])}/{len(j["required"])}',
                     e(", ".join(ev["missing"]) or "none"),
                     e(ev["reason"]) + (f'<br><span class=muted>Goal priorities met: {e(", ".join(ev["priorities_met"]))}</span>'
                                        if ev["priorities_met"] else ""), decision_forms(ev, run, csrf, decisions)])
    body += "<h2>Ranked recommendations</h2>" + table(
        ["Rank", "Score", "Recommendation", "Job", "Company", "Location", "Type", "Required met", "Missing",
         "Why", "Your decision"], rows, "No synthetic job matched this search. Clear a filter or an exclusion and run again.")

    body += "<h2>Excluded jobs</h2>" + table(["Job", "Company", "Why it was excluded"], [
        [e(x["job"]["title"]), e(x["job"]["company"]), reasons(x)] for x in run["removed"]],
        "No job was removed by an exclusion.")
    body += pipeline_section(res, decisions) + summary(run, decisions, waiting) + candidate_card() + method_card()
    return page("Job search agent", body, "/agent")


def pipeline_section(res, decisions) -> str:
    recommended = [x for x in res if x["band"] != "Weak match" and not decisions.get(x["job"]["id"])]
    decided = decisions.all()
    cols = [("Recommended, awaiting you", [x["job"] for x in recommended]),
            ("Approved (simulated)", [d["job"] for d in decided if d["decision"] == "approved"]),
            ("Declined", [d["job"] for d in decided if d["decision"] == "declined"]),
            ("Submitted", [])]
    html = "<h2>Application pipeline (demo)</h2><div class=pipe>"
    for title, jobs in cols:
        items = "".join(f"<li>{e(j['title'])}<small>{e(j['company'])}</small></li>" for j in jobs)
        html += (f'<div class=card><b>{e(title)}</b> <span class=badge>{len(jobs)}</span>'
                 f'<ul class=plain>{items or "<li class=muted>none</li>"}</ul></div>')
    return html + ("</div><p class=muted>Submitted stays empty: this demo never submits. Real applications and their "
                   "statuses are on the <a href=\"/pipeline\">Applications</a> page (your tracker).</p>")


def summary(run, decisions, waiting) -> str:
    decided = decisions.all()
    p = run["parsed"]
    enforced = [f"{x['term']} ({x['removed']} removed)" for x in run["exclusions"] if x["enforced"]]
    unenforced = [x["term"] for x in run["exclusions"] if not x["enforced"]]
    lines = [f"Goal: {run['goal'] or '(none)'}",
             f"Filters applied: {run['filters']}.",
             f"Priorities from the goal: {', '.join(p['keywords'] + p['locations'] + p['employment_types']) or 'none'}. "
             "Places and job types named in the goal only break ties in the ranking; the form sets the filters.",
             f"Exclusions enforced: {', '.join(enforced) or 'none'}."]
    if unenforced:
        lines.append(f"Exclusions NOT enforced: {', '.join(unenforced)}. No posting's title, company, required skills, "
                     "location or employment type mentions them, so check these yourself.")
    lines += [f"Searched {len(agent.JOBS)} synthetic postings; {run['matched']} matched the search, "
             f"{run['excluded']} removed by exclusions, {len(run['results'])} kept.",
             f"Evaluated {len(run['results'])} job(s) with the deterministic method; no LLM call.",
             f"{waiting} proposed action(s) waiting for your approval."]
    lines += [f"{d['at']}: {d['decision']} {d['job']['title']} ({d['job']['company']}): {d['result']}" for d in decided]
    return "<h2 id=summary>Execution summary</h2><div class=card><ul class=plain>" + "".join(
        f"<li>{e(x)}</li>" for x in lines) + "</ul></div>"


def bar(label, value, detail) -> str:
    pct = round(100 * value)
    return (f'<div class=barrow><span>{e(label)}</span><progress max=100 value="{pct}"></progress>'
            f'<b>{pct}%</b><span class=muted>{e(detail)}</span></div>')


def job_page(ev: dict, run: dict, csrf: str, decisions) -> str:
    j = ev["job"]
    body = (f"<p><a href=\"/agent?{e(urlencode(query(run)))}\">&larr; Back to results</a></p>"
            f"<h1>{e(j['title'])}</h1><p class=sub>{e(j['company'])} · {e(j['location'])} · "
            f"{e(j['employment_type'])} · {e(j['min_years'])}+ years · {e(agent.DEMO_LABEL)}</p>" + BANNER)
    body += (f'<div class=card><h2>Recommendation</h2><p>{band(ev["band"])} &nbsp; {meter(ev["score"])} / 100</p>'
             f'<dl><dt>Why</dt><dd>{e(ev["reason"])}</dd>'
             f'<dt>Matching qualifications</dt><dd>{e(", ".join(ev["matched"] + ev["nice_matched"]) or "none")}</dd>'
             f'<dt>Missing requirements</dt><dd>{e(", ".join(ev["missing"]) or "none")}</dd>'
             f'<dt>Recommended next action</dt><dd>{e(ev["next_action"])}</dd>'
             f'<dt>Your decision</dt><dd>{decision_forms(ev, run, csrf, decisions)}</dd></dl></div>')
    p = ev["parts"]
    body += ("<h2>Score breakdown (deterministic)</h2><div class=card>"
             + bar("Required skills (55%)", p["required"], f'{len(ev["matched"])} of {len(j["required"])}')
             + bar("Nice-to-have (15%)", p["nice"], f'{len(ev["nice_matched"])} of {len(j["nice"])}')
             + bar("Experience (15%)", p["experience"],
                   "meets minimum" if not ev["experience_gap"] else f'{ev["experience_gap"]} year(s) short')
             + bar("Location and type (15%)", p["location"],
                   f'location {"ok" if ev["location_ok"] else "outside preferences"}, '
                   f'type {"ok" if ev["type_ok"] else "not preferred"}') + "</div>")
    skill_rows = [[e(s), "Required", badge("done") if s in ev["matched"] else badge("failed")] for s in j["required"]]
    skill_rows += [[e(s), "Nice to have", badge("done") if s in ev["nice_matched"] else '<span class=badge>absent</span>']
                   for s in j["nice"]]
    body += "<h2>Skill gap</h2>" + table(["Skill", "Kind", "In profile"], skill_rows).replace(
        ">done<", ">present<").replace(">failed<", ">missing<")
    body += ("<h2>Explanation</h2><div class=card><p><span class=badge>Deterministic template · no LLM</span></p>"
             f"<p>{e(agent.explain(ev))}</p><p class=muted>An LLM-written explanation is not generated in this demo. "
             "In the platform, the governed backend worker's <code>evaluate_fit</code> job would produce one, "
             "labelled as model output.</p></div>")
    return page(j["title"], body, "/agent")


def candidate_card() -> str:
    c = agent.CANDIDATE
    return (f'<h2>Candidate profile</h2><div class=card><dl><dt>Name</dt><dd>{e(c["name"])}</dd>'
            f'<dt>Headline</dt><dd>{e(c["headline"])}</dd><dt>Experience</dt><dd>{e(c["years"])} years</dd>'
            f'<dt>Locations</dt><dd>{e(", ".join(c["locations"]))}</dd>'
            f'<dt>Employment types</dt><dd>{e(", ".join(c["employment_types"]))}</dd>'
            f'<dt>Skills</dt><dd>{e(", ".join(c["skills"]))}</dd></dl></div>')


def method_card() -> str:
    return "<h2>Scoring method</h2><div class=card><ul class=plain>" + "".join(
        f"<li>{e(m)}</li>" for m in agent.METHOD) + "</ul></div>"
