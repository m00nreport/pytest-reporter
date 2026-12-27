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
        # Lockless read of a flag workers only ever flip False -> True (under
        # the lock, in _check_limit). At worst one extra submission slips
        # through before the flip is observed, and the server rejects it.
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

    def wait_all(self, timeout=END_UPLOAD_WAIT_TIMEOUT, ends_at=None):
        with self._lock:
            pending = list(self._futures)
        if not pending:
            # wait_all() is the last call on a pool, so shut the executor down
            # on this path too: a later submission is then skipped rather than
            # scheduled with nobody left to wait for it.
            self._executor.shutdown(wait=False)
            return True
        not_done = self._client.pause.wait_futures(pending, timeout, ends_at)
        with self._lock:
            self._futures = [f for f in self._futures if f in not_done]
        # Shut the pool down now, so an attach() that arrives afterward (a late
        # fixture teardown, say) is a silent no-op via _schedule's RuntimeError
        # guard rather than work nobody will wait for. The queue goes with it:
        # Python would work it off before the process may exit.
        self._executor.shutdown(wait=False, cancel_futures=True)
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
        # Re-checked here, not only at submit time: a failing test queues
        # several attachments at once, and the rest of the batch is still worth
        # stopping once the limit is known. Lockless, like submit_bytes().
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
# test_id) triple for the running attempt beside the step collector and clears
# it right after. attach() resolves against whatever is registered at call time,
# and is a no-op when nothing is.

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
