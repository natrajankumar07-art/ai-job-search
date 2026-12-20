"""Vite workspace is served by the existing Starlette ASGI application."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

from starlette.testclient import TestClient

from backend.api.app import create_app
from backend.db.migrate import head_version


ROOT = Path(__file__).resolve().parents[1]
WORKSPACE = ROOT / "public" / "app"


class HealthOnlyDatabase:
    """Avoid a database dependency for static routing and the public health probe."""

    def ping(self):
        return True

    def schema_version(self):
        return head_version()


@unittest.skipUnless(WORKSPACE.is_dir(), "run npm run build before workspace serving tests")
class WorkspaceStaticTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(create_app(HealthOnlyDatabase(), environment="test"))

    def test_app_index_is_served_at_trailing_slash(self):
        response = self.client.get("/app/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["content-type"].split(";")[0], "text/html")
        self.assertEqual(response.content, (WORKSPACE / "index.html").read_bytes())

    def test_generated_asset_is_served_from_its_vite_path(self):
        index = (WORKSPACE / "index.html").read_text(encoding="utf-8")
        match = re.search(r'(?:src|href)="(/app/assets/[^\"]+)"', index)
        self.assertIsNotNone(match, "built index must reference a real /app/assets file")
        asset_path = match.group(1)
        asset = ROOT / "public" / asset_path.lstrip("/")

        response = self.client.get(asset_path)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, asset.read_bytes())

    def test_missing_workspace_asset_is_404(self):
        response = self.client.get("/app/assets/does-not-exist.js")
        self.assertEqual(response.status_code, 404)

    def test_api_health_route_is_unchanged(self):
        response = self.client.get("/api/v1/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok"})


if __name__ == "__main__":
    unittest.main()
