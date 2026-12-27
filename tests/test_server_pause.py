"""The server takes a fixed number of requests a minute and answers the rest with
Retry-After. Such a request is not lost and the server is not down: it goes out
again when the pause is over. A test never waits for it, because its own time
limit would count the wait.
"""
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from m00n_reporter.client import HttpClient, ServerPause

V2 = "/api/ingest/v2"
COMPLETE = V2 + "/test/complete"


@pytest.fixture
def server(mock_ingest):
    base, rec = mock_ingest
    client = HttpClient(base, "m00n_test_key", max_retries=1)
    yield client, rec
    client.close()


# ------------------------------------------------------------------ client


@pytest.mark.parametrize("status", [429, 500])
def test_a_refused_request_waits_and_goes_out_again(server, status):
    client, rec = server
    rec.fail_first(COMPLETE, 1, status=status, retry_after=1)
    started = time.monotonic()

    # One attempt is all there is: a pause is no failed one.
    assert client.post_json(COMPLETE, {}) == {"ok": True}

    assert time.monotonic() - started >= 0.95
    assert len(rec.requests) == 2


def test_a_request_that_may_not_wait_says_so_at_once(server):
    client, rec = server
    rec.fail_first(COMPLETE, 1, retry_after=30)
    started = time.monotonic()

    assert client.post_json(COMPLETE, {}, patient=False) == {"error": "paused", "paused": True}
    assert client.post_json(COMPLETE, {}, patient=False) == {"error": "paused", "paused": True}

    assert time.monotonic() - started < 5
    assert len(rec.requests) == 1, "nothing is asked during the pause"


def test_more_threads_than_the_server_takes(server):
    client, rec = server
    rec.limit_to(20, 1)

    with ThreadPoolExecutor(8) as pool:
        answers = list(pool.map(lambda n: client.post_json(COMPLETE, {"n": n}), range(70)))

    assert answers == [{"ok": True}] * 70
    assert sorted(r["json"]["n"] for r in rec.taken("/test/complete")) == list(range(70))


def test_what_nobody_waits_for_is_not_sent_during_the_pause(server):
    client, rec = server
    rec.fail_first(V2 + "/test/start", 1, retry_after=30)

    for _ in range(20):
        event = client.fire(V2 + "/test/start", {})

    assert event.wait(5), "a test must not stand behind the pause"
    assert len(rec.requests) == 1


def test_a_request_that_is_refused_again_waits_again(server):
    # Other runs of the organization can take the whole of the next minute as well.
    client, rec = server
    rec.fail_first(COMPLETE, 3, retry_after=1)

    assert client.post_json(COMPLETE, {}) == {"ok": True}
    assert len(rec.requests) == 4


def test_a_server_that_asks_to_wait_for_minutes_and_answers_nothing_is_down():
    pause = ServerPause()

    def refuse():
        pause.until = 0.0
        return pause.begin(500, "60")

    assert [refuse() for _ in range(4)] == [True, True, True, False]
    pause.note_answer()
    assert refuse() is True, "one answer, and it is only busy again"


def test_what_waits_is_given_up_when_there_is_nothing_to_wait_for(server):
    client, rec = server
    rec.fail_first(COMPLETE, 1, retry_after=30)
    with ThreadPoolExecutor(8) as pool:
        line = [pool.submit(client.post_json, COMPLETE, {}) for _ in range(8)]
        while not client.pause.active():
            time.sleep(0.01)
        time.sleep(0.3)
        client.pause.release()
        assert any(f.result(5).get("serviceUnavailable") for f in line)
    assert client.post_json(V2 + "/run/end", {}) == {"ok": True}


def test_no_pause_moves_the_end_of_the_run_past_its_last_moment():
    pause = ServerPause()
    pause.begin(500, "30")
    with ThreadPoolExecutor(1) as pool:
        waiting = pool.submit(pause.wait)
        started = time.monotonic()
        assert pause.wait_futures([waiting], 0.1, ends_at=started + 0.4) == {waiting}
        assert waiting.result(5) is False
        assert time.monotonic() - started < 3


@pytest.mark.parametrize("value", [None, "", "soon", "-5", "0", "nan", "Wed, 21 Oct 2026 07:28:00 GMT"])
def test_a_pause_that_cannot_be_read_is_none(value):
    pause = ServerPause()
    assert pause.begin(500, value) is False
    assert pause.active() is False


def test_nobody_waits_longer_than_a_minute():
    pause = ServerPause()
    assert pause.begin(500, "86400") is True
    assert 59 < pause.until - time.monotonic() <= 60


@pytest.mark.parametrize("status", [400, 403, 404, 409, 413, 502, 503, 504])
def test_other_answers_are_left_to_the_usual_rules(status):
    assert ServerPause().begin(status, "30") is False


def test_the_time_of_a_pause_is_not_waiting_time():
    pause = ServerPause()
    pause.begin(500, "1")
    with ThreadPoolExecutor(1) as pool:
        late = pool.submit(time.sleep, 1.1)
        assert pause.wait_futures([late], 0.3) == set()


def test_without_a_pause_the_wait_ends_when_it_should():
    release = threading.Event()
    with ThreadPoolExecutor(1) as pool:
        stuck = pool.submit(release.wait)
        started = time.monotonic()
        assert ServerPause().wait_futures([stuck], 0.3) == {stuck}
        assert time.monotonic() - started < 2
        release.set()


# ------------------------------------------------------------------ plugin


def run(pytester, monkeypatch, base, source, *args):
    pytester.makepyfile(test_pause=source)
    monkeypatch.setenv("M00N_SERVER_URL", base)
    monkeypatch.setenv("M00N_API_KEY", "m00n_test")
    return pytester.runpytest_subprocess("-p", "m00n_reporter.plugin", *args)


def last_words(rec):
    """Title -> the status the server is left with."""
    return {r["json"]["titlePath"][-1]: r["json"]["status"] for r in rec.taken("/test/complete")}


def test_a_suite_over_the_limit_is_reported_whole(pytester, monkeypatch, mock_ingest):
    base, rec = mock_ingest
    rec.limit_to(25, 1)

    result = run(pytester, monkeypatch, base, """
import pytest
from m00n_reporter import attach

@pytest.mark.parametrize("n", range(60))
def test_one(n):
    if n < 5:
        attach(b"x", "note.txt")
    assert n != 7
""")

    result.assert_outcomes(passed=59, failed=1)
    words = last_words(rec)
    assert len(words) == 60
    assert [title for title, status in words.items() if status == "failed"] == ["test_one[7]"]
    assert len(rec.taken("/attachment/upload")) == 5
    assert rec.requests[-1]["path"] == V2 + "/run/end"


def test_the_pause_is_not_spent_inside_a_test(pytester, monkeypatch, mock_ingest):
    # What pytest-timeout measures: everything pytest does for one test.
    base, rec = mock_ingest
    rec.fail_first(COMPLETE, 1, retry_after=3)
    pytester.makeconftest("""
import time
import pytest

@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_runtest_protocol(item):
    started = time.monotonic()
    yield
    with open("spent.txt", "a") as fh:
        fh.write(f"{time.monotonic() - started}\\n")
""")

    result = run(pytester, monkeypatch, base, "def test_a(): pass\ndef test_b(): pass\n")

    result.assert_outcomes(passed=2)
    spent = [float(line) for line in (pytester.path / "spent.txt").read_text().split()]
    assert max(spent) < 2, spent
    assert last_words(rec) == {"test_a": "passed", "test_b": "passed"}
    assert rec.requests[-1]["path"] == V2 + "/run/end"


def test_a_teardown_failure_is_the_last_word_even_from_the_background(pytester, monkeypatch, mock_ingest):
    base, rec = mock_ingest
    rec.fail_first(COMPLETE, 1, retry_after=1)
    # The first result is slow to arrive, the correction would overtake it.
    rec.delay = lambda entry: 0.5 if (entry["json"] or {}).get("status") == "passed" else 0

    run(pytester, monkeypatch, base, """
import pytest

@pytest.fixture
def broken():
    yield
    raise RuntimeError("teardown")

def test_a(broken):
    pass
""")

    assert [r["json"]["status"] for r in rec.taken("/test/complete")] == ["passed", "failed"]


def test_a_crashed_worker_is_reported_during_a_pause(pytester, monkeypatch, mock_ingest):
    pytest.importorskip("xdist")
    base, rec = mock_ingest
    rec.limit_to(6, 1)

    run(pytester, monkeypatch, base, """
import os
import pytest

@pytest.mark.parametrize("n", range(12))
def test_one(n):
    if n == 5:
        os._exit(1)
""", "-n", "2")

    words = last_words(rec)
    assert set(words) == {f"test_one[{n}]" for n in range(12)}
    assert words["test_one[5]"] == "failed"
    assert rec.requests[-1]["path"] == V2 + "/run/end"


def test_a_run_that_starts_during_a_pause_waits_for_it(pytester, monkeypatch, mock_ingest):
    base, rec = mock_ingest
    rec.fail_first(V2 + "/run/start", 1, retry_after=1)

    run(pytester, monkeypatch, base, "def test_a(): pass\n")

    assert last_words(rec) == {"test_a": "passed"}


def test_a_crash_is_the_last_word_on_its_test(pytester, monkeypatch, mock_ingest):
    pytest.importorskip("xdist")
    base, rec = mock_ingest
    rec.fail_first(COMPLETE, 1, retry_after=2)

    run(pytester, monkeypatch, base, """
import os
import pytest

@pytest.fixture
def deadly():
    yield
    os._exit(1)

def test_before(): pass
def test_a(deadly): pass
""", "-n", "1")

    assert last_words(rec) == {"test_before": "passed", "test_a": "failed"}


def test_ctrl_c_at_the_end_still_closes_the_launch(pytester, monkeypatch, mock_ingest):
    base, rec = mock_ingest
    rec.fail_first(COMPLETE, 1, retry_after=30)
    pytester.makeconftest("""
from m00n_reporter.client import ServerPause

def interrupted(self, *args):
    raise KeyboardInterrupt

ServerPause.wait_futures = interrupted
""")
    started = time.monotonic()

    result = run(pytester, monkeypatch, base, "def test_a(): pass\n")

    assert time.monotonic() - started < 15
    assert rec.requests[-1]["path"] == V2 + "/run/end"
    result.stderr.fnmatch_lines(["*1 result(s) did not reach the server.*"])


def test_what_the_server_never_took_is_not_counted(pytester, monkeypatch, mock_ingest):
    base, rec = mock_ingest
    rec.fail_first(COMPLETE, 10_000, retry_after=None)
    pytester.makeconftest("""
from m00n_reporter.client import ServerPause

begin = ServerPause.begin
def always_busy_once(self, status, retry_after, first=[True]):
    if first:
        first.clear()
        return begin(self, status, "2")
    return begin(self, status, retry_after)
ServerPause.begin = always_busy_once
""")

    result = run(pytester, monkeypatch, base, """
import pytest

@pytest.mark.parametrize("n", range(20))
def test_one(n): pass
""")

    output = result.stdout.str() + result.stderr.str()
    assert output.count("Multiple service failures") == 1
    assert "20 result(s) did not reach the server." in output
    assert "0/20 reported" in output
    assert rec.requests[-1]["path"] == V2 + "/run/end"
