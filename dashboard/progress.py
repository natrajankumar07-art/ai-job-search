"""Where an application stands and what to do next, derived only from what is recorded.

Pure functions: no file, database or network access, and nothing here changes
state. Every date comes from a record (tracker, outcome.md, audit log). A date
that is absent stays absent; nothing is estimated.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timezone

JOURNEY = ("Draft prepared", "Package verified", "Awaiting review", "Approval pending", "Approved",
           "Ready for manual handoff", "Submitted", "Outcome pending")
REVIEW, PENDING, APPROVED, READY, SUBMITTED, OUTCOME = 2, 3, 4, 5, 6, 7
POSITION = {"prepared": REVIEW, "approval_expired": REVIEW, "pending_approval": PENDING, "approved": APPROVED,
            "submission_failed": APPROVED, "handed_off": READY, "submitted": OUTCOME}
STOPPED = ("rejected", "invalidated", "superseded")
EVENT_POSITION = {"token_issued": PENDING, "approved": APPROVED, "handoff_ready": READY, "submitted": SUBMITTED}
CLOSED = ("hired", "rejected", "no_response", "offer_declined", "withdrawn")  # /outcome's Final statuses

_DATE = r"\d{4}-\d{2}-\d{2}"
# Only an explicitly written due date counts ("follow up on/by/due 2026-01-31"); "followed up <date>" is past.
FOLLOW_UP_DUE = re.compile(rf"\bfollow[- ]?up\s+(?:is\s+)?(?:due(?:\s+(?:on|by))?|on|by)\s*:?\s*({_DATE})\b", re.I)
FOLLOWED_UP = re.compile(rf"\bfollowed up\s+(?:on\s+)?({_DATE})\b", re.I)


def parse_day(text) -> date | None:
    if not isinstance(text, str) or not re.fullmatch(_DATE, text.strip()):
        return None
    try:
        return date.fromisoformat(text.strip())
    except ValueError:
        return None


def parse_stamp(text) -> datetime | None:
    try:
        return datetime.strptime(str(text), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def status_key(text) -> str:
    """Tracker status in /outcome's spelling ("no response" is read as no_response)."""
    return "_".join(str(text or "").casefold().split())


def command_name(text) -> str:
    """A company or role as it may appear in a command to copy: no control, quote or shell characters."""
    kept = "".join(ch if ch.isalnum() or ch in " .,-_+" else " " for ch in str(text or ""))
    return " ".join(kept.split())[:80]


# ---------------------------------------------------------------- packages

def effective_status(status: str, code_expires_at, now: datetime) -> str:
    """The database keeps pending_approval until a tool next sweeps it; an expired code is already unusable."""
    expires = parse_stamp(code_expires_at)
    return "approval_expired" if status == "pending_approval" and expires and expires <= now else status


def journey(status: str, integrity_ok: bool, events: list[str], outcome: str | None = None) -> list[dict]:
    """The eight steps with a state: done, current, todo, failed or stopped."""
    stopped = status in STOPPED
    if stopped:
        at = max([REVIEW] + [EVENT_POSITION.get(name, 0) for name in events])
    else:
        at = POSITION.get(status, 0)
    finished = status == "submitted" and outcome in CLOSED
    steps = []
    for i, label in enumerate(JOURNEY):
        if i < at:
            state = "done"
        elif i == at:
            state = "stopped" if stopped else "done" if finished else "current"
        else:
            state = "todo"
        if i == 1 and not integrity_ok:
            state = "failed"
        if i == OUTCOME and finished:
            label = f"Outcome recorded: {outcome.replace('_', ' ')}"
        steps.append({"label": label, "state": state})
    return steps


def package_next(p: dict, now: datetime) -> dict:
    """{"text", "command", "where"} for a package. The dashboard itself performs none of these."""
    pid, version, status = p["package_id"], p["version"], p["status"]
    rebuild = f"/package {command_name(p['company'])} {command_name(p['role'])}"
    claude, terminal = "in Claude Code", "in your own terminal"

    def step(text, command=None, where=None):
        return {"text": text, "command": command, "where": where}

    if status == "superseded":
        return step("A newer version replaced this package. Use the latest version.")
    if status == "rejected":
        return step("You rejected this package. Nothing further will happen with it.")
    if status == "submitted":
        if p.get("outcome") in CLOSED:
            return step(f"Closed: {p['outcome'].replace('_', ' ')}. No action needed.")
        return step("Submitted by you. When you hear back, record it.", f"/outcome {command_name(p['company'])}", claude)
    if status == "invalidated" or not p["integrity"]["ok"]:
        return step("Do not use this package: its files no longer match what was recorded. Build a new version.",
                    rebuild, claude)
    if p.get("needs_input"):
        return step(f"{p['needs_input']} form answer(s) still need your input, so approval would be refused. "
                    "Give Claude the answers and build a new version.", rebuild, claude)
    if status in ("prepared", "approval_expired"):
        why = "The approval code expired. " if status == "approval_expired" else "Not reviewed yet. "
        return step(why + "Ask Claude Code to create the Gmail review draft for this exact package and version. "
                    "It is only a draft to yourself; nothing is sent.",
                    f"Create the Gmail review draft for {pid} version {version}", claude)
    if status == "pending_approval":
        return step("Read the review email draft, then approve with the code from its attachment. "
                    "Opening the email does not approve anything.",
                    f"python3 tools/approval_store.py approve {pid} --version {version}", terminal)
    if status in ("approved", "submission_failed", "handed_off") and p.get("tracker_status") not in (None, "drafted"):
        return step(f"The tracker already records this application as {p['tracker_status'].replace('_', ' ')}. "
                    "Do not submit it again; correct whichever record is wrong.",
                    f"/outcome {command_name(p['company'])}", claude)
    if status in ("approved", "submission_failed"):
        failed = "The last submission attempt was recorded as failed. " if p.get("last_attempt_failed") else ""
        return step(failed + "Approved, but not submitted. Check the vacancy is still open and get your handoff sheet.",
                    f"/handoff {pid} {version}", claude)
    if status == "handed_off":
        expires = parse_stamp(p.get("handoff_expires_at"))
        if expires and expires <= now:
            return step("The 24-hour handoff has expired and no submission is recorded. If you have not applied, "
                        "run the check again; if you have, tell Claude Code so it can be recorded.",
                        f"/handoff {pid} {version}", claude)
        return step("Not submitted yet. Apply yourself on the official posting, then tell Claude Code the result.",
                    f"I submitted {pid} version {version}", "in Claude Code, only after you have really submitted it")
    return step("Unrecognised package status. Check it before doing anything.",
                f"python3 tools/approval_store.py status {pid}", terminal)


# ---------------------------------------------------------------- applications

def parse_outcome(text: str, stages: str) -> dict:
    """Status, resolution date and stage ticks of an outcome.md. Its notes are not read."""
    status = re.search(r"^\*\*Status:\*\*[ \t]*([a-z_]+)[ \t]*$", text, re.M | re.I)
    resolved = re.search(rf"^\*\*Date resolved:\*\*[ \t]*({_DATE})\b", text, re.M)
    milestones = []
    for tick, label in re.findall(r"^- \[([ xX])\][ \t]*(.+)$", stages, re.M):
        when = re.search(rf"\(({_DATE})\)", label)
        milestones.append({"label": re.sub(rf"\s*\({_DATE}\)", "", label).strip()[:120], "reached": tick in "xX",
                           "date": parse_day(when.group(1)) if when else None})
    return {"status": status.group(1).lower() if status else None,
            "resolved": parse_day(resolved.group(1)) if resolved else None, "milestones": milestones}


def history(row: dict, outcome: dict, package_events: list[dict], today: date) -> list[dict]:
    """Every dated record for one application, oldest first: {"date", "text", "source"}."""
    items = []

    def add(day, text, source):
        if day:
            items.append({"date": day, "text": text, "source": source})

    drafted = status_key(row.get("status")) == "drafted"
    add(parse_day(row.get("date")), "Documents drafted" if drafted else "Applied", "tracker")
    notes = str(row.get("notes") or "")
    due = {m.start(1) for m in FOLLOW_UP_DUE.finditer(notes)}
    sent = {m.start(1) for m in FOLLOWED_UP.finditer(notes)}
    for m in re.finditer(rf"(?<!\d){_DATE}(?!\d)", notes):
        if m.start() not in due:
            add(parse_day(m.group(0)), "Follow-up sent" if m.start() in sent else "Tracker note", "tracker notes")
    for stage in outcome["milestones"]:
        if stage["reached"]:
            add(stage["date"], f"Reached: {stage['label']}", "outcome.md")
    add(outcome["resolved"], f"Resolved: {(outcome['status'] or 'unknown').replace('_', ' ')}", "outcome.md")
    for event in package_events:
        stamp = parse_stamp(event["at"])
        if stamp:
            add(stamp.astimezone().date(), f"Package v{event['version']}: {event['event'].replace('_', ' ')}", "audit log")
    unique = {(i["date"], i["text"], i["source"]): i for i in items}
    return sorted((i for i in unique.values() if i["date"] <= today), key=lambda i: i["date"])


def application(row: dict, outcome: dict, package_events: list[dict], today: date) -> dict:
    """Activity, follow-ups and interviews for one tracker row."""
    status = status_key(row.get("status"))
    past = history(row, outcome, package_events, today)
    # A code expiring is the clock running out, not something you or the employer did.
    acted = [i for i in past if not i["text"].endswith(": expired")]
    last = acted[-1]["date"] if acted else None
    closed = status in CLOSED
    due = []
    if not closed and status != "drafted":
        due = sorted({d for d in (parse_day(x) for x in FOLLOW_UP_DUE.findall(str(row.get("notes") or ""))) if d})
        sent = [i["date"] for i in past if i["text"] == "Follow-up sent"]
        due = [d for d in due if not any(s >= d for s in sent)]
    planned = [] if closed else sorted(
        (m for m in outcome["milestones"] if not m["reached"] and m["date"] and m["date"] >= today),
        key=lambda m: m["date"])
    return {"status": status, "closed": closed, "history": past, "last_activity": last,
            "days_since": (today - last).days if last else None, "follow_ups": due,
            "follow_up_due": bool(due and due[0] <= today), "planned": planned,
            "milestones": [m for m in outcome["milestones"] if m["reached"] or m["date"]]}


def application_next(row: dict, info: dict, package: dict | None) -> dict:
    company = command_name(row.get("company"))
    name = f"{company} {command_name(row.get('role'))}".strip()

    def step(text, command=None, where="in Claude Code"):
        return {"text": text, "command": command, "where": where if command else None}

    status = info["status"]
    if info["closed"]:
        return step("Closed. No action needed.")
    if status == "drafted":
        if package and package["status"] == "submitted":
            return step("You recorded a submission, but the tracker still says drafted. Update it.",
                        f"/outcome {name}")
        if package and package["status"] not in STOPPED:
            return package["next"]
        return step("Drafted, not submitted. Build a package to review it.", f"/package {name}")
    if status == "offer":
        return step("Offer stage. Record your decision when you make it.", f"/outcome {name}")
    if info["planned"]:
        nxt = info["planned"][0]
        return step(f"{nxt['label']} is recorded for {nxt['date'].isoformat()}. Prepare for it.", f"/interview {name}")
    if info["follow_up_due"]:
        return step(f"A follow-up was recorded as due on {info['follow_ups'][0].isoformat()}. "
                    "Claude drafts it; you send it yourself.", f"/outcome followup {company}")
    if status == "interview":
        return step("Interviewing. Prepare for the next round, and record each stage with /outcome.", f"/interview {name}")
    if status == "applied":
        return step("Waiting for a reply. Record any news when it arrives.", f"/outcome {name}")
    return step("The tracker status is not one this workflow recognises. Correct it.", f"/outcome {name}")
