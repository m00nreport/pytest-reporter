"""Step collection and streaming. Parity: batcher 200ms/100 items;
streamed events use 'stepIndex', final payload uses 'index'; nestingLevel is
the count of open steps when the step starts; lingering steps finalize as
'skipped'; steps sorted by startTime."""
import threading
import time

from .util import strip_ansi

_active_collector = None
_registry_lock = threading.Lock()


def set_active_collector(collector):
    global _active_collector
    with _registry_lock:
        _active_collector = collector


def get_active_collector():
    """The collector of the test running right now, or None between tests.

    Anything that can outlive one test - a module-scoped `page` fixture, a
    background thread - must ask this at the moment it records a step rather
    than capture a collector once, or it files every later test's work under
    the test that happened to be first.
    """
    with _registry_lock:
        return _active_collector


class step:
    """Public manual-step context manager: with step('login'): ..."""

    def __init__(self, title):
        self._title = title
        self._handle = None
        self._collector = None

    def __enter__(self):
        self._collector = _active_collector
        if self._collector is not None:
            self._handle = self._collector.start_step(self._title)
        return self

    def __exit__(self, exc_type, exc, tb):
        if self._collector is not None and self._handle is not None:
            self._collector.end_step(self._handle, error=exc)
        return False


class StepBatcher:
    def __init__(self, client, flush_interval=0.2, max_batch=100):
        self._client = client
        self._interval = flush_interval
        self._max = max_batch
        self._buffer = []
        self._lock = threading.Lock()
        self._timer = None
        self._closed = False

    def add(self, event):
        with self._lock:
            if self._closed:
                return
            self._buffer.append(event)
            if len(self._buffer) >= self._max:
                self._flush_locked()
            elif self._timer is None:
                self._timer = threading.Timer(self._interval, self.flush)
                self._timer.daemon = True
                self._timer.start()

    def flush(self):
        with self._lock:
            self._flush_locked()

    def _flush_locked(self):
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if self._buffer:
            items, self._buffer = self._buffer, []
            self._client.fire("/api/ingest/v2/steps/stream", {"items": items})

    def close(self):
        with self._lock:
            self._closed = True
            self._flush_locked()


def _error_dict(error):
    if error is None:
        return None
    message = str(error)
    import traceback
    stack = None
    if getattr(error, "__traceback__", None) is not None:
        stack = "".join(traceback.format_exception(type(error), error, error.__traceback__))
    return {"message": strip_ansi(message), "stack": strip_ansi(stack)}


class StepCollector:
    def __init__(self, run_id, test_id, batcher, realtime=True):
        self._run_id = run_id
        self._test_id = test_id
        self._batcher = batcher
        self._realtime = realtime
        self._steps = []          # step records in start order
        self._open = set()        # indices of open steps
        self._closed = False      # finalized: its steps have been sent
        self._next_index = 0
        self._lock = threading.Lock()

    def start_step(self, title, category="test.step"):
        with self._lock:
            if self._closed:
                # The test this belonged to is over and its steps have gone to
                # the server. Recording here would either be discarded or, with
                # realtime on, stream a step against a finished test.
                return None
            index = self._next_index
            self._next_index += 1
            record = {
                "index": index, "title": title, "category": category,
                "status": "running", "startTime": int(time.time() * 1000),
                "duration": None, "error": None,
                "nestingLevel": len(self._open),
            }
            self._steps.append(record)
            self._open.add(index)
        if self._realtime:
            self._batcher.add({
                "action": "start", "runId": self._run_id, "testId": self._test_id,
                "stepIndex": index, "title": title, "category": category,
                "status": "running", "nestingLevel": record["nestingLevel"],
                "startTime": record["startTime"],
            })
        return index

    def end_step(self, handle, error=None):
        with self._lock:
            record = next((s for s in self._steps if s["index"] == handle), None)
            if record is None or handle not in self._open:
                return
            self._open.discard(handle)
            record["status"] = "failed" if error else "passed"
            record["duration"] = int(time.time() * 1000) - record["startTime"]
            record["error"] = _error_dict(error)
        if self._realtime:
            self._batcher.add({
                "action": "end", "runId": self._run_id, "testId": self._test_id,
                "stepIndex": record["index"], "title": record["title"],
                "category": record["category"], "status": record["status"],
                "duration": record["duration"],
                "nestingLevel": record["nestingLevel"], "error": record["error"],
            })

    def finalize(self):
        with self._lock:
            self._closed = True
            for record in self._steps:
                if record["index"] in self._open:
                    record["status"] = "skipped"
                    record["duration"] = int(time.time() * 1000) - record["startTime"]
            self._open.clear()
            ordered = sorted(self._steps, key=lambda s: s["startTime"])
            return [{"title": s["title"], "category": s["category"],
                     "status": s["status"], "duration": s["duration"],
                     "error": s["error"], "nestingLevel": s["nestingLevel"],
                     "index": s["index"]} for s in ordered]
