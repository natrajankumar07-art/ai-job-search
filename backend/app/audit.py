"""Append-only, hash-chained audit log per organization.

Each event's hash covers the previous hash and a canonical JSON of the event, so an
edited, removed or reordered row breaks verify(). The table itself refuses UPDATE and
DELETE (trigger in migration 0001), and the application role can only INSERT and
SELECT, within its own organization.

Details are for traceability, not content: only ids, counts, short labels and
verdicts. Keys that could carry personal data, documents or secrets are dropped, and
strings are redacted and capped.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timezone

from backend.ai_core.provider import redact

GENESIS = "0" * 64
FORBIDDEN_KEYS = {"text", "content", "contents", "body", "data", "profile", "posting", "resume", "cv",
                  "cleaned_text", "raw_text", "note", "password", "secret", "token", "api_key", "apikey",
                  "authorization", "email", "phone", "address", "name", "display_name"}
MAX_STRING = 200


def _clean_value(value):
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, str):
        return redact(value)[:MAX_STRING]
    if isinstance(value, (list, tuple)):
        return [_clean_value(v) for v in value[:50] if not isinstance(v, (dict, list, tuple))]
    return None  # nested objects are not audit material


def safe_details(details: dict | None) -> dict:
    out = {}
    for key, value in (details or {}).items():
        k = str(key)
        if k.lower() in FORBIDDEN_KEYS:
            continue
        cleaned = _clean_value(value)
        if cleaned is not None or value is None:
            out[k[:64]] = cleaned
    return out


def _canonical(event: dict) -> str:
    return json.dumps(event, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def event_hash(prev_hash: str, event: dict) -> str:
    return hashlib.sha256((prev_hash + "\n" + _canonical(event)).encode("utf-8")).hexdigest()


def append(cur, org_id, action: str, *, actor_kind: str, actor_user_id=None, target_type: str | None = None,
           target_id=None, details: dict | None = None) -> dict:
    """Append one event in the caller's tenant transaction. Serialized per organization."""
    org = str(org_id)
    # Per-tenant lock through app_tenant_lock (0008): no login can hold another tenant's key.
    cur.execute("SELECT app_tenant_lock('audit')")
    cur.execute("SELECT seq, hash FROM audit_events WHERE org_id = %s ORDER BY seq DESC LIMIT 1", (org,))
    last = cur.fetchone()
    seq = (last["seq"] + 1) if last else 1
    prev = last["hash"] if last else GENESIS
    created = datetime.now(timezone.utc).replace(microsecond=0)
    event = {"org_id": org, "seq": seq, "action": action, "actor_kind": actor_kind,
             "actor_user_id": str(actor_user_id) if actor_user_id else None,
             "target_type": target_type, "target_id": str(target_id) if target_id else None,
             "details": safe_details(details), "created_at": created.isoformat()}
    digest = event_hash(prev, event)
    cur.execute(
        """INSERT INTO audit_events (org_id, seq, action, actor_user_id, actor_kind, target_type, target_id,
                                     details, prev_hash, hash, created_at)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s) RETURNING id""",
        (org, seq, action, event["actor_user_id"], actor_kind, target_type, event["target_id"],
         json.dumps(event["details"]), prev, digest, created))
    return {"id": cur.fetchone()["id"], "seq": seq, "hash": digest}


def verify(cur, org_id) -> dict:
    """Recompute the organization's chain. Returns ok, count and the first bad seq."""
    org = str(org_id)
    cur.execute("""SELECT seq, action, actor_kind, actor_user_id, target_type, target_id, details,
                          prev_hash, hash, created_at
                     FROM audit_events WHERE org_id = %s ORDER BY seq""", (org,))
    prev, count = GENESIS, 0
    for row in cur.fetchall():
        count += 1
        event = {"org_id": org, "seq": row["seq"], "action": row["action"], "actor_kind": row["actor_kind"],
                 "actor_user_id": str(row["actor_user_id"]) if row["actor_user_id"] else None,
                 "target_type": row["target_type"],
                 "target_id": str(row["target_id"]) if row["target_id"] else None,
                 "details": row["details"],
                 "created_at": row["created_at"].astimezone(timezone.utc).isoformat()}
        if row["seq"] != count or row["prev_hash"] != prev or event_hash(prev, event) != row["hash"]:
            return {"ok": False, "count": count, "broken_at_seq": row["seq"]}
        prev = row["hash"]
    return {"ok": True, "count": count, "head": prev if count else None}
