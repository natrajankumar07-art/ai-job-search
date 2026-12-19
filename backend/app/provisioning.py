"""Create users, organizations and memberships. Owner connection only: the
application role cannot do any of this, and no API route calls it.

    python3 -m backend.app.provisioning seed-dev   # one synthetic org, owner and viewer

seed-dev prints the ids to use with the development header authentication. All of
its data is synthetic.
"""

from __future__ import annotations

import argparse
import json
import os
import sys


def create_user(cur, *, email: str, display_name: str | None = None) -> dict:
    cur.execute("INSERT INTO users (email, display_name) VALUES (%s, %s) RETURNING id, email, status",
                (email, display_name))
    return cur.fetchone()


def create_organization(cur, *, name: str, monthly_ai_budget_usd: float = 10.0) -> dict:
    cur.execute("""INSERT INTO organizations (name, monthly_ai_budget_usd) VALUES (%s, %s)
                   RETURNING id, name, status, monthly_ai_budget_usd""", (name, monthly_ai_budget_usd))
    return cur.fetchone()


def add_member(cur, *, org_id, user_id, role: str) -> None:
    cur.execute("INSERT INTO organization_members (org_id, user_id, role) VALUES (%s, %s, %s)",
                (org_id, user_id, role))


def seed_dev(db) -> dict:
    with db.owner() as cur:
        org = create_organization(cur, name="Synthetic Dev Org", monthly_ai_budget_usd=5)
        owner = create_user(cur, email=f"owner+{org['id']}@example.test", display_name="Synthetic Owner")
        viewer = create_user(cur, email=f"viewer+{org['id']}@example.test", display_name="Synthetic Viewer")
        add_member(cur, org_id=org["id"], user_id=owner["id"], role="owner")
        add_member(cur, org_id=org["id"], user_id=viewer["id"], role="viewer")
    return {"organization_id": str(org["id"]), "owner_user_id": str(owner["id"]),
            "viewer_user_id": str(viewer["id"])}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("command", choices=["seed-dev"])
    ap.parse_args(argv)
    url = os.environ.get("DATABASE_URL")
    if not url:
        print("DATABASE_URL is not set", file=sys.stderr)
        return 2
    from .db import Database  # noqa: PLC0415
    db = Database(url, owner_dsn=url)
    try:
        print(json.dumps(seed_dev(db), indent=2))
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
