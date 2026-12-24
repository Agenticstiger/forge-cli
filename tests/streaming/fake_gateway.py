# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A Flink SQL Gateway that answers the REST calls forge makes, from memory.

Stdlib only, on a loopback port. It records every request, and answers each statement from a
list of handlers, so a test says what ``SHOW JOBS`` or ``STOP JOB`` returns.
"""

import json
import re
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable


class FakeGateway:
    def __init__(self, *, versions=("V1", "V2", "V3"), flink="1.20.1", token=None):
        self.versions = list(versions)
        self.flink = flink
        self.token = token
        self.requests: list[tuple[str, str, Any]] = []
        self.statements: list[str] = []
        self.sessions: set[str] = set()
        self.closed: list[str] = []
        self.handlers: list[tuple[Callable[[str], bool], Callable[[str], dict]]] = []
        self.not_ready_polls = 0
        #: Result pages that come back as a PAYLOAD with no rows before the rows do, as a query
        #: that is still running answers (a batch SELECT over a table).
        self.empty_pages = 0
        self.fail_statement: Callable[[str], bool] = lambda statement: False
        #: A statement the gateway has run but never reports as finished (a stop of a big state).
        self.hang_statement: Callable[[str], bool] = lambda statement: False
        #: Jobs the cluster holds: dicts with "id", "name", "status". An INSERT adds one.
        self.jobs: list[dict[str, Any]] = []
        #: Settings a session was given (``SET 'k' = 'v'``), by session handle.
        self.settings: dict[str, dict[str, str]] = {}
        self.insert_status = "RUNNING"
        #: What STOP JOB ... WITH SAVEPOINT gives back; None is a stop with no savepoint row.
        self.savepoint_path: str | None = "s3://flink-state/savepoints/savepoint-1"
        self.stopped: list[str] = []
        #: A stop that answers with the savepoint but leaves the job listed as running.
        self.stop_leaves_job_running = False
        #: What DESCRIBE returns: (name, type, null) per column, as Flink 1.20 prints them.
        self.describe_rows: list[tuple[str, str, bool]] = []
        self.flink_ready = True
        #: Extra jobs an INSERT leaves behind, as another apply racing this one would.
        self.racing_jobs: list[dict[str, str]] = []
        self._operations: dict[str, dict] = {}
        self._server: ThreadingHTTPServer | None = None

    # -- test API ------------------------------------------------------------------
    def on(self, startswith: str, **answer):
        """Answer a statement that starts with ``startswith`` (case-insensitive)."""
        self.handlers.append(
            (lambda s: s.lstrip().upper().startswith(startswith.upper()), lambda s: answer)
        )

    @property
    def url(self) -> str:
        assert self._server is not None
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def calls(self, method: str, fragment: str) -> list[tuple[str, str, Any]]:
        return [r for r in self.requests if r[0] == method and fragment in r[1]]

    def __enter__(self):
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def _send(self, status, body):
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _route(self, method):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"null") if length else None
                fake.requests.append((method, self.path, body))
                if fake.token and self.headers.get("Authorization") != f"Bearer {fake.token}":
                    return self._send(401, {"errors": ["no"]})
                status, answer = fake.answer(method, self.path.split("?")[0], body)
                self._send(status, answer)

            do_GET = lambda self: self._route("GET")  # noqa: E731
            do_POST = lambda self: self._route("POST")  # noqa: E731
            do_DELETE = lambda self: self._route("DELETE")  # noqa: E731

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc):
        assert self._server is not None
        self._server.shutdown()
        self._server.server_close()

    def _default(self, handle: str, statement: str) -> dict:
        upper = statement.lstrip().upper()
        if upper.startswith("SET "):
            key, value = re.findall(r"'((?:[^']|'')*)'", statement)[:2]
            self.settings.setdefault(handle, {})[key] = value.replace("''", "'")
            return {}
        if upper.startswith(("INSERT", "EXECUTE STATEMENT SET")):
            job = {
                "id": uuid.uuid4().hex,
                "name": self.settings.get(handle, {}).get("pipeline.name", "insert-into"),
                "status": self.insert_status,
                "restored_from": {
                    k: v
                    for k, v in self.settings.get(handle, {}).items()
                    if k in ("execution.savepoint.path", "execution.state-recovery.path")
                },
            }
            self.jobs.append(job)
            self.jobs.extend(self.racing_jobs)
            return {"columns": ["job id"], "rows": [[job["id"]]], "job_id": job["id"]}
        if upper.startswith("STOP JOB"):
            job_id = re.findall(r"'([^']*)'", statement)[0]
            for job in self.jobs:
                if job["id"] == job_id and not self.stop_leaves_job_running:
                    job["status"] = "FINISHED"
            self.stopped.append(job_id)
            rows = [[self.savepoint_path]] if self.savepoint_path else []
            return {"columns": ["savepoint path"], "rows": rows}
        if upper.startswith("DESCRIBE"):
            return {
                "columns": ["name", "type", "null", "key", "extras", "watermark"],
                "rows": [[n, t, null, None, None, None] for n, t, null in self.describe_rows],
            }
        if upper.startswith("SHOW JOBS"):
            return {
                "columns": ["job id", "job name", "status", "start time"],
                "rows": [
                    [j["id"], j["name"], j["status"], j.get("start", "2026-12-09")]
                    for j in self.jobs
                ],
            }
        return {}

    # -- the protocol --------------------------------------------------------------
    def answer(self, method, path, body):
        parts = [p for p in path.split("/") if p]
        if path == "/api_versions":
            return 200, {"versions": self.versions}
        if len(parts) < 2:
            return 404, {}
        rest = parts[1:]
        if rest == ["info"]:
            return 200, {"productName": "Apache Flink", "version": self.flink}
        if rest == ["sessions"] and method == "POST":
            handle = str(uuid.uuid4())
            self.sessions.add(handle)
            return 200, {"sessionHandle": handle}
        if len(rest) == 2 and rest[0] == "sessions" and method == "DELETE":
            self.closed.append(rest[1])
            self.sessions.discard(rest[1])
            return 200, {"status": "CLOSED"}
        if len(rest) == 3 and rest[2] == "statements" and method == "POST":
            statement = body["statement"]
            self.statements.append(statement)
            operation = str(uuid.uuid4())
            answer: dict = {}
            for matches, make in self.handlers:
                if matches(statement):
                    answer = make(statement)
                    break
            else:
                answer = self._default(rest[1], statement)
            self._operations[operation] = {
                "answer": answer,
                "error": self.fail_statement(statement),
                "hang": self.hang_statement(statement),
                "polls": 0,
                "pages": 0,
            }
            return 200, {"operationHandle": operation}
        if len(rest) >= 5 and rest[2] == "operations":
            operation = self._operations[rest[3]]
            if rest[4] == "status":
                if operation["hang"]:
                    return 200, {"status": "RUNNING"}
                return 200, {"status": "ERROR" if operation["error"] else "FINISHED"}
            if rest[4] == "result":
                token = int(rest[5])
                if operation["pages"] < self.not_ready_polls:
                    operation["pages"] += 1
                    return 200, {"resultType": "NOT_READY", "nextResultUri": None}
                answer = operation["answer"]
                if token < self.empty_pages:
                    columns = [{"name": c} for c in answer.get("columns", [])]
                    return 200, {
                        "resultType": "PAYLOAD",
                        "results": {"columns": columns, "data": []},
                        "nextResultUri": f"/v3/x/result/{token + 1}",
                    }
                if token == self.empty_pages:
                    columns = [{"name": c} for c in answer.get("columns", [])]
                    data = [{"kind": "INSERT", "fields": list(r)} for r in answer.get("rows", [])]
                    page = {
                        "resultType": "PAYLOAD",
                        "results": {"columns": columns, "data": data},
                        "nextResultUri": f"/v3/x/result/{token + 1}",
                    }
                    if answer.get("job_id"):
                        page["jobID"] = answer["job_id"]
                    return 200, page
                return 200, {"resultType": "EOS", "results": {"columns": [], "data": []}}
        return 404, {}
