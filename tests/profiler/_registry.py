# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A small schema registry on a loopback port: the one call the profiler makes, and its log."""

from __future__ import annotations

import contextlib
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

#: An answer: the HTTP status, the headers beside the length, and the body.
Answer = Tuple[int, Dict[str, str], bytes]


class Registry:
    """What the registry holds under each id, and what it was asked."""

    def __init__(self) -> None:
        self.answers: Dict[int, Callable[[], Answer]] = {}
        self.asked: List[Tuple[str, Optional[str]]] = []
        self.pause = 0.0  # seconds between the bytes of an answer's slow part
        self.slow = "body"  # or "head"
        self.url = ""

    def holds(self, schema_id: int, schema: Any, **more: Any) -> None:
        text = schema if isinstance(schema, str) else json.dumps(schema)
        self.answers_with(schema_id, 200, {"schema": text, **more})

    def answers_with(self, schema_id: int, status: int, body: Any, **headers: str) -> None:
        sent = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.answers[schema_id] = lambda: (status, headers, sent)

    def answer(self, path: str) -> Answer:
        schema_id = path.rpartition("/schemas/ids/")[2]
        found = self.answers.get(int(schema_id)) if schema_id.isdigit() else None
        if found is None:
            return 404, {}, b'{"error_code": 40403, "message": "Schema not found"}'
        return found()


@contextlib.contextmanager
def registry(tls: Any = None) -> Iterator[Registry]:
    """A registry that answers until the block ends; over TLS with an ``SSLContext`` *tls*."""
    held = Registry()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - the name http.server calls
            held.asked.append((self.path, self.headers.get("Authorization")))
            status, headers, body = held.answer(self.path)
            if held.pause and held.slow == "head":
                self._slowly(b"HTTP/1.1 200 OK\r\nX-Pad: " + b"x" * 200 + b"\r\n\r\n")
                return
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if held.pause:
                self._slowly(body)
            else:
                self.wfile.write(body)

        def _slowly(self, sent: bytes) -> None:
            with contextlib.suppress(OSError):  # the reader may have given up
                for at in range(len(sent)):
                    self.wfile.write(sent[at : at + 1])
                    self.wfile.flush()
                    time.sleep(held.pause)

        def log_message(self, *_args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    if tls is not None:
        server.socket = tls.wrap_socket(server.socket, server_side=True)
    held.url = f"{'http' if tls is None else 'https'}://127.0.0.1:{server.server_address[1]}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield held
    finally:
        server.shutdown()
        server.server_close()
        thread.join(10)


def framed(schema_id: int, data: bytes) -> bytes:
    return b"\x00" + schema_id.to_bytes(4, "big") + data
