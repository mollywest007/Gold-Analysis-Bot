"""Minimal HTTP readiness endpoint for Reserved VM deployments."""

from __future__ import annotations

import logging
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)


class _ReadinessHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if urlsplit(self.path).path != "/":
            self.send_error(404)
            return

        body = b"ok\n"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_HEAD(self) -> None:
        if urlsplit(self.path).path != "/":
            self.send_error(404)
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", "3")
        self.end_headers()

    def log_message(self, _format: str, *_args: object) -> None:
        # Keep routine platform health probes out of the bot's logs.
        return


def start_readiness_server(port: int | None = None) -> ThreadingHTTPServer | None:
    """Listen on PORT when provided; local bot workflows need no HTTP service."""
    if port is None:
        configured_port = os.getenv("PORT", "").strip()
        if not configured_port:
            return None
        try:
            port = int(configured_port)
        except ValueError as exc:
            raise RuntimeError("PORT must be a valid integer for the readiness server.") from exc

    if not 0 <= port <= 65535:
        raise RuntimeError("PORT must be between 0 and 65535.")

    server = ThreadingHTTPServer(("0.0.0.0", port), _ReadinessHandler)
    thread = threading.Thread(
        target=server.serve_forever,
        name="gold-bot-readiness",
        daemon=True,
    )
    thread.start()
    logger.info("HTTP readiness endpoint listening on port %s.", server.server_address[1])
    return server
