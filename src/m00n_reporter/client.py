"""HTTP transport for the ingest v2 API. stdlib only.

Parity constants come from the JS Playwright reporter (index.mjs):
- retries: 3 attempts, backoff min(1.0 * 2**(attempt-1), 5.0)s; stream cap 10.0s
- timeouts: JSON 60s default, multipart 90s, stream 300s
- permanent error codes are never retried
Deliberate improvement over JS 1.0.10: fire() runs through a worker thread
that retries transient failures, so test/start is not lost to a single 5xx.
fire() returns a threading.Event set once the item's retries are exhausted
(success or not), so a caller needing ordering against a later synchronous
call (test/complete must land after test/start for the same testId, even
under injected retry latency) can wait on it before sending.
When debug is true, every retry attempt and any final exhaustion inside
_with_retries prints a plain (ANSI-free) "[m00nreport] ..." line to stdout;
debug false stays completely silent.
"""
import http.client
import io
import json
import os
import queue
import ssl
import threading
import time
import uuid
from urllib.parse import urlsplit

# Errors no retry can fix, read off services/ingest rather than copied from a
# sibling reporter.
#
# This held four of these twelve. Each missing code cost a full retry cycle -
# three attempts and two backoff sleeps - on every call for the rest of the
# suite, and ATTACHMENT_TOO_LARGE and RUN_ATTACHMENT_LIMIT_EXCEEDED are the ones
# that hurt: once a run is over its quota, EVERY remaining attachment paid that
# cycle to be told the same thing again.
#
# PROJECT_NOT_FOUND is kept although the current service never sends it: an older
# self-hosted deployment might, and a code that costs nothing to carry is cheaper
# than the retry storm its absence would cause.
PERMANENT_CODES = frozenset({
    "PROJECT_NOT_FOUND",
    "API_KEY_REQUIRED",
    "INVALID_API_KEY",
    "INVALID_API_KEY_FORMAT",
    "SUBSCRIPTION_INACTIVE",
    "RUN_ACCESS_DENIED",
    "RUN_NOT_FOUND",
    "RUN_NOT_ACTIVE",
    "ATTACHMENT_TOO_LARGE",
    "RUN_ATTACHMENT_LIMIT_EXCEEDED",
    "PRESIGN_BINDING_UNKNOWN",
    "UPLOAD_NOT_FOUND",
})

_PREFIX = "[m00nreport]"
_CHUNK = 64 * 1024


class HttpClient:
    def __init__(self, server_url, api_key, debug=False, max_retries=3):
        parts = urlsplit(server_url.rstrip("/"))
        self._secure = parts.scheme == "https"
        self._host = parts.hostname
        self._port = parts.port or (443 if self._secure else 80)
        self._base_path = parts.path or ""
        self._api_key = api_key
        self._debug = debug
        self._max_retries = max_retries
        self._queue = queue.Queue()
        self._worker = threading.Thread(target=self._drain, daemon=True,
                                        name="m00nreport-fire")
        self._worker.start()

    # ---------------- public API ----------------

    def post_json(self, path, body, timeout=60.0):
        try:
            data = json.dumps(body).encode()
        except (TypeError, ValueError) as exc:
            # User metadata can hold anything, including a circular reference or
            # an object json does not know. Letting that raise would fail the
            # user's run over their own object graph, which is the one thing this
            # reporter promises not to do.
            return {"error": "could not serialize request body: %s" % exc}
        headers = {"Content-Type": "application/json", "X-API-Key": self._api_key}
        return self._with_retries(path, timeout, backoff_cap=5.0,
                                  send=lambda conn: self._send(conn, path, data, headers))

    def fire(self, path, body):
        """Queue a fire-and-forget POST on the background worker and return a
        threading.Event the caller may wait() on. The event is set once the
        worker has finished this item (success or retries exhausted), so a
        caller that needs to guarantee ordering relative to a later
        synchronous call (e.g. test/start before test/complete for the same
        testId) can wait on it instead of racing the background thread."""
        event = threading.Event()
        self._queue.put((path, body, event))
        return event

    def flush_fires(self, timeout=10.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._queue.unfinished_tasks == 0:
                return True
            time.sleep(0.02)
        return False

    def upload_multipart(self, path, run_id, test_id, filename, content_type,
                         data_bytes, timeout=90.0):
        body, headers = self._build_multipart(run_id, test_id, filename,
                                              content_type, size=len(data_bytes))
        payload = body[0] + data_bytes + body[1]
        return self._with_retries(path, timeout, backoff_cap=5.0,
                                  send=lambda conn: self._send(conn, path, payload, headers))

    def upload_stream(self, path, run_id, test_id, filename, content_type,
                      file_path, timeout=300.0):
        size = os.path.getsize(file_path)
        body, headers = self._build_multipart(run_id, test_id, filename,
                                              content_type, size=size)

        def send(conn):
            total = len(body[0]) + size + len(body[1])
            conn.putrequest("POST", self._base_path + path)
            for k, v in headers.items():
                conn.putheader(k, v)
            conn.putheader("Content-Length", str(total))
            conn.endheaders()
            conn.send(body[0])
            with open(file_path, "rb") as fh:
                while True:
                    chunk = fh.read(_CHUNK)
                    if not chunk:
                        break
                    conn.send(chunk)
            conn.send(body[1])
            return conn.getresponse()

        return self._with_retries(path, timeout, backoff_cap=10.0, send=send)

    def close(self):
        self._queue.put(None)
        self._worker.join(timeout=5.0)

    # ---------------- internals ----------------

    def _drain(self):
        while True:
            item = self._queue.get()
            if item is None:
                self._queue.task_done()
                return
            path, body, event = item
            try:
                self.post_json(path, body)
            except Exception:
                pass  # never let the worker die
            finally:
                event.set()
                self._queue.task_done()

    def _connect(self, timeout):
        if self._secure:
            return http.client.HTTPSConnection(
                self._host, self._port, timeout=timeout,
                context=ssl.create_default_context())
        return http.client.HTTPConnection(self._host, self._port, timeout=timeout)

    def _send(self, conn, path, payload, headers):
        conn.request("POST", self._base_path + path, body=payload, headers=headers)
        return conn.getresponse()

    def _build_multipart(self, run_id, test_id, filename, content_type, size):
        boundary = "----M00NReporter" + uuid.uuid4().hex
        pre = io.BytesIO()
        for name, value in (("runId", run_id), ("testId", str(test_id))):
            pre.write(f"--{boundary}\r\nContent-Disposition: form-data; "
                      f"name=\"{name}\"\r\n\r\n{value}\r\n".encode())
        pre.write(f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
                  f"filename=\"{filename}\"\r\nContent-Type: {content_type}\r\n\r\n"
                  .encode())
        tail = f"\r\n--{boundary}--\r\n".encode()
        headers = {"Content-Type": f"multipart/form-data; boundary={boundary}",
                   "X-API-Key": self._api_key}
        return (pre.getvalue(), tail), headers

    def _with_retries(self, path, timeout, backoff_cap, send):
        last_error = "unknown"
        for attempt in range(1, self._max_retries + 1):
            conn = None
            try:
                conn = self._connect(timeout)
                resp = send(conn)
                raw = resp.read()
                try:
                    parsed = json.loads(raw) if raw else {}
                except ValueError:
                    parsed = {"error": "invalid JSON response"}
                if not isinstance(parsed, dict):
                    # Valid JSON, wrong shape. A bare string, number or null is
                    # what a proxy or a health endpoint returns, and every caller
                    # here does resp.get(...) - so returning it raw turns someone
                    # else's odd response into an AttributeError inside the user's
                    # test run.
                    parsed = {"error": "unexpected response shape"}
                if 200 <= resp.status < 300:
                    return parsed
                code = parsed.get("code")
                if code in PERMANENT_CODES:
                    parsed.setdefault("error", "permanent error")
                    parsed["permanent"] = True
                    return parsed
                if resp.status < 500:
                    parsed.setdefault("error", f"HTTP {resp.status}")
                    return parsed  # non-5xx without permanent code: no retry
                last_error = f"HTTP {resp.status}"
            except Exception as exc:  # timeout, connection refused, ...
                last_error = str(exc) or type(exc).__name__
            finally:
                if conn is not None:
                    conn.close()
            if attempt < self._max_retries:
                delay = min(1.0 * 2 ** (attempt - 1), backoff_cap)
                if self._debug:
                    print(f"{_PREFIX} {path} attempt {attempt} failed: "
                          f"{last_error}, retrying in {delay}s")
                time.sleep(delay)
        if self._debug:
            print(f"{_PREFIX} {path} giving up after {self._max_retries} "
                  f"attempts: {last_error}")
        return {"error": last_error, "serviceUnavailable": True}
