"""pytest-xdist (parallel) coordination.

Under xdist the reporter must behave as ONE run, not one-per-worker: the master
(controller) starts the run once and shares its id with every worker; workers
report their slice of tests against that shared id; the master closes the run
once, last. These tests pin that master/worker contract by running real suites
under -n 2 (subprocess + workers) against the recording mock ingest server.
"""
import uuid as uuid_mod


def _run_xdist(pytester, monkeypatch, mock_ingest, source, n=2, extra_args=()):
    base, rec = mock_ingest
    pytester.makepyfile(test_parallel=source)
    monkeypatch.setenv("M00N_SERVER_URL", base)
    monkeypatch.setenv("M00N_API_KEY", "m00n_test")
    result = pytester.runpytest_subprocess(
        "-p", "m00n_reporter.plugin", "-n", str(n), *extra_args)
    return result, rec


def _by_path(rec, path):
    return [r for r in rec.requests if r["path"] == path]


SUITE = """
import pytest
from m00n_reporter import step

def test_alpha():
    with step("do a thing"):
        pass
    assert True

def test_beta():
    assert True

def test_gamma():
    assert True

def test_delta():
    assert True

def test_epsilon():
    assert True

def test_zeta():
    assert True

@pytest.mark.skip(reason="nope")
def test_skipped():
    pass

@pytest.mark.m00n(case_id=99)
def test_linked():
    assert True
"""


def test_single_run_shared_across_workers(pytester, monkeypatch, mock_ingest):
    result, rec = _run_xdist(pytester, monkeypatch, mock_ingest, SUITE, n=2)
    result.assert_outcomes(passed=7, skipped=1)

    run_starts = _by_path(rec, "/api/ingest/v2/run/start")
    run_ends = _by_path(rec, "/api/ingest/v2/run/end")
    starts = _by_path(rec, "/api/ingest/v2/test/start")
    completes = _by_path(rec, "/api/ingest/v2/test/complete")

    # EXACTLY ONE run/start (master owns it - not one per worker).
    assert len(run_starts) == 1
    # Master omits total: it never collects items (the workers do).
    assert "total" not in run_starts[0]["json"]
    run_id = rec.issued_run_ids[0]
    assert len(rec.issued_run_ids) == 1

    # Every test/start and test/complete carries that ONE shared run id.
    assert {r["json"]["runId"] for r in starts} == {run_id}
    assert {r["json"]["runId"] for r in completes} == {run_id}

    # Total test count correct across BOTH workers (8 = 7 run + 1 skipped).
    assert len(starts) == 8
    assert len(completes) == 8
    by_name = {c["json"]["titlePath"][-1]: c["json"] for c in completes}
    assert by_name["test_skipped"]["status"] == "skipped"
    assert by_name["test_linked"]["annotations"] == {"caseId": "99"}

    # testIds are distinct client-side UUIDs, echoed start<->complete.
    start_ids = {r["json"]["testId"] for r in starts}
    complete_ids = {c["json"]["testId"] for c in completes}
    assert start_ids == complete_ids
    assert len(start_ids) == 8
    assert all(uuid_mod.UUID(t) for t in start_ids)

    # run/end EXACTLY ONCE and LAST (master closes the run after every worker
    # has reported its test/complete calls).
    assert len(run_ends) == 1
    posts = [r for r in rec.requests if r["method"] == "POST"]
    assert posts[0]["path"] == "/api/ingest/v2/run/start"
    assert posts[-1]["path"] == "/api/ingest/v2/run/end"
    assert run_ends[0]["json"]["runId"] == run_id
    assert run_ends[0]["json"]["status"] == "finished"


FAILING_SUITE = """
def test_ok():
    assert True

def test_boom():
    assert 1 == 2, "kaboom"
"""


def test_run_end_status_failed_aggregated_across_workers(pytester, monkeypatch, mock_ingest):
    # The master's run/end status comes from the controller-aggregated
    # session.testsfailed, so a failure on ANY worker must fail the whole run.
    result, rec = _run_xdist(pytester, monkeypatch, mock_ingest, FAILING_SUITE, n=2)
    result.assert_outcomes(passed=1, failed=1)

    run_ends = _by_path(rec, "/api/ingest/v2/run/end")
    assert len(run_ends) == 1
    assert run_ends[0]["json"]["status"] == "failed"


FLAKY_SUITE = """
import pytest

# One filler test so xdist actually spins up both workers, and the flaky test
# lands on a worker (its reruns stay on that same worker).
def test_filler():
    assert True

_STATE = {}

def test_flaky(tmp_path_factory):
    # Persist the attempt count on disk so it survives across rerun attempts
    # within the same worker process.
    marker = tmp_path_factory.getbasetemp() / "flaky_attempts.txt"
    n = 0
    if marker.exists():
        n = int(marker.read_text())
    n += 1
    marker.write_text(str(n))
    assert n > 1, "first attempt always fails"
"""


def test_flaky_reruns_distinct_testids_under_xdist(pytester, monkeypatch, mock_ingest):
    # A flaky test with --reruns 1 under -n 2 must still produce retry 0 then
    # retry 1 with DISTINCT testIds, all against the one shared run id.
    result, rec = _run_xdist(
        pytester, monkeypatch, mock_ingest, FLAKY_SUITE, n=2, extra_args=("--reruns", "1"))

    run_starts = _by_path(rec, "/api/ingest/v2/run/start")
    assert len(run_starts) == 1
    run_id = rec.issued_run_ids[0]

    completes = _by_path(rec, "/api/ingest/v2/test/complete")
    flaky = [c["json"] for c in completes if c["json"]["titlePath"][-1] == "test_flaky"]
    flaky.sort(key=lambda c: c["retry"])
    assert [c["retry"] for c in flaky] == [0, 1]
    assert flaky[0]["status"] == "failed"
    assert flaky[1]["status"] == "passed"
    assert flaky[0]["testId"] != flaky[1]["testId"]
    # Both attempts belong to the single shared run.
    assert {c["runId"] for c in flaky} == {run_id}

    # Still exactly one run/end, last, marked finished (the flaky test ends green).
    run_ends = _by_path(rec, "/api/ingest/v2/run/end")
    assert len(run_ends) == 1
    posts = [r for r in rec.requests if r["method"] == "POST"]
    assert posts[-1]["path"] == "/api/ingest/v2/run/end"
    assert run_ends[0]["json"]["status"] == "finished"


COUNTED_SUITE = """
def test_a():
    assert True

def test_b():
    assert True

def test_c():
    assert False

def test_d():
    assert True
"""


def test_the_master_summary_counts_what_the_workers_reported(
    pytester, monkeypatch, mock_ingest
):
    # The master runs no per-test hooks - the workers do - so its own counters
    # stayed at zero and every successful parallel run ended with
    # "Tests: 0/0 reported" directly under pytest's own "4 passed". The one line
    # a user reads to check the reporter worked said it had done nothing.
    result, rec = _run_xdist(pytester, monkeypatch, mock_ingest, COUNTED_SUITE, n=2)
    result.assert_outcomes(passed=3, failed=1)

    output = "\n".join(result.outlines)
    assert len(_by_path(rec, "/api/ingest/v2/test/complete")) == 4, output
    assert "Tests:     4/4 reported" in output, (
        f"the master must sum its workers' counters:\n{output}"
    )
    assert "0/0" not in output


def test_only_the_master_prints_a_summary(pytester, monkeypatch, mock_ingest):
    # The other direction. Each worker holding a slice of the count must not
    # print its own three lines, or -n 8 ends in eight contradictory summaries.
    result, _ = _run_xdist(pytester, monkeypatch, mock_ingest, COUNTED_SUITE, n=2)

    output = "\n".join(result.outlines)
    assert output.count("Run ID:") == 1, output
