"""What the transport does when the server says no.

Categories 2, 3 and 4 of the family failure-mode checklist. Every assertion is on
the number of requests the mock received, because "was this retried" has no other
honest answer: a client that swallows an error and one that retries it three
times look identical from the outside.

This client is stdlib-only, on http.client, and parses every response itself.
That is a deliberate choice - no third-party dependency in someone else's test
run - and it means the parsing corner cases are ours rather than a library's.
"""
import json

import pytest

from m00n_reporter.client import HttpClient, PERMANENT_CODES


V2 = "/api/ingest/v2"


@pytest.fixture
def client(mock_ingest):
    url, recorder = mock_ingest
    return HttpClient(url, "m00n_test_key"), recorder


def count(recorder, path):
    return sum(1 for r in recorder.requests if r.get("path") == path)


# --------------------------------------------------------------- transient

def test_a_transient_500_is_retried_and_then_succeeds(client):
    http, recorder = client
    recorder.fail_first(V2 + "/run/start", 1, status=500)

    resp = http.post_json(V2 + "/run/start", {}, timeout=10.0)

    assert not resp.get("error"), resp
    assert count(recorder, V2 + "/run/start") == 2


def test_a_502_from_a_proxy_is_transient(client):
    # The shape a load balancer produces mid-deploy. Treating it as permanent
    # would lose the call for a server that is about to come back.
    http, recorder = client
    recorder.fail_first(V2 + "/test/complete", 1, status=502)

    http.post_json(V2 + "/test/complete", {}, timeout=10.0)

    assert count(recorder, V2 + "/test/complete") == 2


def test_a_transient_error_that_never_clears_gives_up(client):
    http, recorder = client
    recorder.fail_first(V2 + "/run/start", 99, status=503)

    resp = http.post_json(V2 + "/run/start", {}, timeout=10.0)

    assert resp.get("error")
    attempts = count(recorder, V2 + "/run/start")
    assert 2 <= attempts <= 5, f"expected a bounded number of attempts, got {attempts}"


# --------------------------------------------------------------- permanent

# Every code the ingest service emits that a retry cannot fix, read off
# services/ingest rather than copied from a sibling reporter. Enumerated rather
# than sampled: this list held four of the eleven, and each missing one cost a
# full retry cycle on every call for the rest of the suite.
EXPECTED_PERMANENT = [
    "API_KEY_REQUIRED",
    "INVALID_API_KEY",
    "INVALID_API_KEY_FORMAT",
    "SUBSCRIPTION_INACTIVE",
    "RUN_ACCESS_DENIED",
    "RUN_NOT_FOUND",
    "RUN_NOT_ACTIVE",
    "RUN_ATTACHMENT_LIMIT_EXCEEDED",
    "ATTACHMENT_TOO_LARGE",
    "PRESIGN_BINDING_UNKNOWN",
    "UPLOAD_NOT_FOUND",
]


@pytest.mark.parametrize("code", EXPECTED_PERMANENT)
def test_a_permanent_error_is_attempted_exactly_once(client, code):
    http, recorder = client
    recorder.fail_first(V2 + "/test/complete", 99, status=400,
                        body={"error": "denied", "code": code})

    resp = http.post_json(V2 + "/test/complete", {}, timeout=10.0)

    assert count(recorder, V2 + "/test/complete") == 1, f"{code} was retried"
    assert resp.get("permanent") is True, f"{code} should be reported as permanent"


def test_an_unrecognised_code_is_still_retried(client):
    # The safe default. Treating an unknown code as permanent would silently drop
    # data for any code the service adds later.
    http, recorder = client
    recorder.fail_first(V2 + "/test/complete", 99, status=500,
                        body={"error": "weird", "code": "SOMETHING_NEW"})

    http.post_json(V2 + "/test/complete", {}, timeout=10.0)

    assert count(recorder, V2 + "/test/complete") > 1


def test_the_permanent_set_matches_what_the_service_sends():
    # A membership check as well as the behaviour checks above, so a code removed
    # from the set fails here with a name rather than as one of eleven identical
    # retry assertions.
    missing = [c for c in EXPECTED_PERMANENT if c not in PERMANENT_CODES]
    assert missing == [], f"these codes will be retried pointlessly: {missing}"


# ------------------------------------------------------ bodies that are not ours

def test_a_non_json_error_body_does_not_raise(client):
    # A proxy or CDN answering 413 or 502 sends HTML or plain text. In the JUnit
    # reporter the equivalent threw an unchecked exception straight past the retry
    # handler and into the user's test.
    http, recorder = client
    recorder.fail_first(V2 + "/test/complete", 99, status=413,
                        body="<html>Payload Too Large</html>")

    resp = http.post_json(V2 + "/test/complete", {}, timeout=10.0)

    assert isinstance(resp, dict), "a response object, not an exception"
    assert resp.get("error")


def test_a_200_with_a_non_json_body_does_not_raise(client):
    http, recorder = client
    recorder.fail_first(V2 + "/run/end", 99, status=200, body="OK")

    resp = http.post_json(V2 + "/run/end", {}, timeout=10.0)

    assert isinstance(resp, dict)


def test_a_200_of_the_wrong_shape_is_not_a_started_run(client):
    http, recorder = client
    recorder.fail_first(V2 + "/run/start", 99, status=200, body={"unexpected": True})

    resp = http.post_json(V2 + "/run/start", {}, timeout=10.0)

    assert resp.get("runId") is None


# --------------------------------------------------------------- the API key

def test_every_request_carries_the_api_key(client):
    http, recorder = client

    http.post_json(V2 + "/run/start", {}, timeout=10.0)

    last = [r for r in recorder.requests if r.get("path") == V2 + "/run/start"][-1]
    assert last.get("api_key") == "m00n_test_key"


def test_a_body_that_cannot_be_serialized_does_not_raise(client):
    # A circular reference in user metadata. json.dumps raises, and a reporter
    # that let that escape would fail the user's run over their own object graph.
    http, _ = client
    circular = {}
    circular["self"] = circular

    try:
        http.post_json(V2 + "/run/end", circular, timeout=10.0)
    except (ValueError, TypeError) as exc:
        pytest.fail(f"serialization must not escape the client: {exc!r}")
