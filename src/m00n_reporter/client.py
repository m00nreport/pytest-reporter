"""HTTP transport for the ingest v2 API. stdlib only.

Parity constants come from the JS Playwright reporter (index.mjs):
- retries: 3 attempts, backoff min(1.0 * 2**(attempt-1), 5.0)s; stream cap 10.0s
- timeouts: JSON 60s default, multipart 90s, stream 300s
- permanent error codes are never retried
- a refusal with Retry-After is no failed attempt: every request waits for the
  end of the pause and goes out again

fire() posts on a background worker that retries transient failures, and returns
a threading.Event set once that item is finished (success or retries exhausted).
A caller needing ordering against a later synchronous call - test/complete must
land after test/start for the same testId - waits on the event before sending.

With debug on, every retry attempt and any final exhaustion inside _with_retries
prints a plain (ANSI-free) "[m00nreport] ..." line to stdout; debug off stays
completely silent.
"""
import http.client
import io
import json
import os
import queue
import re
import ssl
import threading
import time
import uuid
from concurrent.futures import wait as _wait_futures
from urllib.parse import urlsplit

# Errors no retry can fix, read off services/ingest rather than copied from a
# sibling reporter. A code missing from this set costs a full retry cycle -
# three attempts and two backoff sleeps - on every call that meets it, which for
# ATTACHMENT_TOO_LARGE and RUN_ATTACHMENT_LIMIT_EXCEEDED is every remaining
# attachment of a run that is already over its quota.
#
# PROJECT_NOT_FOUND is kept although the current service never sends it: an older
# self-hosted deployment might, and carrying a code costs nothing.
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

# The longest pause a server can ask for. Its request limit is counted per minute.
_MAX_PAUSE = 60.0
# How long a server may only ask to wait before it counts as down. Other runs of
# the organization can use up a whole minute, and the next one.
_MAX_SILENCE = 180.0
# How long the end of a run may wait in all, however many pauses there are.
MAX_WAIT = 600.0
_GAVE_UP = "gave up waiting for the server to take more requests"

# A plain type/subtype token. Anchored with \Z rather than $, which would let a
# trailing newline through.
_CONTENT_TYPE_TOKEN = re.compile(r"[\w.+-]+/[\w.+-]+\Z", re.ASCII)


def _escape_header_value(value):
    """Make a value safe inside a quoted multipart header parameter.

    An attachment name comes from the user's test, so it holds whatever a
    filesystem allows. A quote ends the parameter early and a line break ends
    the header itself, so everything after it is read as body. Quote and
    backslash are escaped as RFC 6266 prescribes for a quoted-string; a line
    break has no escaped form and becomes a space.
    """
    text = "" if value is None else str(value)
    return re.sub(r'(["\\])', r"\\\1", re.sub(r"[\r\n]+", " ", text))


def _safe_content_type(value):
    """Only a plain type/subtype token goes into a header. Anything else - a
    parameter, a line break, an empty value - becomes the generic type."""
    text = ("" if value is None else str(value)).strip()
    return text if _CONTENT_TYPE_TOKEN.match(text) else "application/octet-stream"


class ServerPause:
    """The pause a server asks for with Retry-After, shared by every request."""

    def __init__(self):
        self.until = 0.0  # time.monotonic()
        self._silence = 0.0  # seconds of pauses since the last answer
        self._releases = 0
        self._changed = threading.Condition()

    def active(self):
        return time.monotonic() < self.until

    def wait(self):
        """Waits until a request may go out. False when it no longer has to."""
        with self._changed:
            releases = self._releases
            while self.active() and releases == self._releases:
                # In slices: on Windows Ctrl-C does not end a wait.
                self._changed.wait(min(0.5, max(0.0, self.until - time.monotonic())))
            return releases == self._releases

    def release(self):
        """Gives up what waits, for a reporter that has stopped or run out of time."""
        with self._changed:
            self.until = 0.0
            self._releases += 1
            self._changed.notify_all()

    def note_answer(self):
        with self._changed:
            self._silence = 0.0

    def begin(self, status, retry_after):
        """Whether a refused request has to wait and go out again."""
        # The limit answers 500 or 429. A 503 is a server that is down.
        if status not in (429, 500):
            return False
        try:
            seconds = min(float(retry_after), _MAX_PAUSE)
        except (TypeError, ValueError):
            return False
        if not seconds > 0:
            return False
        with self._changed:
            if self.active():
                return True
            if self._silence + seconds > _MAX_SILENCE:
                return False
            self._silence += seconds
            self.until = time.monotonic() + seconds
            return True

    def wait_futures(self, futures, budget, ends_at=None):
        """The futures not done after `budget` seconds, and then the rest is
        released. The time is counted from the end of the last pause, because
        nothing can arrive during one, but no pause moves it past `ends_at`."""
        started = time.monotonic()
        last = max(started + budget, ends_at or started + MAX_WAIT)
        left = set(futures)
        while left:
            remaining = min(max(started, self.until) + budget, last) - time.monotonic()
            if remaining <= 0:
                self.release()
                break
            _, left = _wait_futures(left, timeout=min(remaining, 0.5))
        return left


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
        self.pause = ServerPause()
        self._queue = queue.Queue()
        self._worker = threading.Thread(target=self._drain, daemon=True,
                                        name="m00nreport-fire")
        self._worker.start()

    # ---------------- public API ----------------

    def post_json(self, path, body, timeout=60.0, patient=True):
        """With `patient` off a pause is not waited for: the answer is then
        {"error": "paused", "paused": True} and the caller sends it later."""
        try:
            data = json.dumps(body).encode()
        except (TypeError, ValueError) as exc:
            # User metadata can hold a circular reference or an object json does
            # not know. Letting that raise would fail the user's run over their
            # own object graph, which this reporter never does.
            return {"error": "could not serialize request body: %s" % exc}
        headers = {"Content-Type": "application/json", "X-API-Key": self._api_key}
        return self._with_retries(path, timeout, backoff_cap=5.0, patient=patient,
                                  send=lambda conn: self._send(conn, path, data, headers))

    def fire(self, path, body):
        """Queue a fire-and-forget POST on the background worker and return a
        threading.Event the caller may wait() on. The event is set once the
        worker has finished this item (success or retries exhausted), so a caller
        that needs ordering relative to a later synchronous call - test/start
        before test/complete for the same testId - can wait on it instead of
        racing the background thread.

        Dropped during a pause: test/complete says all of it again."""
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
        self.pause.release()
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
                self.post_json(path, body, patient=False)
            except Exception:
                pass  # never let the worker die
            finally:
                event.set()
                self._queue.task_done()

    def _connect(self, timeout):
        # http.client never follows a redirect, so a 3xx surfaces as an error
        # and the X-API-Key header is never delivered to whatever host a
        # Location names. urllib.request does follow one, and carries custom
        # headers across hosts, so this transport stays on http.client.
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
                  f"filename=\"{_escape_header_value(filename)}\"\r\n"
                  f"Content-Type: {_safe_content_type(content_type)}\r\n\r\n"
                  .encode())
        tail = f"\r\n--{boundary}--\r\n".encode()
        headers = {"Content-Type": f"multipart/form-data; boundary={boundary}",
                   "X-API-Key": self._api_key}
        return (pre.getvalue(), tail), headers

    def _with_retries(self, path, timeout, backoff_cap, send, patient=True):
        last_error = "unknown"
        attempt = 1
        while attempt <= self._max_retries:
            if self.pause.active():
                if not patient:
                    return {"error": "paused", "paused": True}
                if not self.pause.wait():
                    return {"error": _GAVE_UP, "serviceUnavailable": True}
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
                    # Valid JSON, wrong shape: a proxy or a health endpoint can
                    # answer with a bare string, number or null, and every caller
                    # here does resp.get(...).
                    parsed = {"error": "unexpected response shape"}
                if 200 <= resp.status < 300:
                    self.pause.note_answer()
                    return parsed
                code = parsed.get("code")
                if code in PERMANENT_CODES:
                    parsed.setdefault("error", "permanent error")
                    parsed["permanent"] = True
                    return parsed
                if self.pause.begin(resp.status, resp.getheader("Retry-After")):
                    if self._debug:
                        print(f"{_PREFIX} {path} refused: the server takes no "
                              f"more requests for {self.pause.until - time.monotonic():.0f}s")
                    continue
                if resp.status < 500 and resp.status != 429:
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
            attempt += 1
        if self._debug:
            print(f"{_PREFIX} {path} giving up after {self._max_retries} "
                  f"attempts: {last_error}")
        return {"error": last_error, "serviceUnavailable": True}
