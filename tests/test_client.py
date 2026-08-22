import time

from m00n_reporter.client import PERMANENT_CODES, HttpClient


def _client(base_url, **kw):
    return HttpClient(base_url, "m00n_test_key", **kw)


def test_post_json_success_and_headers(mock_ingest):
    base, rec = mock_ingest
    c = _client(base)
    try:
        resp = c.post_json("/api/ingest/v2/run/start", {"launch": "t"})
        assert resp["ok"] is True and "runId" in resp
        assert rec.requests[0]["api_key"] == "m00n_test_key"
    finally:
        c.close()


def test_post_json_retries_transient_500_then_succeeds(mock_ingest):
    base, rec = mock_ingest
    rec.fail_first("/api/ingest/v2/run/start", 2)
    c = _client(base)
    try:
        resp = c.post_json("/api/ingest/v2/run/start", {"launch": "t"})
        assert resp.get("ok") is True
        assert len(rec.requests) == 3  # 2 failures + 1 success
    finally:
        c.close()


def test_post_json_gives_up_after_3_attempts(mock_ingest):
    base, rec = mock_ingest
    rec.fail_first("/api/ingest/v2/run/end", 99)
    c = _client(base)
    try:
        resp = c.post_json("/api/ingest/v2/run/end", {"runId": "x"}, timeout=5.0)
        assert resp.get("serviceUnavailable") is True
        assert len(rec.requests) == 3
    finally:
        c.close()


def test_post_json_non5xx_without_code_no_retry(mock_ingest):
    base, rec = mock_ingest
    rec.fail_first("/api/ingest/v2/run/start", 99, status=401)
    c = _client(base)
    try:
        resp = c.post_json("/api/ingest/v2/run/start", {"launch": "t"})
        # 4xx without permanent code is not retried either (non-5xx, non-timeout)
        assert "error" in resp
        assert len(rec.requests) == 1
    finally:
        c.close()


def test_post_json_permanent_code_marked_permanent(mock_ingest):
    base, rec = mock_ingest
    rec.fail_first("/api/ingest/v2/run/start", 99, status=403,
                   body={"error": "nope", "code": "PROJECT_NOT_FOUND"})
    c = _client(base)
    try:
        resp = c.post_json("/api/ingest/v2/run/start", {"launch": "t"})
        assert resp["error"] == "nope"
        assert resp["code"] == "PROJECT_NOT_FOUND"
        assert resp["permanent"] is True
        assert len(rec.requests) == 1
    finally:
        c.close()


def test_fire_is_processed_by_worker_and_flushable(mock_ingest):
    base, rec = mock_ingest
    c = _client(base)
    try:
        c.fire("/api/ingest/v2/test/start", {"runId": "r", "testId": "t", "titlePath": ["a"]})
        assert c.flush_fires(timeout=5.0) is True
        assert rec.requests[-1]["path"] == "/api/ingest/v2/test/start"
    finally:
        c.close()


def test_fire_retries_injected_500(mock_ingest):
    base, rec = mock_ingest
    rec.fail_first("/api/ingest/v2/test/start", 1)
    c = _client(base)
    try:
        c.fire("/api/ingest/v2/test/start", {"runId": "r"})
        assert c.flush_fires(timeout=10.0) is True
        paths = [r["path"] for r in rec.requests]
        assert paths.count("/api/ingest/v2/test/start") == 2  # fail + retry success
    finally:
        c.close()


def test_upload_multipart(mock_ingest):
    base, rec = mock_ingest
    c = _client(base)
    try:
        resp = c.upload_multipart("/api/ingest/v2/attachment/upload",
                                  "run-1", "test-1", "log.txt", "text/plain", b"hello")
        assert resp["ok"] is True
        req = rec.requests[-1]
        assert req["fields"] == {"runId": "run-1", "testId": "test-1"}
        assert req["files"][0]["filename"] == "log.txt"
        assert req["files"][0]["size"] == 5
    finally:
        c.close()


def test_upload_multipart_preserves_trailing_crlf_dash_bytes(mock_ingest):
    base, rec = mock_ingest
    c = _client(base)
    data = b"ends-with-dash-\r\n-"
    try:
        resp = c.upload_multipart("/api/ingest/v2/attachment/upload",
                                  "run-1", "test-1", "weird.bin", "application/octet-stream",
                                  data)
        assert resp["ok"] is True
        req = rec.requests[-1]
        assert req["files"][0]["size"] == len(data)
    finally:
        c.close()


def test_debug_true_prints_retry_and_giveup_traces(mock_ingest, capsys):
    base, rec = mock_ingest
    rec.fail_first("/api/ingest/v2/run/end", 99)
    c = _client(base, debug=True)
    try:
        resp = c.post_json("/api/ingest/v2/run/end", {"runId": "x"}, timeout=5.0)
        assert resp.get("serviceUnavailable") is True
    finally:
        c.close()
    out = capsys.readouterr().out
    assert ("[m00nreport] /api/ingest/v2/run/end attempt 1 failed: "
            "HTTP 500, retrying in 1.0s") in out
    assert ("[m00nreport] /api/ingest/v2/run/end attempt 2 failed: "
            "HTTP 500, retrying in 2.0s") in out
    assert ("[m00nreport] /api/ingest/v2/run/end giving up after 3 attempts: "
            "HTTP 500") in out


def test_debug_false_prints_nothing(mock_ingest, capsys):
    base, rec = mock_ingest
    rec.fail_first("/api/ingest/v2/run/end", 99)
    c = _client(base, debug=False)
    try:
        c.post_json("/api/ingest/v2/run/end", {"runId": "x"}, timeout=5.0)
    finally:
        c.close()
    out = capsys.readouterr().out
    assert out == ""


def test_upload_stream_from_disk(mock_ingest, tmp_path):
    base, rec = mock_ingest
    p = tmp_path / "video.webm"
    p.write_bytes(b"x" * 70000)  # > one 64KB chunk to exercise chunking
    c = _client(base)
    try:
        resp = c.upload_stream("/api/ingest/v2/attachment/stream",
                               "run-1", "test-1", "video.webm", "video/webm", str(p))
        assert resp["ok"] is True
        assert rec.requests[-1]["files"][0]["size"] == 70000
    finally:
        c.close()
