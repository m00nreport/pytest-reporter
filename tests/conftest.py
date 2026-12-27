"""Shared test infra: a tiny recording mock of the ingest v2 API."""
pytest_plugins = ["pytester"]

import json
import math
import re
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest


class Recorder:
    def __init__(self):
        self.requests = []
        self._fail = {}  # path -> [remaining, status]
        self.issued_run_ids = []
        self.delay = lambda entry: 0  # seconds to hold the answer back
        self._limit = None  # [requests a window takes, its seconds, taken, its end]
        self._lock = threading.Lock()

    def limit_to(self, requests, seconds):
        """Take so many requests in every window and refuse the rest the way ingest does."""
        self._limit = [requests, seconds, 0, 0.0]

    def pause_left(self):
        """The seconds a refused request is told to wait, or None when it is taken."""
        with self._lock:
            if self._limit is None:
                return None
            requests, seconds, taken, end = self._limit
            now = time.monotonic()
            if now >= end:
                taken, end = 0, now + seconds
            self._limit = [requests, seconds, taken + 1, end]
            return None if taken < requests else math.ceil(end - now)

    def taken(self, path):
        return [r for r in self.requests if r["path"].endswith(path) and not r["refused"]]

    def fail_first(self, path, n, status=500, body=None, retry_after=None):
        self._fail[path] = [n, status, body, retry_after]

    def should_fail(self, path):
        entry = self._fail.get(path)
        if entry and entry[0] > 0:
            entry[0] -= 1
            return entry[1:]
        return None, None, None


def _make_handler(recorder):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass  # keep test output pristine

        def do_GET(self):
            if self.path in ("/healthz", "/api/ingest/health"):
                self._respond(200, {"ok": True, "service": "ingest"})
            else:
                self._respond(404, {"error": "not found"})

        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0))
            raw = self.rfile.read(length) if length else b""
            if len(raw) < length:
                return  # the sender died half way, as a killed xdist worker does
            entry = {
                "method": "POST",
                "path": self.path,
                "api_key": self.headers.get("X-API-Key"),
                "json": None,
                "fields": None,
                "files": [],
                "at": time.monotonic(),
                "refused": False,
            }
            ctype = self.headers.get("Content-Type", "")
            if ctype.startswith("application/json"):
                entry["json"] = json.loads(raw) if raw else None
            elif ctype.startswith("multipart/form-data"):
                entry["fields"], entry["files"] = _parse_multipart(ctype, raw)
            recorder.requests.append(entry)
            time.sleep(recorder.delay(entry))

            pause = recorder.pause_left()
            if pause is not None:
                entry["refused"] = True
                self._respond(500, {"error": "Too Many Requests"}, pause)
                return
            status, body, retry_after = recorder.should_fail(self.path)
            if status:
                entry["refused"] = True
                self._respond(status, body if body is not None else {"error": "injected failure"},
                              retry_after)
                return
            self._respond(200, self._reply(entry))

        def _reply(self, entry):
            path, body = self.path, entry.get("json") or {}
            if path.endswith("/run/start"):
                run_id = str(uuid.uuid4())
                recorder.issued_run_ids.append(run_id)
                return {"ok": True, "runId": run_id}
            if path.endswith("/test/start"):
                return {"ok": True, "testId": body.get("testId"), "displayId": 1}
            if path.endswith("/steps/stream"):
                return {"ok": True, "count": len(body.get("items", []))}
            if path.endswith("/attachment/upload") or path.endswith("/attachment/stream"):
                return {"ok": True, "attachments": [
                    {"id": str(uuid.uuid4()), "name": f["filename"],
                     "contentType": f["content_type"], "size": f["size"]}
                    for f in entry["files"]
                ]}
            return {"ok": True}

        def _respond(self, status, payload, retry_after=None):
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            if retry_after is not None:
                self.send_header("Retry-After", str(retry_after))
            self.end_headers()
            self.wfile.write(data)

    return Handler


def _parse_multipart(ctype, raw):
    boundary = re.search(r"boundary=(\S+)", ctype).group(1).encode()
    fields, files = {}, []
    for part in raw.split(b"--" + boundary):
        if b"Content-Disposition" not in part:
            continue
        head, _, body = part.partition(b"\r\n\r\n")
        body = body[:-2] if body.endswith(b"\r\n") else body
        head_text = head.decode("utf-8", "replace")
        name = re.search(r'name="([^"]+)"', head_text).group(1)
        fname = re.search(r'filename="([^"]*)"', head_text)
        if fname:
            ct = re.search(r"Content-Type:\s*(\S+)", head_text)
            files.append({"fieldname": name, "filename": fname.group(1),
                          "content_type": ct.group(1) if ct else "",
                          "size": len(body)})
        else:
            fields[name] = body.decode("utf-8", "replace")
    return fields, files


@pytest.fixture
def mock_ingest():
    recorder = Recorder()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(recorder))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", recorder
    finally:
        server.shutdown()
        server.server_close()
