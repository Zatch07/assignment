"""Minimal, zero-dependency HTTP service built for predictable operations."""

from __future__ import annotations

from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import signal
import sys
import threading
import time
import uuid


SERVICE_NAME = os.environ.get("SERVICE_NAME", "pulse")
SERVICE_VERSION = os.environ.get("SERVICE_VERSION", "1.0.0")
DEFAULT_HOST = os.environ.get("HOST", "0.0.0.0")
DEFAULT_PORT = int(os.environ.get("PORT", "8080"))
SHUTDOWN_DRAIN_TIMEOUT = float(os.environ.get("SHUTDOWN_DRAIN_TIMEOUT", "3.0"))


def _utc_iso(ts: float | None = None) -> str:
    dt = datetime.fromtimestamp(ts if ts is not None else time.time(), tz=timezone.utc)
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def log_event(event: str, **fields: object) -> None:
    """Emit a single-line structured JSON log to stdout."""
    record = {"ts": _utc_iso(), "event": event, **fields}
    sys.stdout.write(json.dumps(record, separators=(",", ":")) + "\n")
    sys.stdout.flush()


class ServiceState:
    """Thread-safe runtime state shared across request handler threads."""

    def __init__(self) -> None:
        self.boot_id = uuid.uuid4().hex[:12]
        self.started_monotonic = time.monotonic()
        self.started_at = _utc_iso()
        self._cond = threading.Condition()
        self._requests_served = 0
        self._in_flight = 0
        self._draining = threading.Event()

    def enter_request(self) -> None:
        with self._cond:
            self._in_flight += 1

    def exit_request(self) -> None:
        with self._cond:
            self._in_flight = max(0, self._in_flight - 1)
            if self._in_flight == 0:
                self._cond.notify_all()

    def wait_for_in_flight(self, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        with self._cond:
            while self._in_flight > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(timeout=remaining)
            return True

    def record_request(self) -> int:
        with self._cond:
            self._requests_served += 1
            return self._requests_served

    @property
    def requests_served(self) -> int:
        with self._cond:
            return self._requests_served

    @property
    def in_flight(self) -> int:
        with self._cond:
            return self._in_flight

    @property
    def uptime_seconds(self) -> float:
        return round(time.monotonic() - self.started_monotonic, 3)

    @property
    def is_draining(self) -> bool:
        return self._draining.is_set()

    def begin_drain(self) -> None:
        self._draining.set()


class PulseHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer carrying shared ServiceState."""

    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 128

    def __init__(self, server_address: tuple[str, int], state: ServiceState | None = None) -> None:
        self.state = state or ServiceState()
        super().__init__(server_address, PulseHandler)


class PulseHandler(BaseHTTPRequestHandler):
    """HTTP handler exposing /health and /status with structured JSON responses."""

    server: PulseHTTPServer
    protocol_version = "HTTP/1.1"
    timeout = 10

    def do_GET(self) -> None:  # noqa: N802 (BaseHTTPRequestHandler naming)
        started = time.monotonic()
        request_id = self.headers.get("X-Request-Id") or uuid.uuid4().hex[:12]
        path = self.path.split("?", 1)[0]
        state = self.server.state
        state.enter_request()
        status = HTTPStatus.INTERNAL_SERVER_ERROR

        try:
            try:
                if path == "/health":
                    status, payload = self._handle_health(state)
                elif path == "/status":
                    total = state.record_request()
                    status, payload = self._handle_status(state, total)
                else:
                    status = HTTPStatus.NOT_FOUND
                    payload = {"error": "not_found", "path": path}
            except Exception as exc:  # pragma: no cover - defensive fallback
                log_event(
                    "request_error",
                    request_id=request_id,
                    method="GET",
                    path=path,
                    error=str(exc),
                    boot_id=state.boot_id,
                )
                status = HTTPStatus.INTERNAL_SERVER_ERROR
                payload = {"error": "internal_error"}

            try:
                self._send_json(status, payload, request_id, close_conn=state.is_draining)
            except (BrokenPipeError, ConnectionResetError):
                log_event(
                    "client_disconnected",
                    request_id=request_id,
                    method="GET",
                    path=path,
                    boot_id=state.boot_id,
                )
                return

            duration_ms = round((time.monotonic() - started) * 1000, 2)
            log_event(
                "http_request",
                request_id=request_id,
                method="GET",
                path=path,
                status=int(status),
                duration_ms=duration_ms,
                boot_id=state.boot_id,
            )
        finally:
            state.exit_request()

    def _handle_health(self, state: ServiceState) -> tuple[HTTPStatus, dict[str, object]]:
        if state.is_draining:
            return HTTPStatus.SERVICE_UNAVAILABLE, {
                "status": "draining",
                "service": SERVICE_NAME,
                "boot_id": state.boot_id,
            }
        return HTTPStatus.OK, {
            "status": "ok",
            "service": SERVICE_NAME,
            "version": SERVICE_VERSION,
            "boot_id": state.boot_id,
            "uptime_seconds": state.uptime_seconds,
        }

    def _handle_status(self, state: ServiceState, requests_served: int) -> tuple[HTTPStatus, dict[str, object]]:
        return HTTPStatus.OK, {
            "service": SERVICE_NAME,
            "version": SERVICE_VERSION,
            "boot_id": state.boot_id,
            "pid": os.getpid(),
            "started_at": state.started_at,
            "uptime_seconds": state.uptime_seconds,
            "requests_served": requests_served,
            "status": "draining" if state.is_draining else "ready",
        }

    def _send_json(
        self,
        status: HTTPStatus,
        payload: dict[str, object],
        request_id: str,
        *,
        close_conn: bool = False,
    ) -> None:
        body = (json.dumps(payload) + "\n").encode("utf-8")
        self.send_response(int(status))
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Request-Id", request_id)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        if close_conn:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        # Suppress BaseHTTPRequestHandler's unstructured stderr logging; do_GET emits JSON logs.
        return


def create_server(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> PulseHTTPServer:
    """Create a configured PulseHTTPServer instance."""
    return PulseHTTPServer((host, port))


def run_server(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> None:
    """Run the HTTP server until SIGTERM or SIGINT triggers graceful shutdown."""
    server = create_server(host, port)
    stop_event = threading.Event()

    def _handle_signal(signum: int, _frame: object) -> None:
        sig_name = signal.Signals(signum).name
        log_event("shutdown_signal", signal=sig_name, boot_id=server.state.boot_id)
        server.state.begin_drain()
        stop_event.set()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    def _shutdown_watcher() -> None:
        stop_event.wait()
        server.shutdown()

    threading.Thread(target=_shutdown_watcher, daemon=True).start()

    actual_host, actual_port = server.server_address
    log_event(
        "server_started",
        service=SERVICE_NAME,
        version=SERVICE_VERSION,
        host=actual_host,
        port=actual_port,
        pid=os.getpid(),
        boot_id=server.state.boot_id,
    )
    try:
        server.serve_forever(poll_interval=0.25)
    finally:
        drained = server.state.wait_for_in_flight(timeout=SHUTDOWN_DRAIN_TIMEOUT)
        server.server_close()
        log_event(
            "server_stopped",
            boot_id=server.state.boot_id,
            uptime_seconds=server.state.uptime_seconds,
            drained_cleanly=drained,
        )


if __name__ == "__main__":
    run_server()
