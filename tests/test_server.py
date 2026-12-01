"""Unit and integration tests for the Pulse HTTP service."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import threading
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

from app.server import PulseHTTPServer


class TestPulseServer(unittest.TestCase):
    def setUp(self) -> None:
        self._log_patch = patch("app.server.log_event")
        self._log_patch.start()
        self.server = PulseHTTPServer(("127.0.0.1", 0))
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self._log_patch.stop()

    def _get(self, path: str, headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], dict[str, object]]:
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=3) as resp:
                return resp.status, dict(resp.headers), json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            return err.code, dict(err.headers), json.loads(err.read().decode("utf-8"))

    def test_health_endpoint_returns_ok_and_request_id(self) -> None:
        status, headers, body = self._get("/health", headers={"X-Request-Id": "probe-123"})

        self.assertEqual(status, 200)
        self.assertEqual(headers.get("X-Request-Id"), "probe-123")
        self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["boot_id"], self.server.state.boot_id)
        self.assertIsInstance(body["uptime_seconds"], float)

    def test_status_endpoint_tracks_requests_and_identity(self) -> None:
        status1, _, body1 = self._get("/status")
        status2, _, body2 = self._get("/status")

        self.assertEqual(status1, 200)
        self.assertEqual(status2, 200)
        self.assertEqual(body1["requests_served"], 1)
        self.assertEqual(body2["requests_served"], 2)
        self.assertEqual(body1["boot_id"], body2["boot_id"])
        self.assertEqual(body2["status"], "ready")

    def test_unknown_route_returns_json_404(self) -> None:
        status, _, body = self._get("/does-not-exist")

        self.assertEqual(status, 404)
        self.assertEqual(body["error"], "not_found")
        self.assertEqual(body["path"], "/does-not-exist")

    def test_draining_switches_health_to_503_and_closes_connection(self) -> None:
        self.server.state.begin_drain()
        status, headers, body = self._get("/health")

        self.assertEqual(status, 503)
        self.assertEqual(headers.get("Connection"), "close")
        self.assertEqual(body["status"], "draining")

    def test_in_flight_drain_wait_completes_when_requests_finish(self) -> None:
        self.server.state.enter_request()
        self.assertEqual(self.server.state.in_flight, 1)
        self.assertFalse(self.server.state.wait_for_in_flight(timeout=0.05))
        self.server.state.exit_request()
        self.assertTrue(self.server.state.wait_for_in_flight(timeout=0.5))

    def test_concurrent_status_requests_are_thread_safe(self) -> None:
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: self._get("/status"), range(20)))

        self.assertTrue(all(code == 200 for code, _, _ in results))
        self.assertEqual(self.server.state.requests_served, 20)


if __name__ == "__main__":
    unittest.main()
