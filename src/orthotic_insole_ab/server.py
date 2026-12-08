"""Standard-library ThreadingHTTPServer JSON API for orthotic_insole_ab."""

from __future__ import annotations

import argparse
import json
import os
from dataclasses import asdict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from orthotic_insole_ab.insole_db import StaleVersionError
from orthotic_insole_ab.pipeline import OrthoticAbPipeline

ROUTE_MANIFEST = [
    {"method": "GET", "path": "/healthz", "description": "Health probe and active registry version"},
    {"method": "GET", "path": "/routes", "description": "Available HTTP route manifest"},
    {"method": "GET", "path": "/api/experiments", "description": "Current active experiment layers and breaker state"},
    {"method": "GET", "path": "/api/ledger/verify", "description": "Verify SHA-256 ledger integrity"},
    {"method": "POST", "path": "/api/route", "description": "Route gait session with mutex arbitration and OOD check"},
    {"method": "POST", "path": "/api/evaluate", "description": "Evaluate batch SRM, uplift, and blister/remake breaker"},
    {"method": "POST", "path": "/api/experiments/publish", "description": "Publish versioned experiment snapshot with optimistic lock"},
    {"method": "POST", "path": "/api/guard/eval", "description": "Evaluate offline guardrail replay benchmark"},
]


class OrthoticHttpHandler(BaseHTTPRequestHandler):
    """JSON HTTP request handler backed by a shared OrthoticAbPipeline instance."""

    pipeline: OrthoticAbPipeline

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_json_body(self) -> dict[str, Any]:
        length_header = self.headers.get("Content-Length")
        if length_header is None:
            raise ValueError("INVALID_PAYLOAD: missing Content-Length")
        try:
            length = int(length_header)
        except ValueError as exc:
            raise ValueError("INVALID_PAYLOAD: invalid Content-Length") from exc
        if length <= 0 or length > 5 * 1024 * 1024:
            raise ValueError("INVALID_PAYLOAD: body length out of bounds")
        raw = self.rfile.read(length)
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"INVALID_PAYLOAD: malformed JSON body: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ValueError("INVALID_PAYLOAD: JSON root must be an object")
        return parsed

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path == "/healthz":
            snap = self.pipeline.registry.current_snapshot()
            self._send_json(
                HTTPStatus.OK,
                {
                    "status": "ok",
                    "service": "orthotic_insole_ab",
                    "registry_version": snap.version,
                    "config_hash": snap.config_hash,
                    "tripped_layers": list(snap.breaker_state.get("tripped_layers", {}).keys()),
                    "degraded_memory_mode": snap.degraded_memory_mode,
                },
            )
            return
        if path == "/routes":
            self._send_json(HTTPStatus.OK, {"routes": ROUTE_MANIFEST})
            return
        if path == "/api/experiments":
            snap = self.pipeline.registry.current_snapshot()
            self._send_json(
                HTTPStatus.OK,
                {
                    "snapshot": asdict(snap),
                    "history": self.pipeline.registry.list_history(),
                },
            )
            return
        if path == "/api/ledger/verify":
            self._send_json(HTTPStatus.OK, self.pipeline.verify_and_export_ledger())
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "NOT_FOUND", "path": path})

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        try:
            body = self._read_json_body()
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "INVALID_PAYLOAD", "detail": str(exc)})
            return

        try:
            if path == "/api/route":
                result = self.pipeline.route_session(body)
                self._send_json(HTTPStatus.OK, result)
                return
            if path == "/api/evaluate":
                result = self.pipeline.evaluate_batch(body)
                self._send_json(HTTPStatus.OK, result)
                return
            if path == "/api/experiments/publish":
                result = self.pipeline.publish_experiments(body)
                self._send_json(HTTPStatus.OK, result)
                return
            if path == "/api/guard/eval":
                result = self.pipeline.evaluate_guard_bench(body)
                self._send_json(HTTPStatus.OK, result)
                return
        except StaleVersionError as exc:
            self._send_json(
                HTTPStatus.CONFLICT,
                {
                    "error": "VERSION_CONFLICT",
                    "expected_version": exc.expected_version,
                    "actual_version": exc.actual_version,
                    "detail": str(exc),
                },
            )
            return
        except (ValueError, KeyError, TypeError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "INVALID_PAYLOAD", "detail": str(exc)})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "NOT_FOUND", "path": path})


def create_http_server(
    host: str = "0.0.0.0",
    port: int = 8000,
    db_path: str | None = None,
) -> ThreadingHTTPServer:
    """Instantiate ThreadingHTTPServer bound to a fresh OrthoticAbPipeline."""
    pipeline = OrthoticAbPipeline(db_path=db_path)

    class BoundHandler(OrthoticHttpHandler):
        pass

    BoundHandler.pipeline = pipeline
    return ThreadingHTTPServer((host, port), BoundHandler)


def main() -> None:
    parser = argparse.ArgumentParser(description="Orthotic insole A/B HTTP JSON server")
    parser.add_argument("--host", default=os.environ.get("INSOLE_HTTP_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("INSOLE_HTTP_PORT", "8000")))
    parser.add_argument("--db-path", default=None)
    args = parser.parse_args()
    server = create_http_server(host=args.host, port=args.port, db_path=args.db_path)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
