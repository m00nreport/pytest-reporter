"""Failures that no test body raised: a teardown, a file that does not load, a run
that was stopped. pytest exits non-zero for each, and the launch has to say why.
"""
import pytest


def _run(pytester, monkeypatch, mock_ingest, files, *args, conftest=None):
    base, rec = mock_ingest
    pytester.makepyfile(**files)
    if conftest:
        pytester.makeconftest(conftest)
    monkeypatch.setenv("M00N_SERVER_URL", base)
    monkeypatch.setenv("M00N_API_KEY", "m00n_test")
    result = pytester.runpytest_subprocess("-p", "m00n_reporter.plugin", *args)
    return result, rec


def _bodies(rec, name):
    return [r["json"] for r in rec.requests if r["path"] == "/api/ingest/v2/" + name]


def _final(rec):
    """What the server ends up with: the last result of every testId."""
    return list({b["testId"]: b for b in _bodies(rec, "test/complete")}.values())


BROKEN_TEARDOWN = """
import pytest
from m00n_reporter import step

@pytest.fixture
def database():
    yield
    raise RuntimeError("could not drop the schema")

def test_passes(database):
    with step("the work"):
        pass

def test_fails(database):
    assert False, "the body"

def test_other():
    assert True
"""


def test_a_failed_teardown_fails_the_test(pytester, monkeypatch, mock_ingest):
    result, rec = _run(pytester, monkeypatch, mock_ingest, {"test_td": BROKEN_TEARDOWN})

    by_name = {b["titlePath"][-1]: b for b in _final(rec)}
    assert {name: b["status"] for name, b in by_name.items()} \
        == {"test_passes": "failed", "test_fails": "failed", "test_other": "passed"}
    passes = by_name["test_passes"]
    assert "could not drop the schema" in passes["error"]["message"]
    assert "could not drop the schema" in passes["error"]["stack"]
    assert [s["title"] for s in passes["steps"]] == ["the work"]
    # The body's own error stays the headline, the teardown comes after it.
    assert "the body" in by_name["test_fails"]["error"]["message"]
    assert "could not drop the schema" in by_name["test_fails"]["error"]["stack"]
    assert "Tests:     3/3 reported" in "\n".join(result.outlines)


def test_a_failed_teardown_of_a_skipped_test(pytester, monkeypatch, mock_ingest):
    _, rec = _run(pytester, monkeypatch, mock_ingest, {"test_td": """
import pytest

@pytest.fixture
def database():
    yield
    raise RuntimeError("could not drop the schema")

def test_skips(database):
    pytest.skip("not today")
"""})

    assert [b["status"] for b in _final(rec)] == ["failed"]


def test_a_teardown_that_works_sends_nothing_more(pytester, monkeypatch, mock_ingest):
    _, rec = _run(pytester, monkeypatch, mock_ingest, {"test_td": """
import pytest

@pytest.fixture
def database():
    yield

def test_passes(database):
    assert True
"""})

    assert [b["status"] for b in _bodies(rec, "test/complete")] == ["passed"]


def test_a_failed_subtest_in_teardown_fails_the_test(pytester, monkeypatch, mock_ingest):
    pytest.importorskip("_pytest.subtests")
    _, rec = _run(pytester, monkeypatch, mock_ingest, {"test_td": """
import pytest

@pytest.fixture
def session(subtests):
    yield
    with subtests.test("logged out"):
        assert False, "still in"

def test_passes(session):
    assert True
"""}, "-p", "no:rerunfailures")

    final = _final(rec)
    assert [b["status"] for b in final] == ["failed"]
    assert "[logged out]" in final[0]["error"]["message"]


@pytest.mark.parametrize("xdist", [(), ("-n", "2")])
@pytest.mark.parametrize("go_on", [(), ("--continue-on-collection-errors",)])
def test_a_file_that_does_not_load_is_a_failed_result(
    pytester, monkeypatch, mock_ingest, xdist, go_on
):
    result, rec = _run(pytester, monkeypatch, mock_ingest, {
        "test_broken": "import no_such_module_at_all\n",
        "test_good": "def test_ok():\n    assert True\n",
    }, *xdist, *go_on)

    broken = [b for b in _final(rec) if b["status"] == "failed"]
    assert [b["titlePath"] for b in broken] == [["test_broken.py", "Collection failed"]]
    assert broken[0]["filePath"] == "test_broken.py"
    assert "no_such_module_at_all" in broken[0]["error"]["message"]
    assert "no_such_module_at_all" in broken[0]["error"]["stack"]
    assert {s["testId"] for s in _bodies(rec, "test/start")} >= {broken[0]["testId"]}

    ends = _bodies(rec, "run/end")
    assert [e["status"] for e in ends] == ["failed"]
    assert rec.requests[-1]["path"].endswith("/run/end")
    count = len(_final(rec))
    assert f"Tests:     {count}/{count} reported" in "\n".join(result.outlines)


def test_a_skipped_file_is_no_failure(pytester, monkeypatch, mock_ingest):
    _, rec = _run(pytester, monkeypatch, mock_ingest, {
        "test_off": "import pytest\npytest.skip('off', allow_module_level=True)\n",
        "test_good": "def test_ok():\n    assert True\n",
    })

    assert [b["status"] for b in _final(rec)] == ["passed"]
    assert _bodies(rec, "run/end")[0]["status"] == "finished"


def test_collect_only_reports_nothing(pytester, monkeypatch, mock_ingest):
    _, rec = _run(pytester, monkeypatch, mock_ingest,
                  {"test_broken": "import no_such_module_at_all\n"}, "--collect-only")

    assert [r for r in rec.requests if r["method"] == "POST"] == []


STOPPED = """
import pytest

def test_first():
    assert True

def test_stops():
    %s

def test_never():
    assert True
"""


@pytest.mark.parametrize("how", ["raise KeyboardInterrupt", "pytest.exit('enough')"])
def test_a_stopped_run_is_interrupted(pytester, monkeypatch, mock_ingest, how):
    _, rec = _run(pytester, monkeypatch, mock_ingest, {"test_stop": STOPPED % how})

    assert _bodies(rec, "run/end")[0]["status"] == "interrupted"


def test_a_stopped_run_with_a_failure_is_failed(pytester, monkeypatch, mock_ingest):
    _, rec = _run(pytester, monkeypatch, mock_ingest, {"test_stop": """
def test_fails():
    assert False

def test_stops():
    raise KeyboardInterrupt
"""})

    assert _bodies(rec, "run/end")[0]["status"] == "failed"


def test_an_exit_code_set_by_another_plugin_fails_the_run(
    pytester, monkeypatch, mock_ingest
):
    # How a coverage threshold or --fail-on-flaky says no.
    result, rec = _run(pytester, monkeypatch, mock_ingest,
                       {"test_good": "def test_ok():\n    assert True\n"}, conftest="""
def pytest_sessionfinish(session):
    session.exitstatus = 7
""")

    assert result.ret == 7
    assert _bodies(rec, "run/end")[0]["status"] == "failed"


def test_a_run_without_tests_is_no_failure(pytester, monkeypatch, mock_ingest):
    result, rec = _run(pytester, monkeypatch, mock_ingest,
                       {"test_good": "def test_ok():\n    assert True\n"}, "-k", "nothing")

    assert result.ret == 5
    assert _bodies(rec, "run/end")[0]["status"] == "finished"
