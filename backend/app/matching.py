"""Deterministic match of a stored posting against a saved profile. No LLM, no network.

It answers two questions with evidence from the posting itself: does a deal-breaker rule the job out,
and how much of the profile does the text mention? It reads words, not meaning: judging transferable
experience is the AI evaluation's work (evaluate_fit), and its result never overrides an exclusion here.
Exclusion rules and phrase parsing are dashboard/agent.py's; they are not repeated.
"""

from __future__ import annotations

import re

from dashboard import agent

WEIGHTS = {"role": 30, "skills": 40, "experience": 15, "location": 15}
METHOD = [
    "Deal-breakers come first. A job that is mainly an excluded kind of work, or names an excluded place or term "
    "in its title, company or location, is ruled out and gets no score.",
    "Role (30): the largest share of one target role's words found in the job title.",
    "Skills (40): profile skills the posting mentions by name; six mentions, or all of a shorter list, is full marks.",
    "Experience (15): full when your years reach the first number of years the posting asks for, half when up to two short.",
    "Location (15): full for Dubai or Abu Dhabi, 9 points for the other listed preferred cities, and zero when unmatched.",
    "A part that cannot be judged (no target role saved, no years stated) is left out and the others are reweighted.",
    "This reads words, not meaning. It can miss a skill the posting describes differently.",
]
_DUTIES = re.compile(r"responsibilit|what you.?ll (?:do|be doing)|what you will do|you will:?$|the role|in this role|your (?:role|mission|impact)|key duties", re.I)
_OTHER = re.compile(r"require|qualif|you may be|about you|what you.?ll (?:need|bring)|who you are|what we|benefit|about (?:us|the)|nice to have"
                    r"|preferred|skills|experience|compensation|salary|education|equal", re.I)
_YEARS = re.compile(r"\b(\d{1,2})\s*\+?\s*(?:(?:-|\u2013|to)\s*\d{1,2}\s*\+?\s*)?(?:years?|yrs?)\b", re.I)
_PRIMARY_LOCATIONS = ("Dubai", "Abu Dhabi")
_SECONDARY_LOCATIONS = ("Singapore", "London", "New York", "San Francisco", "Bengaluru", "Mumbai", "Delhi NCR")


def location_score(place: str) -> float:
    """Return the location fraction for the fixed primary and secondary city tiers."""
    normalized = re.sub(r"[^a-z0-9]+", " ", place.casefold()).strip()
    contains = lambda city: re.search(rf"\b{re.escape(city.casefold())}\b", normalized) is not None
    if any(contains(city) for city in _PRIMARY_LOCATIONS):
        return 1.0
    if any(contains(city) for city in _SECONDARY_LOCATIONS):
        return 0.6
    return 0.0


def responsibilities(text: str) -> list[str]:
    """The lines under the posting's last responsibilities heading, or [] when there is no list to judge by.
    A later, more specific heading starts again, so the introduction above it is not counted as duties."""
    lines, inside, out = [x.strip(" \u2022-*\t") for x in text.splitlines() if x.strip()], False, []
    for line in lines:
        if len(line) <= 70 and not line.endswith((".", ";")):
            if _DUTIES.search(line):
                inside, out = True, []
                continue
            if inside and (line.endswith((":", "?")) or _OTHER.search(line)):
                break
        if inside:
            out.append(line)
    return out[:30] if len(out) > 1 else []


def _quote(text: str, words: list[str]) -> str:
    for line in re.split(r"\n+|(?<=[.;])\s+", text):
        if agent._contains(agent._tokens(line), words):
            line = " ".join(line.split())
            return line if len(line) <= 180 else line[:177].rsplit(" ", 1)[0] + "..."
    return ""


def names(data: dict, key: str) -> list[str]:
    value = data.get(key)
    return [x for x in value if isinstance(x, str) and x.strip()] if isinstance(value, list) else []


def deal_breakers(data: dict) -> dict[str, str]:
    value = data.get("deal_breakers")
    items = [value] if isinstance(value, str) and value.strip() else names(data, "deal_breakers")
    return agent.split_goal("Exclude: " + "; ".join(items))[1] if items else {}


def match(data: dict, posting: dict) -> dict:
    profile, _ = agent.profile_from(data)
    targets = [x for x in names(data, "target_roles") if agent._tokens(x)]
    text, title, place = posting["cleaned_text"], posting["title"], posting["location"] or ""

    job = {"title": title, "company": posting["company"], "location": place, "employment_type": "", "required": [],
           "responsibilities": responsibilities(text)}
    excluded, unchecked = [], []
    for term, phrase in deal_breakers(data).items():
        # A live posting's duties are free text, so an unambiguous title ("Software Engineer") counts by itself too.
        why = agent.exclusion_reason(job, term) or agent.exclusion_reason({**job, "responsibilities": []}, term)
        if not why and agent._contains(agent._tokens(place), agent._tokens(term)):
            why = f"location is {place}"
        if why:
            excluded.append({"phrase": phrase, "reason": why})
        elif not agent.excluded_families(term):
            unchecked.append({"phrase": phrase, "mentioned": _quote(text, agent._tokens(term))})

    evidence = [{"skill": s, "quote": q} for s in profile["skills"] if (q := _quote(text, agent._tokens(s)))]
    found = {x["skill"] for x in evidence}
    parts, notes = {}, {}
    if targets:
        words = set(agent._tokens(title))
        share, best = max((len(words & set(agent._tokens(t))) / len(set(agent._tokens(t))), t) for t in targets)
        parts["role"], notes["role"] = share, f'closest target role: {best}' if share else "the title shares no word with your target roles"
    parts["skills"] = min(1.0, len(evidence) / min(6, len(profile["skills"]))) if profile["skills"] else 0.0
    notes["skills"] = f"{len(evidence)} of your {len(profile['skills'])} skills are mentioned"
    years = _YEARS.search(text)
    if years and profile["years"] is not None:
        gap = int(years[1]) - profile["years"]
        parts["experience"] = 1.0 if gap <= 0 else 0.5 if gap <= 2 else 0.0
        notes["experience"] = f"the posting says {years[0]}; you have {profile['years']:g}"
    parts["location"] = location_score(place)
    notes["location"] = place or "the posting states no location"
    score = round(100 * sum(WEIGHTS[k] * v for k, v in parts.items()) / sum(WEIGHTS[k] for k in parts))
    band = "Strong match" if score >= 75 else "Potential match" if score >= 50 else "Weak match"
    return {"posting_id": posting["id"], "title": title, "company": posting["company"], "location": posting["location"],
            "url": posting["url"], "posted_at": posting["posted_at"], "found_at": posting["created_at"],
            "needs_review": posting["guard_needs_review"],
            "excluded": excluded, "unchecked": unchecked, "score": None if excluded else score,
            "band": "Excluded" if excluded else band,
            "parts": [{"name": k, "weight": WEIGHTS[k], "percent": round(100 * v), "note": notes[k]} for k, v in parts.items()],
            "evidence": evidence, "not_mentioned": [s for s in profile["skills"] if s not in found]}
