import threading
import time

import pytest

from m00n_reporter.steps import StepBatcher, StepCollector, set_active_collector, step


class FakeClient:
    def __init__(self):
        self.fired = []

    def fire(self, path, body):
        self.fired.append((path, body))


@pytest.fixture(autouse=True)
def _reset_active_collector():
    """Ensure the module-level active-collector registry never leaks
    between tests, regardless of pass/fail."""
    yield
    set_active_collector(None)


def test_batcher_flushes_on_max_batch():
    c = FakeClient()
    b = StepBatcher(c, flush_interval=999, max_batch=3)
    for i in range(3):
        b.add({"i": i})
    assert len(c.fired) == 1
    assert len(c.fired[0][1]["items"]) == 3
    b.close()


def test_batcher_flushes_on_interval():
    c = FakeClient()
    b = StepBatcher(c, flush_interval=0.05, max_batch=100)
    b.add({"i": 1})
    time.sleep(0.2)
    assert len(c.fired) == 1
    b.close()


def test_collector_start_end_events_and_nesting():
    c = FakeClient()
    b = StepBatcher(c, flush_interval=999, max_batch=1)  # flush per event
    col = StepCollector("run-1", "test-1", b)
    outer = col.start_step("outer")
    inner = col.start_step("inner")
    col.end_step(inner)
    col.end_step(outer, error=ValueError("boom"))

    events = [item for _, body in c.fired for item in body["items"]]
    starts = [e for e in events if e["action"] == "start"]
    ends = [e for e in events if e["action"] == "end"]
    assert starts[0]["nestingLevel"] == 0 and starts[1]["nestingLevel"] == 1
    assert starts[0]["status"] == "running"
    assert {e["stepIndex"] for e in starts} == {0, 1}
    inner_end = next(e for e in ends if e["title"] == "inner")
    outer_end = next(e for e in ends if e["title"] == "outer")
    assert inner_end["status"] == "passed"
    assert outer_end["status"] == "failed"
    assert outer_end["error"]["message"] == "boom"
    b.close()


def test_finalize_marks_open_steps_skipped_and_uses_index_key():
    c = FakeClient()
    b = StepBatcher(c, flush_interval=999, max_batch=100)
    col = StepCollector("run-1", "test-1", b)
    h1 = col.start_step("done")
    col.end_step(h1)
    col.start_step("left-open")
    final = col.finalize()
    assert [s["title"] for s in final] == ["done", "left-open"]
    assert final[1]["status"] == "skipped"
    assert all("index" in s and "stepIndex" not in s for s in final)
    b.close()


def test_collector_disabled_realtime_still_finalizes():
    c = FakeClient()
    b = StepBatcher(c, flush_interval=999, max_batch=1)
    col = StepCollector("run-1", "test-1", b, realtime=False)
    h = col.start_step("quiet")
    col.end_step(h)
    assert c.fired == []  # nothing streamed
    assert len(col.finalize()) == 1


def test_step_context_manager_records_via_registry():
    c = FakeClient()
    b = StepBatcher(c, flush_interval=999, max_batch=100)
    col = StepCollector("run-1", "test-1", b)

    set_active_collector(col)
    with step("login"):
        pass

    final = col.finalize()
    assert len(final) == 1
    assert final[0]["title"] == "login"
    assert final[0]["status"] == "passed"

    # once no collector is registered, `step` must be a silent no-op:
    # no exception, and no new step recorded.
    set_active_collector(None)
    with step("orphan"):
        pass

    final_after_orphan = col.finalize()
    assert final_after_orphan == final

    b.close()


def test_step_object_built_before_registration_works():
    c = FakeClient()
    b = StepBatcher(c, flush_interval=999, max_batch=100)
    col = StepCollector("run-1", "test-1", b)

    # constructed before any collector is registered
    s = step("early")
    set_active_collector(col)

    with s:
        pass

    final = col.finalize()
    assert len(final) == 1
    assert final[0]["title"] == "early"
    assert final[0]["status"] == "passed"

    b.close()


def test_batcher_close_is_atomic_against_add():
    c = FakeClient()
    # High max_batch/interval so buffered items only flush via close(),
    # keeping the race window on close() itself easy to observe.
    b = StepBatcher(c, flush_interval=999, max_batch=1000)

    def hammer():
        for i in range(200):
            b.add({"i": i})

    t = threading.Thread(target=hammer)
    t.start()
    b.close()

    fired_count_at_close = sum(len(body["items"]) for _, body in c.fired)

    t.join(timeout=5)
    assert not t.is_alive()

    fired_count_after_join = sum(len(body["items"]) for _, body in c.fired)
    # nothing arrives after close() has returned beyond what close() itself flushed
    assert fired_count_after_join == fired_count_at_close

    # any add() that raced past close()'s critical section must have been
    # rejected outright, not silently stranded in the buffer
    with b._lock:
        assert b._buffer == []
