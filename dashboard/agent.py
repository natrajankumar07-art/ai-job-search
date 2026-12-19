"""Deterministic job-search agent for the dashboard demo (Phase 4).

Everything here is local and synthetic:
  - the jobs and the candidate below are invented demo data, labelled as such on every page;
  - matching is a documented formula (METHOD), with no LLM call and no network access;
  - the only side effect is an in-memory decision log. An approved action is
    *simulated*: nothing is written to disk, sent, submitted or queued for Claude Code.

The agent loop: parse the goal -> plan the steps -> search the job tool -> evaluate each
job against the profile -> rank -> propose actions that wait for the candidate's explicit
decision -> summarise what ran.
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import quote_plus

DEMO_LABEL = "Synthetic demo data"

CANDIDATE = {
    "name": "Demo Candidate (synthetic)",
    "headline": "AI strategy and transformation manager, financial services",
    "years": 5,
    "locations": ["Dubai", "Abu Dhabi", "Remote"],
    "employment_types": ["Full-time", "Contract"],
    "skills": ["AI strategy", "Agentic AI", "LLM applications", "AI governance", "Product discovery",
               "Stakeholder management", "Financial services", "Python", "SQL", "Go-to-market",
               "Program management", "Business case"],
}

# Fictional employers ("Synthetic" in every name) so no demo row can be mistaken for a real posting.
JOBS = [
    {"id": "j01", "title": "AI Transformation Manager", "company": "Synthetic Bank Gulf", "location": "Dubai",
     "employment_type": "Full-time", "min_years": 4,
     "required": ["AI strategy", "Stakeholder management", "Financial services", "Business case"],
     "nice": ["AI governance", "Agentic AI"]},
    {"id": "j02", "title": "Senior Product Manager, Agentic AI", "company": "Synthetic Cloud Labs", "location": "Remote",
     "employment_type": "Full-time", "min_years": 5,
     "required": ["Product discovery", "Agentic AI", "LLM applications", "Go-to-market"],
     "nice": ["Python", "SQL"]},
    {"id": "j03", "title": "AI Governance Lead", "company": "Synthetic Insurance Co", "location": "Abu Dhabi",
     "employment_type": "Full-time", "min_years": 6,
     "required": ["AI governance", "Model risk management", "Financial services", "Regulatory reporting"],
     "nice": ["Stakeholder management"]},
    {"id": "j04", "title": "Machine Learning Engineer", "company": "Synthetic Vision AI", "location": "Riyadh",
     "employment_type": "Full-time", "min_years": 3,
     "required": ["Python", "PyTorch", "MLOps", "Kubernetes"],
     "nice": ["LLM applications"]},
    {"id": "j05", "title": "Founder's Office Associate, AI Ventures", "company": "Synthetic Venture Studio",
     "location": "Dubai", "employment_type": "Full-time", "min_years": 3,
     "required": ["Business case", "Go-to-market", "AI strategy"],
     "nice": ["Program management", "Financial services"]},
    {"id": "j06", "title": "Enterprise AI Consultant", "company": "Synthetic Advisory Partners", "location": "Riyadh",
     "employment_type": "Contract", "min_years": 5,
     "required": ["AI strategy", "Stakeholder management", "Program management", "Arabic"],
     "nice": ["Financial services", "AI governance"]},
    {"id": "j07", "title": "Data Analyst, Payments", "company": "Synthetic Pay", "location": "Dubai",
     "employment_type": "Full-time", "min_years": 2,
     "required": ["SQL", "Tableau", "Payments analytics"],
     "nice": ["Python", "Financial services"]},
    {"id": "j08", "title": "AI Program Manager", "company": "Synthetic Health Systems", "location": "Remote",
     "employment_type": "Contract", "min_years": 4,
     "required": ["Program management", "LLM applications", "Stakeholder management"],
     "nice": ["AI governance", "Healthcare"]},
    {"id": "j09", "title": "Head of AI Strategy", "company": "Synthetic Capital Group", "location": "Dubai",
     "employment_type": "Full-time", "min_years": 12,
     "required": ["AI strategy", "Executive leadership", "P&L ownership", "Financial services"],
     "nice": ["AI governance"]},
    {"id": "j10", "title": "Sales Development Representative, AI", "company": "Synthetic SaaS", "location": "Dubai",
     "employment_type": "Full-time", "min_years": 1,
     "required": ["Outbound prospecting", "Cold calling", "CRM hygiene"],
     "nice": ["Go-to-market"]},
]

WEIGHTS = {"required": 0.55, "nice": 0.15, "experience": 0.15, "location": 0.15}
METHOD = [
    "Required skills: share of the posting's required skills found in the profile (55%).",
    "Nice-to-have skills: share of the nice-to-have skills found in the profile (15%).",
    "Experience: 1 if profile years >= minimum, 0.5 if one year short, otherwise 0 (15%).",
    "Location and type: 1 if the location and the employment type are both acceptable, 0.5 if one is, else 0 (15%).",
    "Score = 100 x the weighted sum, rounded. Strong match: score >= 75 and >= 75% of required skills. "
    "Weak match: score < 50 or under half the required skills. Otherwise Potential match.",
    "Skills are compared by exact name, case-insensitive. No synonyms, no embeddings, no LLM.",
]
LOCATIONS = sorted({j["location"] for j in JOBS})
EMPLOYMENT_TYPES = sorted({j["employment_type"] for j in JOBS})
STOP = {"a", "an", "and", "the", "for", "in", "of", "or", "to", "with", "role", "roles", "job", "jobs", "find",
        "me", "my", "i", "want", "looking", "search", "position", "positions", "based", "on", "at"}
MAX_GOAL = 1000
MAX_GOAL_ENCODED = 2800  # the decision form carries the goal and the server caps its body at 4096 bytes
# Words that carry no meaning at the edge of an excluded term ("any pure sales roles" -> "sales").
FILLER = STOP | {"any", "all", "pure", "purely", "mainly", "mostly", "only", "that", "which", "are", "is", "be",
                 "require", "requires", "requiring", "involve", "involves", "involving", "please", "none", "nothing",
                 "companies", "company", "location", "locations", "based", "work", "anything", "not", "no", "limited",
                 "am", "i'm", "do", "anywhere", "must", "have", "also", "as", "well", "priorities", "priority"}
MARKERS = re.compile(
    r"\b(?P<no>(?:any(?:thing)?|everything|all) but|nothing (?:in|at|with|from|involving)"
    r"|refuse(?: to (?:work|be) (?:in|at|with|for))?|outside(?: of)?(?= (?:the )?(?:uae|united arab|ksa|saudi|dubai|abu dhabi|riyadh)\b)"
    r"|deal[- ]?breakers?(?=\s*(?::|are\b|include\b))"
    r"|exclu(?:sions?|des?|ded|ding)|avoid(?:ing)?|without|except(?: for)?|skip|other than|rather than"
    r"|instead of|(?:not|don't|dont|never|no)(?![-'])"
    r"(?! (?:only|just|limited|necessarily|preference|(?:location |type )?(?:preference|restriction)s?)\b)"
    r"(?: (?:want|wish) to (?:see|be shown)\b| (?:to )?(?:want|include|including|show|see|find|prefer|consider|interested in|looking for|target)\b)?"
    r")\b"
    r"|\b(?P<yes>priorit\w+|prefer\w*|includ(?:e|es|ing)|focus(?:ed|ing)?(?: on)?|looking for|interested in|want"
    r"|find|(?<=[,;] )only|but|however|target(?:ing)?)\b"
    r"|(?P<end>[.!?](?=\s|$))"
    r"|(?P<back>,\s*(?=(?:(?:based |located )?in|preferably|ideally)\b))", re.I)

# "sales is a deal-breaker": the excluded term comes before the marker.
DEAL_BREAKER = re.compile(r"(?:\b(?:but|however)\b|(?<=[.;:!?\n])|^)?((?:(?!\b(?:but|however)\b)[^.;:!?\n])*?)"
                          r"\s+(is|are)\s+(?:an?\s+)?(?:absolute\s+|hard\s+)?deal[- ]?breakers?\b", re.I)
# Countries a candidate may name, as the cities used in the postings.
COUNTRIES = {"saudi arabia": ("Riyadh",), "ksa": ("Riyadh",), "uae": ("Dubai", "Abu Dhabi"),
             "united arab emirates": ("Dubai", "Abu Dhabi")}


def _norm(s: str) -> str:
    return s.strip().lower()


def clip_goal(goal: str) -> str:
    """Keep the whole goal up to MAX_GOAL, and small enough to round-trip in the decision form."""
    goal = goal[:MAX_GOAL]
    while len(quote_plus(goal, errors="replace")) > MAX_GOAL_ENCODED:
        goal = goal[:-20]
    return goal


def _tokens(text: str) -> list[str]:
    """Lower-case words; hyphens count as spaces, so "full time" equals "Full-time"."""
    return re.findall(r"[a-z0-9&'+]*[a-z0-9+][a-z0-9&'+]*", text.lower().replace("\u2019", "'"))


def _contains(hay: list[str], needle: list[str], same=lambda a, b: a == b) -> bool:
    """True if needle occurs in hay as a run of whole words."""
    n = len(needle)
    return bool(n) and any(all(same(a, b) for a, b in zip(hay[i:i + n], needle)) for i in range(len(hay) - n + 1))


def _same_word(a: str, b: str) -> bool:
    """Plural and -ing forms are equal; a longer stem also matches its extensions (consulting, consultant)."""
    a, b = (re.sub(r"(ing|s)$", "", w) if len(w) > 4 else w for w in (a, b))
    return a == b or (len(b) >= 6 and a.startswith(b))


def split_goal(goal: str) -> tuple[str, list[str]]:
    """Separate the wanted text from the excluded terms. A marker such as "no", "avoid" or
    "exclude" starts an exclusion list; it ends at a full stop or at a positive marker."""
    text = goal.replace("\u2019", "'")
    text = re.sub(r"\s+(?:is|are)(?: not|n't)(?: an?)? deal[- ]?breakers?\b", " . ", text, flags=re.I)
    # "is" takes only the last listed item ("AI strategy, sales is ..."), "are" takes the list.
    text = DEAL_BREAKER.sub(lambda m: (f"{m[1]} . exclude . " if not m[1].strip() else
                                       f" . exclude {m[1]} . " if m[2].lower() == "are" or "," not in m[1] else
                                       "{0} . exclude {2} . ".format(*m[1].rpartition(","))), text)
    wanted, excluded, positive, pos = [], [], True, 0
    for m in [*MARKERS.finditer(text), None]:
        (wanted if positive else excluded).append(text[pos:m.start() if m else len(text)])
        if m:
            positive, pos = m.lastgroup != "no", m.end()
    terms = []
    for chunk in excluded:
        for item in re.split(r"[,;:/\n()]|\s-\s|\b(?:and|or|nor)\b|\s&\s", chunk, flags=re.I):
            words = _tokens(item)
            while words and words[0] in FILLER:
                words.pop(0)
            while words and words[-1] in FILLER:
                words.pop()
            if words and " ".join(words) not in terms:
                terms.append(" ".join(words))
    return " . ".join(wanted), terms


def parse_goal(goal: str) -> dict:
    """Turn a free-text goal into priorities and exclusions. Deterministic word matching.
    Locations and types named in the goal are priorities, never filters: the form sets filters."""
    text, exclusions = split_goal(goal)
    words = _tokens(text)
    locations = [x for x in LOCATIONS if _contains(words, _tokens(x))]
    types = [x for x in EMPLOYMENT_TYPES if _contains(words, _tokens(x))]
    skip = STOP | FILLER | {w for x in locations + types for w in _tokens(x)}
    keywords = list(dict.fromkeys(w for w in words if w not in skip and len(w) > 1 and not w[0].isdigit()))
    return {"keywords": keywords, "locations": locations, "employment_types": types, "exclusions": exclusions}


def excluded_by(job: dict, term: str) -> bool:
    """Whether a posting falls under an excluded term: its location, employment type, required
    skills (exact phrase), or title and company (word forms allowed)."""
    words = _tokens(term)
    return (words in (_tokens(job["location"]), _tokens(job["employment_type"]))
            or job["location"] in COUNTRIES.get(" ".join(words), ())
            or any(_contains(_tokens(s), words) for s in job["required"])
            or any(_contains(_tokens(job[k]), words, _same_word) for k in ("title", "company")))


def priorities_met(job: dict, parsed: dict) -> list[str]:
    return ([k for k in parsed["keywords"] if k in _haystack(job)]
            + [x for x in parsed["locations"] if x == job["location"]]
            + [x for x in parsed["employment_types"] if x == job["employment_type"]])


def evaluate(job: dict, profile: dict = CANDIDATE) -> dict:
    """Score one job against the profile with METHOD and return a structured recommendation."""
    have = {_norm(s) for s in profile["skills"]}
    matched = [s for s in job["required"] if _norm(s) in have]
    missing = [s for s in job["required"] if _norm(s) not in have]
    nice_matched = [s for s in job["nice"] if _norm(s) in have]
    req = len(matched) / len(job["required"]) if job["required"] else 1.0
    nice = len(nice_matched) / len(job["nice"]) if job["nice"] else 1.0
    gap_years = job["min_years"] - profile["years"]
    exp = 1.0 if gap_years <= 0 else 0.5 if gap_years == 1 else 0.0
    loc_ok = job["location"] in profile["locations"]
    type_ok = job["employment_type"] in profile["employment_types"]
    place = (loc_ok + type_ok) / 2
    parts = {"required": req, "nice": nice, "experience": exp, "location": place}
    score = round(100 * sum(WEIGHTS[k] * v for k, v in parts.items()))
    if score >= 75 and req >= 0.75:
        band = "Strong match"
    elif score < 50 or req < 0.5:
        band = "Weak match"
    else:
        band = "Potential match"
    reasons = [f"{len(matched)} of {len(job['required'])} required skills matched"]
    if missing:
        reasons.append("missing " + ", ".join(missing))
    if exp < 1:
        reasons.append(f"posting asks for {job['min_years']}+ years, profile has {profile['years']}")
    if not loc_ok:
        reasons.append(f"{job['location']} is outside the preferred locations")
    if not type_ok:
        reasons.append(f"{job['employment_type']} is not a preferred employment type")
    if band == "Strong match":
        action = "Approve to queue a tailored application draft (simulated in this demo)."
    elif band == "Potential match":
        action = ("Review the gaps first; approve only if you can evidence "
                  + (", ".join(missing) if missing else "the experience asked for") + ".")
    else:
        action = "Skip: the gaps are core requirements of the role."
    return {"job": job, "score": score, "band": band, "parts": parts, "matched": matched, "missing": missing,
            "nice_matched": nice_matched, "nice_missing": [s for s in job["nice"] if s not in nice_matched],
            "experience_gap": max(gap_years, 0), "location_ok": loc_ok, "type_ok": type_ok,
            "reason": "; ".join(reasons) + ".", "next_action": action}


def explain(ev: dict) -> str:
    """Template explanation built only from the evaluation's facts (no LLM)."""
    j = ev["job"]
    text = f"{j['title']} at {j['company']} is a {ev['band'].lower()} ({ev['score']}/100). "
    if ev["matched"]:
        text += "The profile covers " + ", ".join(ev["matched"]) + ". "
    if ev["missing"]:
        text += "It does not show " + ", ".join(ev["missing"]) + ", which the posting requires. "
    if ev["nice_matched"]:
        text += "Nice-to-haves present: " + ", ".join(ev["nice_matched"]) + ". "
    return text + ev["next_action"]


def _haystack(job: dict) -> str:
    return " ".join([job["title"], job["company"], *job["required"], *job["nice"]]).lower()


def search(keywords=(), q: str = "", location: str = "", employment_type: str = "") -> list[dict]:
    """The agent's job-search tool over the synthetic catalogue."""
    out = []
    for j in JOBS:
        hay = _haystack(j)
        if q and _norm(q) not in (j["title"] + " " + j["company"]).lower():
            continue
        if location and j["location"] != location:
            continue
        if employment_type and j["employment_type"] != employment_type:
            continue
        if keywords and not any(k in hay for k in keywords):
            continue
        out.append(j)
    return out


def run(goal: str = "", q: str = "", location: str = "", employment_type: str = "") -> dict:
    """One agent run: plan, search, evaluate, rank. Pure: same inputs, same output."""
    log = []
    full_goal, goal = goal, clip_goal(goal)
    parsed = parse_goal(goal)
    # The form is the only source of filters, so "Any" really is unrestricted.
    ignored = [x for x, known in ((location, LOCATIONS), (employment_type, EMPLOYMENT_TYPES)) if x and x not in known]
    location = location if location in LOCATIONS else ""
    employment_type = employment_type if employment_type in EMPLOYMENT_TYPES else ""
    q = q[:80]
    filters = (f"location={location or 'Any location'}; type={employment_type or 'Any employment type'}; "
               f"title/company={q or 'any'}" + (f"; unknown value ignored: {', '.join(ignored)}" if ignored else ""))
    wanted = parsed["keywords"] + parsed["locations"] + parsed["employment_types"]
    log.append(("Understand goal", "parse_goal", goal or "(no goal given)",
                f"priorities: {', '.join(wanted) or 'none'}; exclusions: {', '.join(parsed['exclusions']) or 'none'}"
                + ("; goal was too long and was shortened" if goal != full_goal else "")))
    plan = ["search_jobs", "remove exclusions", "evaluate_job for each result", "rank by score",
            "propose actions for approval"]
    log.append(("Plan", "planner", "goal + filters", " -> ".join(plan)))
    found = search(parsed["keywords"], q, location, employment_type)
    widened = False
    if not found and parsed["keywords"]:
        found = search((), q, location, employment_type)
        widened = True
    matched = len(found)
    # A term that fits no posting in the whole catalogue cannot be enforced; say so instead of implying it was.
    exclusions = [{"term": t, "enforced": any(excluded_by(j, t) for j in JOBS),
                   "removed": sum(excluded_by(j, t) for j in found)} for t in parsed["exclusions"]]
    removed = [{"job": j, "terms": terms} for j in found
               if (terms := [t for t in parsed["exclusions"] if excluded_by(j, t)])]
    found = [j for j in found if not any(excluded_by(j, t) for t in parsed["exclusions"])]
    log.append(("Retrieve jobs", "search_jobs", f"{len(JOBS)} synthetic postings; {filters}",
                f"{matched} matched" + (" after dropping goal keywords (none matched)" if widened else "")
                + f"; {matched - len(found)} removed by exclusions; {len(found)} kept"))
    results = [{**evaluate(j), "priorities_met": priorities_met(j, parsed)} for j in found]
    results.sort(key=lambda r: (-r["score"], -len(r["priorities_met"]), r["job"]["id"]))
    log.append(("Evaluate", "evaluate_job (deterministic)", f"{len(found)} jobs vs profile",
                ", ".join(f"{r['job']['id']}={r['score']}" for r in results) or "nothing to evaluate"))
    proposals = [r for r in results if r["band"] != "Weak match"]
    log.append(("Rank and propose", "ranker", "score, then goal priorities met",
                f"{len(proposals)} action(s) proposed; each waits for your explicit approval"))
    return {"goal": goal, "q": q, "location": location, "employment_type": employment_type, "filters": filters,
            "parsed": parsed, "exclusions": exclusions, "matched": matched, "excluded": matched - len(found),
            "removed": removed,
            "results": results, "log": log, "widened": widened}


def job(job_id: str) -> dict | None:
    return next((j for j in JOBS if j["id"] == job_id), None)


@dataclass
class Decisions:
    """In-memory human decisions for this server run. Nothing is persisted or sent."""
    items: dict = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def record_decision(self, job_id: str, decision: str) -> dict | None:
        j = job(job_id)
        if j is None or decision not in ("approved", "declined"):
            return None
        ev = evaluate(j)
        if decision == "approved" and ev["band"] == "Weak match":
            return None  # the agent never proposes an action for a weak match
        result = ("Simulated: an application draft for this job would now be queued. Nothing was sent, "
                  "submitted or written; no external system was contacted." if decision == "approved"
                  else "Declined: no action taken.")
        entry = {"job": j, "decision": decision, "score": ev["score"], "band": ev["band"], "result": result,
                 "at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")}
        with self.lock:
            self.items[job_id] = entry
        return entry

    def get(self, job_id: str) -> dict | None:
        with self.lock:
            return self.items.get(job_id)

    def all(self) -> list[dict]:
        with self.lock:
            return sorted(self.items.values(), key=lambda d: d["at"])
