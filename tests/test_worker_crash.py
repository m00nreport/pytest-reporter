"""A test that kills its xdist worker.

The worker dies with everything it had not sent yet, so only the master can
still report that test. xdist tells it which one through pytest_handlecrashitem.
"""
import glob

import pytest

from m00n_reporter.plugin import title_path_from_nodeid


def _run(pytester, monkeypatch, mock_ingest, source, *args, conftest=None):
    base, rec = mock_ingest
    pytester.makepyfile(test_crash=source)
    if conftest:
        pytester.makeconftest(conftest)
    monkeypatch.setenv("M00N_SERVER_URL", base)
    monkeypatch.setenv("M00N_API_KEY", "m00n_test")
    result = pytester.runpytest_subprocess(
        "-p", "m00n_reporter.plugin", "-n", "2", *args)
    return result, rec


def _bodies(rec, name):
    return [r["json"] for r in rec.requests if r["path"] == "/api/ingest/v2/" + name]


def _of(bodies, title):
    return [b for b in bodies if b["titlePath"][-1] == title]


DIES = """
import os, time
import pytest

def test_before():
    assert True

@pytest.mark.m00n(case_id=77)
def test_dies():
    time.sleep(%s)
    os._exit(1)

def test_after():
    assert True
"""


# At once, the worker takes its unsent test/start with it. After a second the
# server already has a running test, which must be the one that fails.
@pytest.mark.parametrize("delay", ["0", "1"])
def test_a_crashed_test_is_reported_failed(pytester, monkeypatch, mock_ingest, delay):
    result, rec = _run(pytester, monkeypatch, mock_ingest, DIES % delay)
    completes = _bodies(rec, "test/complete")

    crashed = _of(completes, "test_dies")
    assert [c["status"] for c in crashed] == ["failed"]
    crashed = crashed[0]
    assert "crashed while running" in crashed["error"]["message"]
    assert crashed["titlePath"] == ["test_crash.py", "test_dies"]
    assert crashed["annotations"] == {"caseId": "77"}
    assert crashed["retry"] == 0
    assert {b["testId"] for b in _of(_bodies(rec, "test/start"), "test_dies")} \
        <= {crashed["testId"]}
    if delay == "1":
        assert _of(_bodies(rec, "test/start"), "test_dies"), "started before it died"
        assert crashed["duration"] >= 900

    assert sorted(c["titlePath"][-1] for c in completes) \
        == ["test_after", "test_before", "test_dies"]
    posts = [r["path"] for r in rec.requests if r["method"] == "POST"]
    assert posts[-1] == "/api/ingest/v2/run/end"
    assert "Tests:     3/3 reported" in "\n".join(result.outlines)


def test_a_crash_that_is_rerun_is_the_first_attempt(pytester, monkeypatch, mock_ingest):
    _, rec = _run(pytester, monkeypatch, mock_ingest, """
import os, pathlib

def test_flaky():
    marker = pathlib.Path(__file__).with_name("died")
    if not marker.exists():
        marker.write_text("x")
        os._exit(1)

def test_other():
    assert True
""", "--reruns", "1")

    flaky = _of(_bodies(rec, "test/complete"), "test_flaky")
    assert [(c["retry"], c["status"]) for c in flaky] == [(0, "failed"), (1, "passed")]
    assert flaky[0]["testId"] != flaky[1]["testId"]


FAILS_DIES_PASSES = """
import os, pathlib

def test_flaky():
    folder = pathlib.Path(__file__).parent
    runs = len(list(folder.glob("run-*")))
    (folder / f"run-{runs}").write_text("x")
    if runs == 0 and %r:
        assert False, "plain failure"
    if runs < 2 and not (folder / "died").exists():
        (folder / "died").write_text("x")
        os._exit(1)

def test_other():
    assert True
"""


# The server ranks attempts by retry. Two with one number leave the verdict to
# chance, so an attempt after a crash always gets the next number.
@pytest.mark.parametrize("fails_first, args, expected", [
    (True, ["--reruns", "3"], [(0, "failed"), (1, "failed"), (2, "passed")]),
    (False, ["--dist", "loadscope"], [(0, "failed"), (1, "passed")]),
])
def test_attempts_around_a_crash_are_numbered_in_order(
    pytester, monkeypatch, mock_ingest, fails_first, args, expected
):
    _, rec = _run(pytester, monkeypatch, mock_ingest, FAILS_DIES_PASSES % fails_first, *args)

    flaky = _of(_bodies(rec, "test/complete"), "test_flaky")
    assert sorted((c["retry"], c["status"]) for c in flaky) == expected
    assert len({c["testId"] for c in flaky}) == len(expected)


def test_a_failed_subtest_survives_the_crash(pytester, monkeypatch, mock_ingest):
    pytest.importorskip("_pytest.subtests")
    _, rec = _run(pytester, monkeypatch, mock_ingest, """
import os

def test_dies(subtests):
    with subtests.test("login"):
        assert False, "real failure"
    os._exit(1)
""")

    crashed = _bodies(rec, "test/complete")
    assert [c["status"] for c in crashed] == ["failed"]
    assert "crashed while running" in crashed[0]["error"]["message"]
    assert "[login]" in crashed[0]["error"]["stack"]
    assert "real failure" in crashed[0]["error"]["stack"]


def test_a_slow_server_does_not_hold_up_the_other_tests(pytester, monkeypatch, mock_ingest):
    # The master hands out tests from the same loop that handles the crash.
    _, rec = mock_ingest
    rec.delay = lambda entry: 8 if entry["path"].endswith("test/complete") \
        and "crashed" in str(entry["json"]["error"]) else 0
    _run(pytester, monkeypatch, mock_ingest, DIES % "0", "-n", "1")

    at = {(r["path"].rsplit("/", 2)[-1], r["json"]["titlePath"][-1]): r["at"]
          for r in rec.requests if "/test/" in r["path"]}
    assert at["start", "test_after"] - at["complete", "test_dies"] < 7


@pytest.mark.parametrize("where, count", [
    ("def pytest_sessionfinish(session):", "1/1"),
    ("def pytest_runtest_logfinish(nodeid):", "1/1"),
])
def test_a_worker_dying_outside_a_test_keeps_its_count(
    pytester, monkeypatch, mock_ingest, where, count
):
    result, _ = _run(pytester, monkeypatch, mock_ingest, """
def test_only():
    assert True
""", "-n", "1", "--max-worker-restart", "0", conftest=f"""
import os
import pytest

@pytest.hookimpl(trylast=True)
{where}
    if os.environ.get("PYTEST_XDIST_WORKER"):
        os._exit(1)
""")

    output = "\n".join(result.outlines)
    assert f"Tests:     {count} reported" in output, output


def test_a_crash_in_teardown_overrules_the_pass(pytester, monkeypatch, mock_ingest):
    _, rec = _run(pytester, monkeypatch, mock_ingest, """
import os
import pytest

@pytest.fixture
def bomb():
    yield
    os._exit(1)

def test_dies_late(bomb):
    assert True

def test_other():
    assert True
""")

    late = _of(_bodies(rec, "test/complete"), "test_dies_late")
    assert [c["status"] for c in late] == ["passed", "failed"]
    assert late[0]["testId"] == late[1]["testId"]


def test_a_crash_is_reported_without_the_shared_folder(pytester, monkeypatch, mock_ingest):
    # A worker on another machine cannot write where the master reads.
    _, rec = _run(pytester, monkeypatch, mock_ingest, DIES % "0", conftest="""
import pytest

@pytest.hookimpl(optionalhook=True, trylast=True)
def pytest_configure_node(node):
    node.workerinput["m00n_state_dir"] = "/no/such/folder"
""")

    crashed = _of(_bodies(rec, "test/complete"), "test_dies")
    assert [c["status"] for c in crashed] == ["failed"]
    assert crashed[0]["titlePath"] == ["test_crash.py", "test_dies"]


def test_no_temp_folder_does_not_stop_the_reporting(pytester, monkeypatch, mock_ingest):
    _, rec = _run(pytester, monkeypatch, mock_ingest, DIES % "0", conftest="""
import tempfile
import pytest

def full(*args, **kwargs):
    raise OSError("no space left")

@pytest.hookimpl(optionalhook=True, tryfirst=True)
def pytest_configure_node(node):
    tempfile.mkdtemp = full
""")

    got = sorted((c["titlePath"][-1], c["status"]) for c in _bodies(rec, "test/complete"))
    assert got == [("test_after", "passed"), ("test_before", "passed"), ("test_dies", "failed")]


def test_nothing_is_left_when_the_start_is_aborted(
    pytester, monkeypatch, mock_ingest, tmp_path
):
    for name in ("TMPDIR", "TEMP", "TMP"):
        monkeypatch.setenv(name, str(tmp_path))
    _run(pytester, monkeypatch, mock_ingest, DIES % "0", conftest="""
import pytest

@pytest.hookimpl(optionalhook=True, trylast=True)
def pytest_configure_node(node):
    raise KeyboardInterrupt
""")

    assert glob.glob(str(tmp_path / "m00nreport-*")) == []


def test_nothing_is_left_in_the_temp_folder(pytester, monkeypatch, mock_ingest, tmp_path):
    for name in ("TMPDIR", "TEMP", "TMP"):
        monkeypatch.setenv(name, str(tmp_path))
    result, _ = _run(pytester, monkeypatch, mock_ingest, DIES % "0")

    assert "1 failed, 2 passed" in "\n".join(result.outlines)
    assert glob.glob(str(tmp_path / "m00nreport-*")) == []


@pytest.mark.parametrize("nodeid, expected", [
    ("tests/test_a.py::test_x", ["tests/test_a.py", "test_x"]),
    ("tests/test_a.py::TestK::test_x", ["tests/test_a.py", "TestK", "test_x"]),
    ("test_a.py::test_x[1.5]", ["test_a.py", "test_x[1.5]"]),
    ("test_a.py::test_x[std::string]", ["test_a.py", "test_x[std::string]"]),
    ("test_a.py::TestK::test_x[a::b.c]", ["test_a.py", "TestK", "test_x[a::b.c]"]),
    ("app/[id]/test_a.py::TestK::test_x[1]", ["app/[id]/test_a.py", "TestK", "test_x[1]"]),
    ("test_a.py", ["test_a.py"]),
    # --dist loadgroup appends the group to the node id
    ("test_a.py::test_x@db", ["test_a.py", "test_x"]),
    ("test_a.py::test_x[me@site.org]@db", ["test_a.py", "test_x[me@site.org]"]),
    ("test_a.py::test_x[me@site.org]", ["test_a.py", "test_x[me@site.org]"]),
])
def test_the_title_path_can_be_read_from_a_node_id(nodeid, expected):
    assert title_path_from_nodeid(nodeid) == expected
