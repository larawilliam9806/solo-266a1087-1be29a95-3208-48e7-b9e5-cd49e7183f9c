"""Tests for the HTTP API and pages."""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from app import create_app

SNAPSHOT = {
    "driver": "csi.drill.local",
    "nodes": [
        {"name": "node-a", "attachLimit": 2},
        {"name": "node-b", "attachLimit": 1},
    ],
    "volumes": [
        {"name": "vol-1", "node": "node-a"},
        {"name": "vol-2"},
    ],
}


class ApiTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        app = create_app(
            {
                "TESTING": True,
                "DRILL_STATE_FILE": str(Path(self._tmp.name) / "state.json"),
            }
        )
        self.client = app.test_client()
        resp = self.client.post("/api/snapshot", json=SNAPSHOT)
        self.assertEqual(resp.status_code, 200, resp.get_json())

    def test_state_endpoint(self):
        data = self.client.get("/api/state").get_json()
        self.assertTrue(data["active"])
        self.assertEqual(data["driver"], "csi.drill.local")
        self.assertEqual(data["pendingRequestIds"], [])
        node_a = next(n for n in data["nodes"] if n["name"] == "node-a")
        self.assertEqual(node_a["used"], 1)
        self.assertEqual(node_a["free"], 1)

    def test_request_and_receipt_cycle(self):
        resp = self.client.post(
            "/api/requests", json={"op": "attach", "volume": "vol-2", "node": "node-b"}
        )
        self.assertEqual(resp.status_code, 201)
        request_id = resp.get_json()["request"]["id"]

        state = self.client.get("/api/state").get_json()
        self.assertEqual(state["pendingRequestIds"], [request_id])

        resp = self.client.post(
            "/api/receipts", json={"requestId": request_id, "result": "success"}
        )
        body = resp.get_json()
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(body["noop"])
        vol = next(v for v in body["state"]["volumes"] if v["name"] == "vol-2")
        self.assertEqual(vol["state"], "attached")

        # 重复回执：noop，状态不变
        resp = self.client.post(
            "/api/receipts", json={"requestId": request_id, "result": "failure"}
        )
        body = resp.get_json()
        self.assertTrue(body["noop"])
        vol = next(v for v in body["state"]["volumes"] if v["name"] == "vol-2")
        self.assertEqual(vol["state"], "attached")

    def test_rejection_returns_reason(self):
        resp = self.client.post(
            "/api/requests", json={"op": "attach", "volume": "vol-1", "node": "node-b"}
        )
        self.assertEqual(resp.status_code, 409)
        self.assertIn("独占卷", resp.get_json()["error"])

        resp = self.client.post("/api/requests", json={"op": "detach", "volume": "vol-2"})
        self.assertEqual(resp.status_code, 409)
        self.assertIn("未挂载", resp.get_json()["error"])

    def test_unknown_receipt_404(self):
        resp = self.client.post(
            "/api/receipts", json={"requestId": "R-9999", "result": "success"}
        )
        self.assertEqual(resp.status_code, 404)

    def test_bad_snapshot_400(self):
        resp = self.client.post("/api/snapshot", json={"nodes": [], "volumes": []})
        self.assertEqual(resp.status_code, 400)

    def test_reset(self):
        resp = self.client.post("/api/reset")
        self.assertTrue(resp.get_json()["ok"])
        self.assertFalse(self.client.get("/api/state").get_json()["active"])

    def test_pages_render(self):
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("开始演练".encode(), resp.data)

        resp = self.client.get("/console")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("演练控制台".encode(), resp.data)

    def test_html_flow(self):
        resp = self.client.post(
            "/requests",
            data={"op": "attach", "volume": "vol-2", "node": "node-b"},
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("R-0001".encode(), resp.data)

        resp = self.client.post(
            "/receipts",
            data={"request_id": "R-0001", "result": "failure"},
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        state = self.client.get("/api/state").get_json()
        vol = next(v for v in state["volumes"] if v["name"] == "vol-2")
        self.assertEqual(vol["state"], "detached")

    def test_healthz(self):
        data = self.client.get("/healthz").get_json()
        self.assertEqual(data["status"], "ok")
        self.assertTrue(data["drillActive"])


if __name__ == "__main__":
    unittest.main()
