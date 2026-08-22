"""Attachment upload pool + the public m00n_reporter.attach() API. stdlib only.

Parity with the JS reporter (index.mjs): LARGE_FILE_THRESHOLD (10MB) picks
streamed vs multipart uploads, MAX_ATTACHMENT_SIZE (200MB) skips with a single
warning, max_workers=15, END_UPLOAD_WAIT_TIMEOUT (300s) bounds the
sessionfinish wait, and a server RUN_ATTACHMENT_LIMIT_EXCEEDED response
silently short-circuits all further submissions for the run.

Iron rule: every path here is guarded - a bad attachment or a dead server
degrades to at most a single '[m00nreport]' notice, never a raised exception
into user or pytest code.
"""
import mimetypes
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import wait as _wait_futures

V2 = "/api/ingest/v2"
_PREFIX = "[m00nreport]"

LARGE_FILE_THRESHOLD = 10 * 1024 * 1024    # > this: stream; else multipart
MAX_ATTACHMENT_SIZE = 200 * 1024 * 1024    # > this: skip with one warning
DEFAULT_MAX_WORKERS = 15
END_UPLOAD_WAIT_TIMEOUT = 300.0            # JS END_UPLOAD_WAIT_TIMEOUT parity


def _warn(message):
    """Emit a single '[m00nreport] ...' notice without ever raising."""
    try:
        print(message, file=sys.stderr)
    except Exception:
        pass


class AttachmentPool:
    """Owns a thread pool that fires attachment uploads for one test run.

    submit_bytes()/submit_path() schedule work and return immediately.
    wait_all() blocks (bounded) for everything currently pending - it is
    called from pytest_sessionfinish AFTER run/end but BEFORE the client
    closes, so uploads may finish after the run itself completed (matches
    the JS reporter's onEnd wait).
    """

    def __init__(self, client, max_workers=DEFAULT_MAX_WORKERS):
        self._client = client
        self._executor = ThreadPoolExecutor(
            max_workers=max_workers, thread_name_prefix="m00nreport-attach")
        self._futures = []
        self._lock = threading.Lock()
        self.limit_reached = False

    def submit_bytes(self, run_id, test_id, name, content_type, data):
        # Read without self._lock: an intentional benign race. Worker
        # threads only ever flip this False -> True (under the lock, in
        # _check_limit), never back, so an unlocked read here sees either
        # the old or the new value - never a torn one, since CPython's GIL
        # makes a single bool attribute read/write atomic - and at worst one
        # extra in-flight submission slips through before the flip is
        # observed, which is harmless (the server rejects it the same way).
        if self.limit_reached:
            return
        if len(data) > MAX_ATTACHMENT_SIZE:
            self._warn_too_large(name, len(data))
            return
        self._schedule(self._do_multipart, run_id, test_id, name,
                       content_type or "application/octet-stream", data)

    def submit_path(self, run_id, test_id, path, name=None, content_type=None):
        if self.limit_reached:  # lockless read - see submit_bytes() above
            return
        try:
            size = os.path.getsize(path)
        except OSError as exc:
            _warn(f"{_PREFIX} Attachment skipped: cannot read \"{path}\": {exc}")
            return
        if size > MAX_ATTACHMENT_SIZE:
            self._warn_too_large(path, size)
            return
        resolved_name = name or os.path.basename(path)
        resolved_type = content_type or mimetypes.guess_type(resolved_name)[0] \
            or "application/octet-stream"
        if size > LARGE_FILE_THRESHOLD:
            self._schedule(self._do_stream, run_id, test_id, path,
                           resolved_name, resolved_type)
            return
        try:
            with open(path, "rb") as fh:
                data = fh.read()
        except OSError as exc:
            _warn(f"{_PREFIX} Attachment skipped: cannot read \"{path}\": {exc}")
            return
        self._schedule(self._do_multipart, run_id, test_id, resolved_name,
                       resolved_type, data)

    def wait_all(self, timeout=END_UPLOAD_WAIT_TIMEOUT):
        with self._lock:
            pending = list(self._futures)
        if not pending:
            # No pending work, but wait_all() is always the last thing called
            # on a pool (pytest_sessionfinish, right before the client
            # closes) - shut the executor down here too so a stray
            # submission after this point is skipped rather than scheduled.
            self._executor.shutdown(wait=False)
            return True
        done, not_done = _wait_futures(pending, timeout=timeout)
        with self._lock:
            self._futures = [f for f in self._futures if f not in done]
        # wait_all() is only ever called once, from pytest_sessionfinish
        # after run/end - shut the pool down now so any submission that
        # sneaks in afterward (e.g. attach() from a fixture teardown that
        # runs late) is a safe silent no-op via _schedule's RuntimeError
        # guard below, instead of scheduling work nobody will wait for.
        self._executor.shutdown(wait=False)
        return not not_done

    # ---------------- internals ----------------

    @staticmethod
    def _warn_too_large(label, size):
        size_mb = size / 1024 / 1024
        limit_mb = MAX_ATTACHMENT_SIZE / 1024 / 1024
        _warn(f"{_PREFIX} Attachment skipped: \"{label}\" ({size_mb:.1f}MB) "
              f"exceeds {limit_mb:.0f}MB limit.")

    def _schedule(self, fn, *args):
        try:
            future = self._executor.submit(self._run_guarded, fn, *args)
        except RuntimeError:
            return  # executor already shut down - never raise into caller code
        with self._lock:
            self._futures.append(future)

    def _run_guarded(self, fn, *args):
        # The gate is read again HERE, not only at submit time. A failing test
        # hands over its screenshot, its video and its trace in one go, so by
        # the time the first 413 comes back the rest are already queued - and
        # they used to go out regardless, each uploading megabytes the server
        # refuses on arrival. The user waits out the whole backlog at shutdown
        # and the ingest service burns CPU rejecting it.
        #
        # Lockless read, same benign race as submit_bytes(): the flag only ever
        # goes False -> True, so the worst case is one more upload than
        # strictly necessary.
        if self.limit_reached:
            return
        try:
            resp = fn(*args)
        except Exception as exc:
            _warn(f"{_PREFIX} attachment upload failed: {exc}")
            return
        self._check_limit(resp)

    def _check_limit(self, resp):
        if not isinstance(resp, dict) or resp.get("code") != "RUN_ATTACHMENT_LIMIT_EXCEEDED":
            return
        with self._lock:
            if self.limit_reached:
                return
            self.limit_reached = True
        used = resp.get("currentBytes")
        limit = resp.get("limitBytes")
        # `is not None`, not truthiness: currentBytes 0 is a legitimate value
        # (an empty run right at the limit) and must render as "0", not "?".
        used_mb = round(used / 1024 / 1024) if used is not None else "?"
        limit_mb = round(limit / 1024 / 1024) if limit is not None else "?"
        _warn(f"{_PREFIX} Attachment skipped: run attachment limit reached "
              f"({used_mb}/{limit_mb} MB used). Remaining attachments for "
              f"this run will be skipped.")

    def _do_multipart(self, run_id, test_id, name, content_type, data):
        return self._client.upload_multipart(V2 + "/attachment/upload", run_id,
                                             test_id, name, content_type, data)

    def _do_stream(self, run_id, test_id, path, name, content_type):
        return self._client.upload_stream(V2 + "/attachment/stream", run_id,
                                          test_id, name, content_type, path)


# ---------------- active-test registry + public attach() API ----------------
# Mirrors steps.set_active_collector(): the plugin registers the (pool, run_id,
# test_id) triple for the currently running test attempt right where it
# registers the step collector, and clears it right after. attach() resolves
# against whatever is currently registered and is a safe no-op when nothing
# is (reporter disabled, or called outside of any test).

_active_context = None
_last_debug = False
_context_lock = threading.Lock()


def set_active_attachment_context(pool, run_id, test_id, debug=False):
    """Register (pool is None to clear) the active test's attachment target.
    Called from the plugin alongside set_active_collector()."""
    global _active_context, _last_debug
    with _context_lock:
        if pool is None:
            _active_context = None
        else:
            _active_context = (pool, run_id, test_id)
            _last_debug = bool(debug)


def _get_active_attachment_context():
    with _context_lock:
        return _active_context, _last_debug


def _debug_log(message):
    if _last_debug:
        _warn(f"{_PREFIX} debug: {message}")


def attach(path_or_bytes, name=None, content_type=None):
    """Public API: m00n_reporter.attach(path_or_bytes, name=None, content_type=None).

    path_or_bytes may be a bytes/bytearray payload (name is then required) or
    a file path (str / os.PathLike; name defaults to the basename and
    content_type is guessed from it). Silent no-op (only a debug log) when
    the reporter is disabled or no test is currently active - iron rule:
    never raises into user code.
    """
    try:
        ctx, _debug = _get_active_attachment_context()
        if ctx is None:
            _debug_log("attach() called with no active test - skipped")
            return
        pool, run_id, test_id = ctx
        if isinstance(path_or_bytes, (bytes, bytearray)):
            if not name:
                _warn(f"{_PREFIX} attach() skipped: a name is required for byte payloads")
                return
            resolved_type = content_type or mimetypes.guess_type(name)[0] \
                or "application/octet-stream"
            pool.submit_bytes(run_id, test_id, name, resolved_type, bytes(path_or_bytes))
            return
        pool.submit_path(run_id, test_id, os.fspath(path_or_bytes), name=name,
                         content_type=content_type)
    except Exception as exc:
        _warn(f"{_PREFIX} attach() failed: {exc}")
