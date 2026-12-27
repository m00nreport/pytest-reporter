"""Subtests: one test is one result, however many subtests it runs.

pytest asks the reporter for a report once per subtest and once more for the
test itself, and marks the test failed only later, while printing. A reporter
that sends each of them leaves the last one on the server, which is "passed" for
a test pytest calls failed.
"""
import pytest

pytest.importorskip("_pytest.subtests", reason="subtests are built into pytest 9")


def _run(pytester, monkeypatch, mock_ingest, source, *args):
    base, rec = mock_ingest
    pytester.makepyfile(test_sub=source)
    monkeypatch.setenv("M00N_SERVER_URL", base)
    monkeypatch.setenv("M00N_API_KEY", "m00n_test")
    result = pytester.runpytest_subprocess("-p", "m00n_reporter.plugin", *args)
    completes = [r["json"] for r in rec.requests
                 if r["path"] == "/api/ingest/v2/test/complete"]
    return result, completes


ONE_FAILS = """
def test_many(subtests):
    for i in range(4):
        with subtests.test(i=i):
            assert i != 1
"""


def test_a_failing_subtest_fails_the_test_once(pytester, monkeypatch, mock_ingest):
    _, completes = _run(pytester, monkeypatch, mock_ingest, ONE_FAILS)

    assert [c["status"] for c in completes] == ["failed"]
    error = completes[0]["error"]
    assert "i=1" in error["message"], error
    assert "assert 1 != 1" in error["message"], error
    assert "test_sub.py:4: AssertionError" in error["stack"], error


def test_passing_subtests_are_one_passed_test(pytester, monkeypatch, mock_ingest):
    _, completes = _run(pytester, monkeypatch, mock_ingest, """
def test_many(subtests):
    for i in range(4):
        with subtests.test("named", i=i):
            assert True
""")

    assert [(c["status"], c["error"]) for c in completes] == [("passed", None)]


def test_every_failing_subtest_is_in_the_error(pytester, monkeypatch, mock_ingest):
    _, completes = _run(pytester, monkeypatch, mock_ingest, """
def test_many(subtests):
    for i in range(3):
        with subtests.test("round", i=i):
            assert i == 1, f"broken {i}"
""")

    assert [c["status"] for c in completes] == ["failed"]
    error = completes[0]["error"]
    assert "2 subtests failed" in error["message"], error
    assert "[round] (i=0)" in error["stack"], error
    assert "broken 0" in error["stack"], error
    assert "[round] (i=2)" in error["stack"], error
    assert "broken 2" in error["stack"], error


def test_the_test_failing_after_its_subtest_keeps_both_errors(
    pytester, monkeypatch, mock_ingest
):
    _, completes = _run(pytester, monkeypatch, mock_ingest, """
def test_many(subtests):
    with subtests.test(i=0):
        assert False, "inside"
    assert False, "outside"
""")

    assert [c["status"] for c in completes] == ["failed"]
    assert "outside" in completes[0]["error"]["message"]
    assert "outside" in completes[0]["error"]["stack"]
    assert "inside" in completes[0]["error"]["stack"]


def test_a_skipped_subtest_does_not_change_the_test(pytester, monkeypatch, mock_ingest):
    _, completes = _run(pytester, monkeypatch, mock_ingest, """
import pytest

def test_many(subtests):
    with subtests.test(i=0):
        pytest.skip("not here")
    with subtests.test(i=1):
        assert True
""")

    assert [c["status"] for c in completes] == ["passed"]


def test_an_expected_failure_in_a_subtest_is_not_a_failure(
    pytester, monkeypatch, mock_ingest
):
    result, completes = _run(pytester, monkeypatch, mock_ingest, """
import pytest

@pytest.mark.xfail(reason="known")
def test_many(subtests):
    with subtests.test(i=0):
        assert False
    assert False
""")

    assert result.ret == 0
    assert [c["status"] for c in completes] == ["skipped"]


def test_unittest_subtests_are_one_test_too(pytester, monkeypatch, mock_ingest):
    _, completes = _run(pytester, monkeypatch, mock_ingest, """
import unittest

class T(unittest.TestCase):
    def test_breaks(self):
        for i in range(4):
            with self.subTest(i=i):
                self.assertNotEqual(i, 1)

    def test_holds(self):
        for i in range(4):
            with self.subTest(i=i):
                self.assertTrue(True)
""")

    got = sorted((c["titlePath"][-1], c["status"]) for c in completes)
    assert got == [("test_breaks", "failed"), ("test_holds", "passed")]


def test_steps_of_every_subtest_are_kept(pytester, monkeypatch, mock_ingest):
    _, completes = _run(pytester, monkeypatch, mock_ingest, """
from m00n_reporter import step

def test_many(subtests):
    for i in range(3):
        with subtests.test(i=i):
            with step(f"step {i}"):
                assert True
""")

    assert len(completes) == 1
    assert [s["title"] for s in completes[0]["steps"]] == ["step 0", "step 1", "step 2"]


def test_the_summary_counts_tests_not_subtests(pytester, monkeypatch, mock_ingest):
    result, _ = _run(pytester, monkeypatch, mock_ingest, ONE_FAILS + """
def test_plain():
    assert True
""")

    output = "\n".join(result.outlines)
    assert "Tests:     2/2 reported" in output, output
    assert "Failed:    1\n" in output + "\n", output


def test_a_rerun_of_a_failed_subtest_is_a_second_attempt(
    pytester, monkeypatch, mock_ingest
):
    _, completes = _run(pytester, monkeypatch, mock_ingest, """
runs = []

def test_many(subtests):
    runs.append(1)
    for i in range(3):
        with subtests.test(i=i):
            assert i != 1 or len(runs) > 1
""", "--reruns", "1")

    assert [(c["retry"], c["status"]) for c in completes] == [(0, "failed"), (1, "passed")]
    assert completes[0]["testId"] != completes[1]["testId"]


def test_a_failing_subtest_fails_the_test_under_xdist(pytester, monkeypatch, mock_ingest):
    result, completes = _run(pytester, monkeypatch, mock_ingest, ONE_FAILS + """
def test_plain():
    assert True
""", "-n", "2")

    got = sorted((c["titlePath"][-1], c["status"]) for c in completes)
    assert got == [("test_many", "failed"), ("test_plain", "passed")]
    assert "Tests:     2/2 reported" in "\n".join(result.outlines)


# pytest-rerunfailures 16.4 itself breaks on a subtest that runs in a fixture.
NO_RERUNS = ("-p", "no:rerunfailures")


def test_subtests_in_a_fixture_do_not_replace_the_result(
    pytester, monkeypatch, mock_ingest
):
    _, completes = _run(pytester, monkeypatch, mock_ingest, """
import pytest

@pytest.fixture
def checked(subtests):
    with subtests.test("before"):
        assert True
    yield
    with subtests.test("after"):
        assert True

def test_breaks(checked):
    assert False, "body"

def test_holds(checked):
    assert True
""", *NO_RERUNS)

    assert [(c["titlePath"][-1], c["status"]) for c in completes] \
        == [("test_breaks", "failed"), ("test_holds", "passed")]
    assert "body" in completes[0]["error"]["message"]


def test_a_failed_subtest_in_setup_fails_the_test(pytester, monkeypatch, mock_ingest):
    _, completes = _run(pytester, monkeypatch, mock_ingest, """
import pytest

@pytest.fixture
def checked(subtests):
    with subtests.test("logged in"):
        assert False, "no session"

def test_body(checked):
    assert True
""", *NO_RERUNS)

    assert [c["status"] for c in completes] == ["failed"]
    assert "[logged in]" in completes[0]["error"]["message"]
    assert "no session" in completes[0]["error"]["stack"]


def test_a_failed_subtest_survives_the_run_being_stopped(
    pytester, monkeypatch, mock_ingest
):
    # pytest makes no report for a test that calls pytest.exit().
    _, completes = _run(pytester, monkeypatch, mock_ingest, """
import pytest

def test_stops(subtests):
    with subtests.test(i=1):
        assert False, "real failure"
    pytest.exit("enough")
""")

    assert [c["status"] for c in completes] == ["failed"]
    assert "real failure" in completes[0]["error"]["stack"]
