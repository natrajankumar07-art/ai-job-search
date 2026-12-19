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
     "nice": ["AI governance", "Agentic AI"],
     "category": "AI strategy and transformation",
     "responsibilities": ["Set the bank's AI transformation roadmap with business heads",
                      "Build the business case for each AI use case and track benefits",
                      "Lead adoption and change management across branches",
                      "Work with ML engineers to take approved models live"]},
    {"id": "j02", "title": "Senior Product Manager, Agentic AI", "company": "Synthetic Cloud Labs", "location": "Remote",
     "employment_type": "Full-time", "min_years": 5,
     "required": ["Product discovery", "Agentic AI", "LLM applications", "Go-to-market"],
     "nice": ["Python", "SQL"],
     "category": "Product management",
     "responsibilities": ["Own the product strategy and roadmap for an agent platform",
                      "Run customer discovery and turn it into requirements",
                      "Prioritise the backlog with the software engineering team",
                      "Plan launches with sales and marketing"]},
    {"id": "j03", "title": "AI Governance Lead", "company": "Synthetic Insurance Co", "location": "Abu Dhabi",
     "employment_type": "Full-time", "min_years": 6,
     "required": ["AI governance", "Model risk management", "Financial services", "Regulatory reporting"],
     "nice": ["Stakeholder management"],
     "category": "AI governance",
     "responsibilities": ["Define AI policy and the model approval process",
                      "Review models for fairness, risk and compliance before release",
                      "Prepare regulatory reports for the board"]},
    {"id": "j04", "title": "Machine Learning Engineer", "company": "Synthetic Vision AI", "location": "Riyadh",
     "employment_type": "Full-time", "min_years": 3,
     "required": ["Python", "PyTorch", "MLOps", "Kubernetes"],
     "nice": ["LLM applications"],
     "category": "Machine learning engineering",
     "responsibilities": ["Write production Python code for computer vision products",
                      "Train, tune and deploy PyTorch models",
                      "Maintain Kubernetes clusters and ML pipelines",
                      "Document design decisions"]},
    {"id": "j05", "title": "Founder's Office Associate, AI Ventures", "company": "Synthetic Venture Studio",
     "location": "Dubai", "employment_type": "Full-time", "min_years": 3,
     "required": ["Business case", "Go-to-market", "AI strategy"],
     "nice": ["Program management", "Financial services"],
     "category": "Venture building",
     "responsibilities": ["Build business cases for new AI ventures",
                      "Run market research and test go-to-market options",
                      "Prepare decisions for the founders"]},
    {"id": "j06", "title": "Enterprise AI Consultant", "company": "Synthetic Advisory Partners", "location": "Riyadh",
     "employment_type": "Contract", "min_years": 5,
     "required": ["AI strategy", "Stakeholder management", "Program management", "Arabic"],
     "nice": ["Financial services", "AI governance"],
     "category": "Consulting",
     "responsibilities": ["Advise clients on AI strategy and operating models",
                      "Lead stakeholder workshops in Arabic and English",
                      "Plan and govern transformation programmes"]},
    {"id": "j07", "title": "Data Analyst, Payments", "company": "Synthetic Pay", "location": "Dubai",
     "employment_type": "Full-time", "min_years": 2,
     "required": ["SQL", "Tableau", "Payments analytics"],
     "nice": ["Python", "Financial services"],
     "category": "Data analysis",
     "responsibilities": ["Analyse payment trends with SQL",
                      "Maintain Tableau dashboards for the payments team",
                      "Explain results to business managers"]},
    {"id": "j08", "title": "AI Program Manager", "company": "Synthetic Health Systems", "location": "Remote",
     "employment_type": "Contract", "min_years": 4,
     "required": ["Program management", "LLM applications", "Stakeholder management"],
     "nice": ["AI governance", "Healthcare"],
     "category": "Program management",
     "responsibilities": ["Plan and track AI programmes across hospitals",
                      "Coordinate software engineering, clinical and vendor teams",
                      "Report risks and benefits to sponsors"]},
    {"id": "j09", "title": "Head of AI Strategy", "company": "Synthetic Capital Group", "location": "Dubai",
     "employment_type": "Full-time", "min_years": 12,
     "required": ["AI strategy", "Executive leadership", "P&L ownership", "Financial services"],
     "nice": ["AI governance"],
     "category": "AI strategy and transformation",
     "responsibilities": ["Set the group's AI strategy and investment priorities",
                      "Own the P&L of the AI portfolio",
                      "Lead a team of strategy and product managers"]},
    {"id": "j10", "title": "Sales Development Representative, AI", "company": "Synthetic SaaS", "location": "Dubai",
     "employment_type": "Full-time", "min_years": 1,
     "required": ["Outbound prospecting", "Cold calling", "CRM hygiene"],
     "nice": ["Go-to-market"],
     "category": "Sales development",
     "responsibilities": ["Make outbound cold calls and send prospecting emails",
                      "Qualify leads and book demos for account executives",
                      "Meet a monthly quota of qualified meetings",
                      "Keep CRM records up to date"]},
    {"id": "j11", "title": "Research Scientist, Deep Learning", "company": "Synthetic AI Institute", "location": "Abu Dhabi",
     "employment_type": "Full-time", "min_years": 4,
     "required": ["Deep learning theory", "PyTorch", "Peer-reviewed publications"],
     "nice": ["LLM applications"],
     "category": "Machine learning research",
     "responsibilities": ["Invent novel neural network architectures",
                      "Publish papers at peer-reviewed AI conferences",
                      "Run large training experiments"]},
    # Mentions sales and ML engineering, but the work is transformation: an exclusion of either must not remove it.
    {"id": "j12", "title": "AI Sales Transformation Manager", "company": "Synthetic Telecom", "location": "Dubai",
     "employment_type": "Full-time", "min_years": 4,
     "required": ["AI strategy", "Stakeholder management", "Go-to-market", "Business case"],
     "nice": ["Agentic AI", "Program management"],
     "category": "AI strategy and transformation",
     "responsibilities": ["Redesign how sales teams use AI assistants",
                      "Build the business case and track benefits",
                      "Lead change management with sales leaders",
                      "Brief the machine learning engineering team on requirements"]},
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
    "A profile with no saved locations or employment types has no such preference: every one is acceptable.",
    "Excluding a kind of work (software or ML engineering, ML research, sales) removes a job when over half of its "
    "responsibilities are that work, or a third when its title or category also says so. A mention is not enough.",
]
LOCATIONS = sorted({j["location"] for j in JOBS})
EMPLOYMENT_TYPES = sorted({j["employment_type"] for j in JOBS})
STOP = {"a", "an", "and", "the", "for", "in", "of", "or", "to", "with", "role", "roles", "job", "jobs", "find",
        "me", "my", "i", "want", "looking", "search", "position", "positions", "based", "on", "at"}
MAX_GOAL = 4000
MAX_GOAL_ENCODED = 12000  # the dashboard's decision form carries the goal; its server caps a body at 16 KiB
# Words that carry no meaning at the edge of an excluded term ("any pure sales roles" -> "sales").
FILLER = STOP | {"any", "all", "pure", "purely", "mainly", "mostly", "only", "that", "which", "are", "is", "be",
                 "require", "requires", "requiring", "involve", "involves", "involving", "please", "none", "nothing",
                 "companies", "company", "location", "locations", "based", "work", "anything", "not", "no", "limited",
                 "such", "like", "am", "i'm", "do", "anywhere", "must", "have", "also", "as", "well", "priorities", "priority"}
MARKERS = re.compile(
    r"(?<!-)\b(?P<no>(?:any(?:thing)?|everything|all) but|nothing (?:in|at|with|from|involving)"
    r"|refuse(?: to (?:work|be) (?:in|at|with|for))?|outside(?: of)?(?= (?:the )?(?:uae|united arab|ksa|saudi|dubai|abu dhabi|riyadh)\b)"
    r"|deal[- ]?breakers?(?=\s*(?::|are\b|include\b))"
    r"|exclu(?:sions?|des?|ded|ding)|avoid(?:ing)?|without|except(?: for)?|skip|other than|rather than"
    r"|instead of|(?:not|don't|dont|never|no)(?![-'])"
    r"(?! (?:only|just|limited|necessarily|preference|(?:location |type )?(?:preference|restriction)s?)\b)"
    r"(?: (?:want|wish) to (?:see|be shown)\b| (?:to )?(?:want|include|including|show|see|find|prefer|consider|interested in|looking for|target)\b)?"
    r")\b"
    r"|(?<!-)\b(?P<yes>priorit\w+|prefer\w*|includ(?:e|es|ing)|focus(?:ed|ing)?(?: on)?|looking for|interested in|want"
    r"|find|(?<=[,;] )only|but|however|target(?:ing)?)\b(?!-)"
    r"|(?P<heading>\n\s*(?=(?:goals?|(?:preferred |target )?(?:locations?|roles?)|employment(?: types?)?"
    r"|(?:other )?preferences?|(?:must|nice)[- ]haves?)\s*:))"
    r"|(?P<end>[.!?](?=\s|$))"
    r"|(?P<back>,\s*(?=(?:(?:based |located )?in|preferably|ideally)\b))", re.I)

# "sales is a deal-breaker": the excluded term comes before the marker.
DEAL_BREAKER = re.compile(r"(?:\b(?:but|however)\b|(?<=[.;:!?\n])|^)?((?:(?!\b(?:but|however)\b)[^.;:!?\n])*?)"
                          r"\s+(is|are)\s+(?:an?\s+)?(?:absolute\s+|hard\s+)?deal[- ]?breakers?\b", re.I)
# Countries a candidate may name, as the cities used in the postings.
COUNTRIES = {"saudi arabia": ("Riyadh",), "ksa": ("Riyadh",), "uae": ("Dubai", "Abu Dhabi"),
             "united arab emirates": ("Dubai", "Abu Dhabi")}


# Kinds of work a candidate can exclude. A term names one only when nothing else is left of it once
# QUALIFIERS are removed, so "sales operations" or "data engineering" stays a plain phrase.
QUALIFIERS = FILLER | {"deep", "hands", "heavy", "focused", "oriented", "led", "driven", "primarily", "primary", "main",
                       "exclusively", "hardcore", "where", "whose", "responsibility", "responsibilities", "duties"}
_BUILDER = r"(?:engineer(?:s|ing)?|developers?|programm(?:ers?|ing)|cod(?:ers?|ing))"
FAMILIES = {
    "software engineering": re.compile(rf"(?:(?:software|backend|frontend|full stack|web) )*{_BUILDER}|software development|swe"),
    "machine learning engineering": re.compile(rf"(?:(?:ai|ml) )+(?:software )?(?:{_BUILDER}|development)|mlops"),
    "machine learning research": re.compile(r"(?:applied )?(?:(?:ai|ml) )+(?:research(?: scientists?| engineers?)?|researchers?|scientists?)"
                                            r"|research scientists?"),
    "sales": re.compile(r"(?:(?:outbound|inside|direct|field|b2b|saas|software|tech|ai) )*(?:sales|selling|telesales)"
                        r"(?: (?:development|outreach|representatives?|reps?|executives?))*"
                        r"|business development|lead generation|sdrs?|bdrs?"),
}
# What shows that a responsibility, a title or a category is that work; "not" is what shows it is something else.
_ENGINEERING = {
    "duty": re.compile(r"\b(?:writ|build|develop|train|tune|deploy|maintain|implement|debug|ship|review|fix|optimi[sz]|cod)\w*\b.*"
                       r"\b(?:code|software|models?|pipelines?|apis?|infrastructure|clusters?|kubernetes|microservices?|bugs?"
                       r"|distributed systems|inference)\b"),
    "not": re.compile(r"business case|operating model|governance|polic|\brisk|compliance|strateg|roadmap|requirement|adoption"
                      r"|financial|revenue|\b(?:with|brief|coordinate)\b.*\b(?:engineer|developer|team|vendor)"),
    "title": re.compile(r"^(?!.*\b(?:manager|director|head|product|strategy|transformation|sales)\b).*\b(?:engineer|developer|programmer)\b"),
    "category": re.compile(r"software|machine learning engineering|ml engineering|ai engineering")}
EVIDENCE = {
    "software engineering": _ENGINEERING, "machine learning engineering": _ENGINEERING,
    "machine learning research": {
        "duty": re.compile(r"\b(?:publish|papers?|novel|state-of-the-art|neural|training experiments|research)\b"),
        "not": re.compile(r"\b(?:market|user|customer|desk) research|strateg|roadmap|\bwith\b.*\bresearch"),
        "title": re.compile(r"\bresearch (?:scientist|engineer)|\bresearcher\b|\bapplied scientist\b"),
        "category": re.compile(r"\b(?:machine learning|ml|ai|deep learning) research\b")},
    "sales": {
        "duty": re.compile(r"\bcold[- ]call|\bprospect|\boutbound\b|\bqualify\w* .*leads|\bgenerat\w* .*leads|\bquota\b|\bcommission\b"
                           r"|\bbook\w* (?:demos|meetings)|\bupsell|\bclos\w+ (?:deals|sales)|\bsales targets?\b"),
        "not": re.compile(r"strateg|transform|redesign|change management|business case|operating model"),
        "title": re.compile(r"^(?!.*\b(?:transformation|strategy|operations|enablement|product|engineer)\b)"
                            r".*\b(?:sales|account executive|business development)\b"),
        "category": re.compile(r"^(?:sales|business development)")},
}
ABOUT_ML = re.compile(r"\b(?:machine learning|deep learning|ml|mlops|pytorch|tensorflow|neural)\b", re.I)


def _norm(s: str) -> str:
    return s.strip().lower()


def clip_goal(goal: str) -> str:
    """Keep the whole goal up to MAX_GOAL, and small enough to round-trip in the decision form."""
    kept = goal[:MAX_GOAL]
    while len(quote_plus(kept, errors="replace")) > MAX_GOAL_ENCODED:
        kept = kept[:-20]
    if kept != goal and " " in kept and not goal[len(kept)].isspace():
        kept = kept.rpartition(" ")[0]  # never leave half a word behind to be read as a term
    return kept


def _tokens(text: str) -> list[str]:
    """Lower-case words; hyphens count as spaces, so "full time" equals "Full-time"."""
    return re.findall(r"[a-z0-9&'+]*[a-z0-9+][a-z0-9&'+]*", text.lower().replace("\u2019", "'"))


def _contains(hay: list[str], needle: list[str], same=lambda a, b: a == b) -> bool:
    """True if needle occurs in hay as a run of whole words."""
    n = len(needle)
    return bool(n) and any(all(same(a, b) for a, b in zip(hay[i:i + n], needle)) for i in range(len(hay) - n + 1))


def _same_word(a: str, b: str) -> bool:
    """Plural and -ing forms are equal; a longer stem also matches its extensions (consulting, consultant).
    An account is a customer, accounting is a profession: those two never match."""
    if (a in ("account", "accounts")) != (b in ("account", "accounts")):
        return False
    a, b = (re.sub(r"(ing|s)$", "", w) if len(w) > 4 else w for w in (a, b))
    return a == b or (len(b) >= 6 and a.startswith(b))


def split_goal(goal: str) -> tuple[str, dict[str, str]]:
    """Separate the wanted text from the excluded terms, each with the words the user wrote. A marker
    such as "no", "avoid" or "exclude" starts an exclusion list, inline or as bullets; it ends at a
    full stop, at a positive marker or at the next heading."""
    text = goal.replace("\u2019", "'").replace("\r\n", "\n")
    text = re.sub(r"(?m)^[ \t]*(?:[-*\u2022\u2013]|\d{1,2}[.)])[ \t]+", "", text)  # list bullets and numbers
    text = re.sub(r"\.[ \t]*\n", ".\n", re.sub(r":\s*\n\s*", ": ", text))
    text = re.sub(r"\b(e\.g|i\.e)\.", "", text, flags=re.I)
    text = re.sub(r"\s+(?:is|are)(?: not|n't)(?: an?)? deal[- ]?breakers?\b", " . ", text, flags=re.I)
    # "is" takes only the last listed item ("AI strategy, sales is ..."), "are" takes the list.
    text = DEAL_BREAKER.sub(lambda m: (f"{m[1]} . exclude . " if not m[1].strip() else
                                       f" . exclude {m[1]} . " if m[2].lower() == "are" or "," not in m[1] else
                                       "{0} . exclude {2} . ".format(*m[1].rpartition(","))), text)
    wanted, excluded, positive, pos = [], [], True, 0
    for m in [*MARKERS.finditer(text), None]:
        if m and not positive and m[0].lower() == "including":
            continue  # "exclude engineering, including ML engineering" carries the exclusion on
        (wanted if positive else excluded).append(text[pos:m.start() if m else len(text)])
        if m:
            positive, pos = m.lastgroup != "no", m.end()
    terms = {}
    for chunk in excluded:
        # "AI/ML research" is one thing; every other slash separates two.
        for item in re.split(r"[,;:\n()]|/(?<!\bai/)|/(?!ml\b)|\s-\s|\b(?:and|or|nor|including)\b|\s&\s", chunk, flags=re.I):
            words = _tokens(item)
            while words and words[0] in FILLER:
                words.pop(0)
            while words and words[-1] in FILLER:
                words.pop()
            if words:
                terms.setdefault(" ".join(words), " ".join(item.split()).strip(" .-\"'"))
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
    return {"keywords": keywords, "locations": locations, "employment_types": types,
            "exclusions": list(exclusions), "phrases": exclusions}


def excluded_families(term: str) -> list[str]:
    """The kinds of work an excluded term names: "pure software engineering", "sales-only", "deep ML research"."""
    text = re.sub(r"\b(?:machine|deep) learning\b", "ml", " ".join(_tokens(term)))
    words = text.replace("artificial intelligence", "ai").split()
    core = " ".join(w for w in words if w not in QUALIFIERS)
    if core in ("ml", "ai ml") and ("deep" in words or "deep learning" in term.lower()):
        return ["machine learning engineering", "machine learning research"]
    return [family for family, pattern in FAMILIES.items() if pattern.fullmatch(core)]


def primarily(job: dict, family: str) -> str:
    """Why a job is mainly this kind of work, judged on its responsibilities; "" when it is not.
    Title and category support the judgement, and decide alone only when no responsibilities are given."""
    seen, duties = EVIDENCE[family], job.get("responsibilities", [])
    if family == "machine learning engineering" and not ABOUT_ML.search(
            " ".join([job["title"], job.get("category", ""), *job["required"], *duties])):
        return ""
    hits = [d for d in duties if seen["duty"].search(d.lower()) and not seen["not"].search(d.lower())]
    labels = [f'{name} "{job[name]}"' for name in ("title", "category") if seen[name].search(job.get(name, "").lower())]
    if duties and not (2 * len(hits) > len(duties) or labels and 3 * len(hits) >= len(duties)):
        return ""
    if not duties and not labels:
        return ""
    facts = [f'{len(hits)} of {len(duties)} responsibilities, such as "{hits[0]}"'] if hits else []
    return f"mainly {family}: " + "; ".join(facts + labels)


def exclusion_reason(job: dict, term: str) -> str:
    """Why a posting falls under an excluded term, or "". A term that names a kind of work is judged on what
    the job mainly does. Any other term must be the job's location, employment type or a required skill, or
    appear in its title, company or category, or in at least half of its responsibilities."""
    families = excluded_families(term)
    if families:
        return next((why for f in families if (why := primarily(job, f))), "")
    words = _tokens(term)
    if words == _tokens(job["location"]) or job["location"] in COUNTRIES.get(" ".join(words), ()):
        return f"location is {job['location']}"
    if words == _tokens(job["employment_type"]):
        return f"employment type is {job['employment_type']}"
    for skill in job["required"]:
        if _contains(_tokens(skill), words):
            return f"requires {skill}"
    for name in ("title", "company", "category"):
        if _contains(_tokens(job.get(name, "")), words, _same_word):
            return f'{name} is "{job[name]}"'
    duties = job.get("responsibilities", [])
    hits = [d for d in duties if _contains(_tokens(d), words, _same_word)]
    if hits and 2 * len(hits) >= len(duties):
        return f'{len(hits)} of {len(duties)} responsibilities, such as "{hits[0]}"'
    return ""


def profile_from(data: dict) -> tuple[dict, list[str]]:
    """A saved profile's data as the scoring input, and the fields it still lacks. Nothing is filled in."""
    def names(key):
        value = data.get(key)
        return [x.strip() for x in value if isinstance(x, str) and x.strip()] if isinstance(value, list) else []
    years = data.get("years")
    known = isinstance(years, (int, float)) and not isinstance(years, bool) and 0 <= years <= 80
    profile = {"skills": names("skills"), "years": years if known else None, "locations": names("locations"),
               "employment_types": names("employment_types")}
    return profile, [k for k, ok in (("skills", profile["skills"]), ("years", known)) if not ok]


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
    accepts = lambda value, wanted: not wanted or _norm(value) in {_norm(w) for w in wanted}
    loc_ok = accepts(job["location"], profile["locations"])
    type_ok = accepts(job["employment_type"], profile["employment_types"])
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


def run(goal: str = "", q: str = "", location: str = "", employment_type: str = "", profile: dict = CANDIDATE) -> dict:
    """One agent run for one profile: plan, search, evaluate, rank. Pure: same inputs, same output."""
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
                f"priorities: {', '.join(wanted) or 'none'}; exclusions: {', '.join(parsed['phrases'].values()) or 'none'}"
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
    # A plain phrase that fits no posting in the whole catalogue cannot be enforced; say so instead of implying it was.
    # A kind of work is always checked, because every posting states its responsibilities.
    removed = [{"job": j, "terms": list(why), "reasons": [{"phrase": parsed["phrases"][t], "reason": r} for t, r in why.items()]}
               for j in found if (why := {t: r for t in parsed["exclusions"] if (r := exclusion_reason(j, t))})]
    exclusions = [{"term": t, "phrase": parsed["phrases"][t],
                   "enforced": bool(excluded_families(t)) or any(exclusion_reason(j, t) for j in JOBS),
                   "removed": sum(t in x["terms"] for x in removed)} for t in parsed["exclusions"]]
    gone = {x["job"]["id"] for x in removed}
    found = [j for j in found if j["id"] not in gone]
    log.append(("Retrieve jobs", "search_jobs", f"{len(JOBS)} synthetic postings; {filters}",
                f"{matched} matched" + (" after dropping goal keywords (none matched)" if widened else "")
                + f"; {matched - len(found)} removed by exclusions; {len(found)} kept"))
    results = [{**evaluate(j, profile), "priorities_met": priorities_met(j, parsed)} for j in found]
    results.sort(key=lambda r: (-r["score"], -len(r["priorities_met"]), r["job"]["id"]))
    log.append(("Evaluate", "evaluate_job (deterministic)", f"{len(found)} jobs vs profile",
                ", ".join(f"{r['job']['id']}={r['score']}" for r in results) or "nothing to evaluate"))
    proposals = [r for r in results if r["band"] != "Weak match"]
    log.append(("Rank and propose", "ranker", "score, then goal priorities met",
                f"{len(proposals)} action(s) proposed; each waits for your explicit approval"))
    return {"goal": goal, "q": q, "location": location, "employment_type": employment_type, "filters": filters,
            "parsed": parsed, "exclusions": exclusions, "matched": matched, "excluded": matched - len(found),
            "removed": removed, "shortened": goal != full_goal,
            "results": results, "log": log, "widened": widened}


def job(job_id: str) -> dict | None:
    return next((j for j in JOBS if j["id"] == job_id), None)


@dataclass
class Decisions:
    """In-memory human decisions for this server run. Nothing is persisted or sent."""
    items: dict = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def record_decision(self, job_id: str, decision: str, profile: dict = CANDIDATE) -> dict | None:
        j = job(job_id)
        if j is None or decision not in ("approved", "declined"):
            return None
        ev = evaluate(j, profile)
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
