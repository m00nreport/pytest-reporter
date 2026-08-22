from m00n_reporter.attachments import AttachmentPool
from m00n_reporter.client import HttpClient


def _pool(base):
    return AttachmentPool(HttpClient(base, "m00n_test"), max_workers=4)


def test_small_bytes_go_multipart(mock_ingest):
    base, rec = mock_ingest
    pool = _pool(base)
    pool.submit_bytes("r1", "t1", "notes.txt", "text/plain", b"hello")
    assert pool.wait_all(timeout=10.0)
    req = [r for r in rec.requests if r["path"].endswith("/attachment/upload")][-1]
    assert req["files"][0]["filename"] == "notes.txt"


def test_large_path_goes_stream(mock_ingest, tmp_path):
    base, rec = mock_ingest
    big = tmp_path / "trace.zip"
    big.write_bytes(b"z" * (10 * 1024 * 1024 + 1))  # just over threshold
    pool = _pool(base)
    pool.submit_path("r1", "t1", str(big))
    assert pool.wait_all(timeout=30.0)
    assert any(r["path"].endswith("/attachment/stream") for r in rec.requests)


def test_small_path_guesses_content_type(mock_ingest, tmp_path):
    base, rec = mock_ingest
    png = tmp_path / "shot.png"
    png.write_bytes(b"\x89PNG fake")
    pool = _pool(base)
    pool.submit_path("r1", "t1", str(png))
    assert pool.wait_all(timeout=10.0)
    req = [r for r in rec.requests if r["path"].endswith("/attachment/upload")][-1]
    assert req["files"][0]["content_type"] == "image/png"


def test_run_limit_stops_further_uploads(mock_ingest, capsys):
    base, rec = mock_ingest
    rec.fail_first("/api/ingest/v2/attachment/upload", 99, status=413,
                   body={"error": "limit", "code": "RUN_ATTACHMENT_LIMIT_EXCEEDED",
                         "currentBytes": 0, "limitBytes": 200 * 1024 * 1024})
    pool = _pool(base)
    pool.submit_bytes("r1", "t1", "a.txt", "text/plain", b"a")
    pool.wait_all(timeout=10.0)
    # limit_reached flips from the live response itself (no manual poking) -
    # closes the old "real limit-code detection untested" backlog item.
    assert pool.limit_reached is True
    err = capsys.readouterr().err
    # currentBytes 0 must render as "0", not "?" (regression pin for the
    # `is not None` fix - `if used` would treat 0 as falsy).
    assert "(0/200 MB used)" in err
    before = len(rec.requests)
    pool.submit_bytes("r1", "t1", "b.txt", "text/plain", b"b")
    pool.wait_all(timeout=5.0)
    assert len(rec.requests) == before  # skipped, no new request


def test_limit_log_renders_zero_bytes_as_0_not_question_mark(mock_ingest, capsys):
    base, rec = mock_ingest
    pool = _pool(base)
    # Direct unit pin on the rendering fix itself (currentBytes 0 is a real,
    # falsy-but-valid value - `is not None` must be used, not truthiness).
    pool._check_limit({"code": "RUN_ATTACHMENT_LIMIT_EXCEEDED",
                       "currentBytes": 0, "limitBytes": 200 * 1024 * 1024})
    assert pool.limit_reached is True
    err = capsys.readouterr().err
    assert "(0/200 MB used)" in err
    assert "?" not in err


def test_wait_all_shuts_down_executor_and_later_submits_are_a_noop(mock_ingest):
    base, rec = mock_ingest
    pool = _pool(base)
    pool.submit_bytes("r1", "t1", "a.txt", "text/plain", b"a")
    assert pool.wait_all(timeout=10.0) is True
    before = len(rec.requests)
    # submit-after-wait_all must be a safe silent no-op: the executor is
    # already shut down, and _schedule's RuntimeError guard swallows it.
    pool.submit_bytes("r1", "t1", "b.txt", "text/plain", b"b")
    pool.submit_path("r1", "t1", __file__)
    assert pool.wait_all(timeout=5.0) is True
    assert len(rec.requests) == before


def test_the_limit_also_stops_uploads_already_queued(mock_ingest):
    # The gate was only read at submit time, and a failing test submits its
    # screenshot, video and trace at once - so by the time the first 413 came
    # back, everything else was already sitting in the queue and went out
    # anyway. Each one uploads megabytes the server refuses on arrival: the
    # user waits out the whole backlog at shutdown, and the ingest service
    # spends real CPU rejecting it.
    base, rec = mock_ingest
    rec.fail_first("/api/ingest/v2/attachment/upload", 999, status=413,
                   body={"error": "limit", "code": "RUN_ATTACHMENT_LIMIT_EXCEEDED",
                         "currentBytes": 200 * 1024 * 1024,
                         "limitBytes": 200 * 1024 * 1024})
    pool = _pool(base)

    for i in range(40):
        pool.submit_bytes("r1", "t1", f"shot-{i}.png", "image/png", b"x" * 1024)
    assert pool.wait_all(timeout=30.0)

    uploads = [r for r in rec.requests if r["path"].endswith("/attachment/upload")]
    assert pool.limit_reached is True
    assert len(uploads) < 40, "every queued upload was sent after the limit was known"
    # Four workers, so a few are in flight when the flag flips. Anything beyond
    # that is work the pool knew was pointless before it started it.
    assert len(uploads) <= 12, f"{len(uploads)} uploads got through the latch"
