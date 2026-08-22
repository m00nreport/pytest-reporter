import uuid as uuid_mod


def _run(pytester, monkeypatch, mock_ingest, source, extra_args=(), env_extra=None):
    base, rec = mock_ingest
    pytester.makepyfile(test_scenarios=source)
    env = {"M00N_SERVER_URL": base, "M00N_API_KEY": "m00n_test"}
    env.update(env_extra or {})
    for k, v in env.items():
        monkeypatch.setenv(k, v)  # runpytest_subprocess inherits the env
    result = pytester.runpytest_subprocess("-p", "m00n_reporter.plugin", *extra_args)
    return result, rec


BASIC = """
import pytest
from m00n_reporter import step

def test_passes():
    with step("prepare"):
        with step("nested"):
            pass
    assert 1 + 1 == 2

def test_fails():
    assert 1 + 1 == 3, "intentional"

@pytest.mark.skip(reason="not today")
def test_skipped():
    pass

@pytest.mark.m00n(case_id=42)
def test_with_case_id():
    pass
"""


def test_full_lifecycle_recorded(pytester, monkeypatch, mock_ingest):
    result, rec = _run(pytester, monkeypatch, mock_ingest, BASIC)
    result.assert_outcomes(passed=2, failed=1, skipped=1)

    paths = [r["path"] for r in rec.requests if r["method"] == "POST"]
    assert paths[0] == "/api/ingest/v2/run/start"
    assert paths[-1] == "/api/ingest/v2/run/end"
    assert paths.count("/api/ingest/v2/test/start") == 4
    assert paths.count("/api/ingest/v2/test/complete") == 4

    run_start = rec.requests[0]["json"]
    assert run_start["total"] == 4
    assert run_start["launch"].startswith("Run ")

    completes = [r["json"] for r in rec.requests
                 if r["path"] == "/api/ingest/v2/test/complete"]
    by_name = {c["titlePath"][-1]: c for c in completes}
    assert by_name["test_passes"]["status"] == "passed"
    assert by_name["test_fails"]["status"] == "failed"
    assert "intentional" in by_name["test_fails"]["error"]["message"]
    assert by_name["test_skipped"]["status"] == "skipped"
    assert by_name["test_with_case_id"]["annotations"] == {"caseId": "42"}

    # client-generated UUID testIds echoed between start and complete
    starts = {r["json"]["testId"] for r in rec.requests
              if r["path"] == "/api/ingest/v2/test/start"}
    ends = {c["testId"] for c in completes}
    assert starts == ends and all(uuid_mod.UUID(t) for t in starts)

    # steps: streamed events for test_passes + embedded in its complete payload
    step_items = [i for r in rec.requests if r["path"] == "/api/ingest/v2/steps/stream"
                  for i in r["json"]["items"]]
    assert any(i["title"] == "prepare" and i["action"] == "start" for i in step_items)
    embedded = by_name["test_passes"]["steps"]
    assert [s["title"] for s in embedded] == ["prepare", "nested"]
    assert embedded[1]["nestingLevel"] == 1
    assert all("index" in s for s in embedded)

    run_end = rec.requests[-1]["json"]
    assert run_end["status"] == "failed"  # session had failures


def test_retry_indexes_with_rerunfailures(pytester, monkeypatch, mock_ingest):
    source = """
import pytest

FAILS = {"n": 0}

def test_flaky():
    FAILS["n"] += 1
    assert FAILS["n"] > 1
"""
    result, rec = _run(pytester, monkeypatch, mock_ingest, source, extra_args=("--reruns", "1"))
    completes = [r["json"] for r in rec.requests
                 if r["path"] == "/api/ingest/v2/test/complete"]
    assert [c["retry"] for c in completes] == [0, 1]
    assert completes[0]["status"] == "failed"
    assert completes[1]["status"] == "passed"
    assert completes[0]["testId"] != completes[1]["testId"]


def test_start_before_complete_ordering_under_injected_fault(pytester, monkeypatch, mock_ingest):
    # Regression: test/start is fired asynchronously (client.fire) while
    # test/complete is posted synchronously right after the test body runs.
    # An injected transient 500 forces test/start into a backoff retry; if
    # test/complete were not held back, it could reach the mock server before
    # the (eventually successful) test/start does, matching what the
    # reporter-conformance fault-injection baseline caught (START_BEFORE_COMPLETE).
    base, rec = mock_ingest
    rec.fail_first("/api/ingest/v2/test/start", 1)
    source = """
def test_a():
    assert 1 + 1 == 2
"""
    result, rec = _run(pytester, monkeypatch, mock_ingest, source)
    result.assert_outcomes(passed=1)

    posts = [r for r in rec.requests if r["method"] == "POST"]
    start_paths = [i for i, r in enumerate(posts) if r["path"] == "/api/ingest/v2/test/start"]
    complete_paths = [i for i, r in enumerate(posts) if r["path"] == "/api/ingest/v2/test/complete"]
    assert len(start_paths) == 2  # 1 injected failure + 1 successful retry
    assert len(complete_paths) == 1
    # the LAST (successful) test/start must still precede test/complete
    assert start_paths[-1] < complete_paths[0]


def test_disabled_without_config_no_requests(pytester, mock_ingest):
    base, rec = mock_ingest
    pytester.makepyfile("def test_a():\n    pass\n")
    result = pytester.runpytest_subprocess("-p", "m00n_reporter.plugin")
    result.assert_outcomes(passed=1)
    assert rec.requests == []


def test_server_down_never_fails_the_run(pytester, monkeypatch):
    pytester.makepyfile("def test_a():\n    pass\n")
    monkeypatch.setenv("M00N_SERVER_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("M00N_API_KEY", "m00n_test")
    result = pytester.runpytest_subprocess("-p", "m00n_reporter.plugin")
    result.assert_outcomes(passed=1)  # exit code 0 despite unreachable server


def test_malformed_server_url_never_crashes_run(pytester, monkeypatch):
    # urlsplit("http://127.0.0.1:notaport").port raises ValueError deep inside
    # HttpClient construction (called from pytest_configure). Reviewer-reproduced
    # bug: this must degrade to a warning, never a pytest INTERNALERROR.
    pytester.makepyfile("def test_a():\n    pass\n")
    monkeypatch.setenv("M00N_SERVER_URL", "http://127.0.0.1:notaport")
    monkeypatch.setenv("M00N_API_KEY", "m00n_test")
    result = pytester.runpytest_subprocess("-p", "m00n_reporter.plugin")
    assert result.ret == 0
    result.assert_outcomes(passed=1)
    combined = "\n".join(result.outlines + result.errlines)
    assert "INTERNALERROR" not in combined
    assert "[m00nreport]" in combined


ATTACH_SOURCE = """
from m00n_reporter import attach

def test_uses_attach():
    attach(b"payload", name="notes.txt", content_type="text/plain")
"""


def test_attach_uploads_from_test(pytester, monkeypatch, mock_ingest):
    # End-to-end proof of the whole attach() wiring: active-test registry ->
    # AttachmentPool -> HttpClient multipart POST -> pool.wait_all() in
    # sessionfinish blocks the subprocess exit until the upload lands.
    result, rec = _run(pytester, monkeypatch, mock_ingest, ATTACH_SOURCE)
    result.assert_outcomes(passed=1)

    uploads = [r for r in rec.requests if r["path"] == "/api/ingest/v2/attachment/upload"]
    assert len(uploads) == 1
    req = uploads[0]
    assert req["fields"]["runId"]
    assert req["fields"]["testId"]
    assert req["files"][0]["filename"] == "notes.txt"
    assert req["files"][0]["content_type"] == "text/plain"
    assert req["files"][0]["size"] == len(b"payload")


def test_partial_config_warns(pytester, monkeypatch):
    # Only one of serverUrl/apiKey discoverable - this is very likely a mistake
    # (typo'd env var name, half-set CI secret), so warn once and stay disabled.
    pytester.makepyfile("def test_a():\n    pass\n")
    monkeypatch.setenv("M00N_API_KEY", "m00n_test")
    monkeypatch.delenv("M00N_SERVER_URL", raising=False)
    result = pytester.runpytest_subprocess("-p", "m00n_reporter.plugin")
    result.assert_outcomes(passed=1)
    combined = "\n".join(result.outlines + result.errlines)
    assert "serverUrl and apiKey are required" in combined

    # Neither set at all: the reporter is simply inactive, no warning expected.
    pytester2 = pytester
    monkeypatch.delenv("M00N_API_KEY", raising=False)
    monkeypatch.delenv("M00N_SERVER_URL", raising=False)
    result2 = pytester2.runpytest_subprocess("-p", "m00n_reporter.plugin")
    result2.assert_outcomes(passed=1)
    combined2 = "\n".join(result2.outlines + result2.errlines)
    assert "serverUrl and apiKey are required" not in combined2
