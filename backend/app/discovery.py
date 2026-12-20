"""Live job discovery from public job boards that employers publish for this purpose.

Source: Greenhouse's documented Job Board API (https://developers.greenhouse.io/job-board.html):
public GET endpoints, no login, no key, no cost. The host is fixed and only the boards listed here
can be asked for, so a caller cannot make the server fetch an address of their choice.

Nothing is stored here. The caller ingests each posting through services.ingest_posting, so every
one passes the integrity guard and de-duplication like any other posting.
"""

from __future__ import annotations

import html
import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

BASE = "https://boards-api.greenhouse.io/v1/boards"
BOARDS = {"tamara": "Tamara", "careem": "Careem", "scaleai": "Scale AI", "databricks": "Databricks", "datadog": "Datadog",
          "coinbase": "Coinbase", "okx": "OKX", "stripe": "Stripe", "anthropic": "Anthropic", "mongodb": "MongoDB",
          "gitlab": "GitLab", "adyen": "Adyen", "wise": "Wise"}
MAX_BOARDS, MAX_RESULTS = 5, 20
MAX_BYTES = 12_000_000
TIMEOUT = 15


def fetch_json(url: str) -> dict:
    """GET one board URL. Redirects are refused and the body is capped."""
    import httpx  # noqa: PLC0415
    with httpx.stream("GET", url, timeout=TIMEOUT, follow_redirects=False,
                      headers={"accept": "application/json", "user-agent": "ai-job-search"}) as r:
        r.raise_for_status()
        raw = b""
        for chunk in r.iter_bytes():
            raw += chunk
            if len(raw) > MAX_BYTES:
                raise ValueError("board response is too large")
    return json.loads(raw)


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9+#]+", text.lower()))


def _date(value) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value)
        return parsed if parsed.tzinfo else None
    except (TypeError, ValueError):
        return None


def discover(boards: list[str], titles: list[str], locations: list[str], *, limit: int = MAX_RESULTS, fetch=fetch_json) -> dict:
    """Open postings whose title holds every word of one wanted title and whose location names one
    wanted place. An empty list means any. Returns postings with their text, and a line per board."""
    wanted = [w for w in map(_words, titles) if w]
    places = [p.strip().lower() for p in locations if p.strip()]

    def listing(board):
        try:
            return board, [j for j in fetch(f"{BASE}/{board}/jobs")["jobs"] if isinstance(j, dict)], None
        except Exception as exc:  # one board failing must not hide the others; the type is enough to report
            return board, [], type(exc).__name__

    def detail(item):
        board, job = item
        try:
            content = html.unescape(fetch(f"{BASE}/{board}/jobs/{int(job['id'])}")["content"])
            return board, job, content, None, datetime.now(timezone.utc)
        except Exception as exc:
            return board, job, None, type(exc).__name__, None

    report, found = [], []
    with ThreadPoolExecutor(5) as pool:
        for board, listed, error in pool.map(listing, boards):
            hits = [j for j in listed
                    if (not wanted or any(w <= _words(str(j.get("title"))) for w in wanted))
                    and (not places or any(p in str((j.get("location") or {}).get("name")).lower() for p in places))]
            report.append({"board": board, "name": BOARDS[board], "listed": len(listed), "matched": len(hits), "error": error})
            found += [(board, j) for j in hits]
        found.sort(key=lambda x: str(x[1].get("first_published") or x[1].get("updated_at") or ""), reverse=True)
        details = list(pool.map(detail, found[:limit]))
    detail_failures = {}
    for board, _, content, error, retrieved_at in details:
        if error:
            detail_failures.setdefault(board, []).append(error)
    postings = []
    for board, job, content, error, retrieved_at in details:
        if not content or not str(job.get("absolute_url", "")).startswith("https://"):
            continue
        postings.append({"board": board, "title": str(job["title"]).strip()[:300], "company": BOARDS[board],
                         "location": str((job.get("location") or {}).get("name") or "")[:300] or None,
                         "url": job["absolute_url"], "text": content[:200_000], "posted_at": _date(job.get("first_published")),
                         "retrieved_at": retrieved_at})
    for row in report:
        failures = detail_failures.get(row["board"], [])
        row["detail_failures"] = len(failures)
        row["detail_error_types"] = sorted(set(failures))
    return {"boards": report, "matched": len(found), "postings": postings}
