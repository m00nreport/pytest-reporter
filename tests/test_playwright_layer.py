"""Pinning tests for the optional Playwright instrumentation layer.

No real browser is needed: a FakePage records calls and the layer is exercised
against it. The layer's activation gate (is_available / the import probe) is
monkeypatchable so both the inert path and the active path are proven here and
in the pytester e2e below.
"""
import os

import pytest

from m00n_reporter import playwright_layer as pl
from m00n_reporter.steps import StepCollector


# ---------------- test doubles ----------------

class _DummyBatcher:
    """StepCollector only touches this when realtime=True; the layer tests run
    the collector with realtime=False so nothing is streamed."""

    def add(self, event):
        pass


def _collector():
    return StepCollector("run-1", "test-1", _DummyBatcher(), realtime=False)


class FakePage:
    """Records every wrapped call. screenshot() returns bytes."""

    def __init__(self):
        self.calls = []

    def goto(self, url, **kwargs):
        self.calls.append(("goto", url))
        return "goto-result"

    def click(self, selector, **kwargs):
        self.calls.append(("click", selector))

    def fill(self, selector, value, **kwargs):
        self.calls.append(("fill", selector, value))

    def wait_for_load_state(self, *args, **kwargs):
        self.calls.append(("wait_for_load_state",) + args)

    def evaluate(self, expression, *args, **kwargs):
        self.calls.append(("evaluate", expression))
        return 42

    def screenshot(self, **kwargs):
        self.calls.append(("screenshot",))
        return b"PNGDATA"


class RaisingPage(FakePage):
    def click(self, selector, **kwargs):
        raise ValueError("element not found")

    def screenshot(self, **kwargs):
        raise RuntimeError("page closed")


class SlottedPage:
    """__slots__ with no per-name slots => setattr of a wrapper raises, proving
    the iron rule swallows per-method wrapping failures."""

    __slots__ = ()

    def goto(self, url, **kwargs):
        return "ok"


# ---------------- instrument_page: step emission ----------------

def test_instrument_emits_pw_api_steps_with_title_format():
    page = FakePage()
    col = _collector()
    pl.instrument_page(page, col)

    assert page.goto("https://example.test") == "goto-result"
    page.fill("#name", "alice")

    steps = col.finalize()
    assert [s["title"] for s in steps] == [
        "page.goto('https://example.test')",
        "page.fill('#name')",
    ]
    assert all(s["category"] == "pw:api" for s in steps)
    assert all(s["status"] == "passed" for s in steps)
    # the underlying method still ran
    assert page.calls == [("goto", "https://example.test"), ("fill", "#name", "alice")]


def test_instrument_no_positional_arg_title():
    page = FakePage()
    col = _collector()
    pl.instrument_page(page, col)
    page.wait_for_load_state()
    steps = col.finalize()
    assert steps[0]["title"] == "page.wait_for_load_state()"


def test_instrument_truncates_first_arg_repr_to_120_chars():
    page = FakePage()
    col = _collector()
    pl.instrument_page(page, col)
    long_arg = "x" * 500
    page.goto(long_arg)
    steps = col.finalize()
    title = steps[0]["title"]
    inner = title[len("page.goto("):-1]  # strip "page.goto(" ... ")"
    assert len(inner) == 120
    assert title.startswith("page.goto(")
    assert title.endswith(")")


def test_instrument_propagates_exception_and_marks_step_failed():
    page = RaisingPage()
    col = _collector()
    pl.instrument_page(page, col)

    with pytest.raises(ValueError, match="element not found"):
        page.click("#missing")

    steps = col.finalize()
    assert len(steps) == 1
    assert steps[0]["title"] == "page.click('#missing')"
    assert steps[0]["status"] == "failed"
    assert steps[0]["error"]["message"] == "element not found"


def test_double_instrument_is_idempotent():
    page = FakePage()
    col = _collector()
    pl.instrument_page(page, col)
    wrapped_goto = page.goto
    pl.instrument_page(page, col)  # second call must be a no-op
    assert page.goto is wrapped_goto
    assert getattr(page, "_m00n_instrumented", False) is True

    page.goto("https://x.test")
    steps = col.finalize()
    assert len(steps) == 1  # exactly one step, not double-wrapped


def test_instrument_skips_absent_methods_without_error():
    class Sparse:
        def goto(self, url, **kwargs):
            return "ok"

    page = Sparse()
    col = _collector()
    pl.instrument_page(page, col)  # must not raise despite most methods absent
    page.goto("https://x.test")
    assert len(col.finalize()) == 1


def test_wrapping_failure_is_swallowed_iron_rule():
    page = SlottedPage()
    col = _collector()
    # setattr on a slotted instance raises; instrument_page must swallow it.
    pl.instrument_page(page, col)
    # original method still callable, no steps recorded, no exception raised
    assert page.goto("https://x.test") == "ok"
    assert col.finalize() == []


# ---------------- micro-hardening: start_step/title-format guard ----------------

class _RaisingStartStepCollector:
    """start_step always raises. end_step must never be reached - if the
    wrapper hardening is broken, calling it here fails the test loudly."""

    def start_step(self, title, category="test.step"):
        raise RuntimeError("collector.start_step is broken")

    def end_step(self, handle, error=None):
        raise AssertionError("end_step must not be called when start_step failed")


class _BoomRepr:
    """A hostile positional arg whose __repr__ raises, so _format_title()
    itself blows up before collector.start_step is ever reached."""

    def __repr__(self):
        raise RuntimeError("bad repr")


def test_wrapper_hardened_against_start_step_failure():
    # collector.start_step raising must not prevent the underlying Playwright
    # call from running, and must not raise into user code - the original
    # method's return value is passed through untouched.
    page = FakePage()
    col = _RaisingStartStepCollector()
    pl.instrument_page(page, col)

    assert page.goto("https://x.test") == "goto-result"
    assert page.calls == [("goto", "https://x.test")]


def test_wrapper_hardened_against_title_formatting_failure():
    # A hostile __repr__ on the first positional arg makes _format_title()
    # raise. The guard must fall through to the ORIGINAL method untouched -
    # no step recorded, no exception surfaced, return value passed through.
    page = FakePage()
    col = _collector()
    pl.instrument_page(page, col)

    boom = _BoomRepr()
    assert page.goto(boom) == "goto-result"
    assert page.calls == [("goto", boom)]
    assert col.finalize() == []


# ---------------- capture_failure_screenshot ----------------

def test_capture_failure_screenshot_returns_bytes():
    page = FakePage()
    assert pl.capture_failure_screenshot(page) == b"PNGDATA"


def test_capture_failure_screenshot_none_on_raise():
    page = RaisingPage()
    assert pl.capture_failure_screenshot(page) is None


def test_capture_failure_screenshot_none_on_non_bytes():
    class WeirdPage:
        def screenshot(self, **kwargs):
            return "not-bytes"

    assert pl.capture_failure_screenshot(WeirdPage()) is None


# ---------------- find_run_artifacts ----------------

def _make_pw_layout(tmp_path, node_id):
    from slugify import slugify
    slug = slugify(node_id)
    test_dir = tmp_path / slug
    test_dir.mkdir(parents=True)
    (test_dir / "video.webm").write_bytes(b"webm")
    (test_dir / "trace.zip").write_bytes(b"zip")
    (test_dir / "test-failed-1.png").write_bytes(b"png")  # not returned
    return test_dir


def test_find_run_artifacts_returns_webm_and_trace(tmp_path):
    node_id = "tests/test_login.py::test_ok[chromium]"
    test_dir = _make_pw_layout(tmp_path, node_id)
    found = pl.find_run_artifacts(str(tmp_path), node_id)
    names = sorted(os.path.basename(p) for p in found)
    assert names == ["trace.zip", "video.webm"]
    assert all(os.path.isfile(p) for p in found)
    assert all(str(test_dir) in p for p in found)


def test_find_run_artifacts_multi_context_trace_variants(tmp_path):
    from slugify import slugify
    node_id = "test_x.py::test_multi"
    test_dir = tmp_path / slugify(node_id)
    test_dir.mkdir(parents=True)
    (test_dir / "trace-1.zip").write_bytes(b"a")
    (test_dir / "trace-2.zip").write_bytes(b"b")
    (test_dir / "video-1.webm").write_bytes(b"c")
    found = sorted(os.path.basename(p) for p in pl.find_run_artifacts(str(tmp_path), node_id))
    assert found == ["trace-1.zip", "trace-2.zip", "video-1.webm"]


def test_find_run_artifacts_empty_when_dir_missing(tmp_path):
    assert pl.find_run_artifacts(str(tmp_path), "test_x.py::test_absent") == []


def test_find_run_artifacts_empty_on_blank_node_id(tmp_path):
    assert pl.find_run_artifacts(str(tmp_path), "") == []


def test_find_run_artifacts_empty_on_garbage_output_dir():
    assert pl.find_run_artifacts("\x00::not-a-dir", "test_x.py::test_y") == []


# ---------------- is_available / import probe ----------------

def test_is_available_true_with_real_playwright():
    # playwright is installed in this venv (controller-provisioned dev deps)
    assert pl.is_available() is True


def test_is_available_false_on_import_failure(monkeypatch):
    def boom():
        raise ImportError("simulated: no playwright")

    monkeypatch.setattr(pl, "_import_probe", boom)
    assert pl.is_available() is False


# ---------------- plugin e2e via pytester + mock_ingest ----------------

_FAKE_PAGE_SRC = """
import pytest

class FakePage:
    def __init__(self):
        self.calls = []
    def goto(self, url, **kwargs):
        self.calls.append(("goto", url))
    def click(self, selector, **kwargs):
        self.calls.append(("click", selector))
    def screenshot(self, **kwargs):
        return b"PNGDATA"

@pytest.fixture
def page():
    return FakePage()

def test_uses_page(page):
    page.goto("https://example.test")
    page.click("#submit")
"""


def _run_e2e(pytester, monkeypatch, mock_ingest, extra_conftest=None):
    base, rec = mock_ingest
    pytester.makepyfile(test_page_scenarios=_FAKE_PAGE_SRC)
    if extra_conftest is not None:
        pytester.makeconftest(extra_conftest)
    for k, v in {"M00N_SERVER_URL": base, "M00N_API_KEY": "m00n_test"}.items():
        monkeypatch.setenv(k, v)
    result = pytester.runpytest_subprocess("-p", "m00n_reporter.plugin")
    return result, rec


def _complete_for(rec, name):
    for r in rec.requests:
        if r["path"] == "/api/ingest/v2/test/complete" and r["json"]["titlePath"][-1] == name:
            return r["json"]
    raise AssertionError(f"no test/complete for {name}")


def test_e2e_page_fixture_instrumented_with_real_playwright(pytester, monkeypatch, mock_ingest):
    # playwright IS installed here, so is_available() is True and the full
    # plugin path instruments the fake page: page.<method>() calls surface as
    # pw:api steps in the test/complete payload. Lifecycle stays intact.
    result, rec = _run_e2e(pytester, monkeypatch, mock_ingest)
    result.assert_outcomes(passed=1)
    complete = _complete_for(rec, "test_uses_page")
    titles = [(s["title"], s["category"]) for s in complete["steps"]]
    assert ("page.goto('https://example.test')", "pw:api") in titles
    assert ("page.click('#submit')", "pw:api") in titles


_INERT_CONFTEST = """
# Simulate "playwright not importable" deterministically, regardless of what is
# installed in this venv: force the layer's import probe to fail so is_available()
# returns False and the full plugin path stays inert.
import m00n_reporter.playwright_layer as _pl

def _boom():
    raise ImportError("simulated: no playwright in this environment")

_pl._import_probe = _boom
"""


def test_e2e_page_fixture_inert_without_playwright(pytester, monkeypatch, mock_ingest):
    # With the import probe forced to fail, the layer is inert: the fake page is
    # NOT instrumented, no pw:api steps are recorded, yet the test still
    # lifecycles correctly (test/start + test/complete recorded, exit 0).
    result, rec = _run_e2e(pytester, monkeypatch, mock_ingest, extra_conftest=_INERT_CONFTEST)
    result.assert_outcomes(passed=1)
    complete = _complete_for(rec, "test_uses_page")
    assert all(s["category"] != "pw:api" for s in complete["steps"])
    # no browser instrumentation means no steps at all for this test
    assert complete["steps"] == []


# ---------------- teardown-phase artifact pickup (Task 3 fix) ----------------
#
# Reproduces the real pytest-playwright ordering that made complete-time
# find_run_artifacts() structurally return []: its ArtifactsRecorder writes
# video.webm/trace.zip during the page/context fixture's OWN teardown, which
# pytest runs strictly AFTER pytest_runtest_makereport already fired for
# report.when == "call". This fixture's `page` finalizer writes the artifact
# files at that exact late point in the pytest lifecycle (after the call-phase
# report, during pytest's teardown phase) - a faithful in-process stand-in for
# the real pytest-playwright fixture without needing a real browser.

_LATE_ARTIFACT_FIXTURE = """
import os
import pytest

class FakePage:
    def __init__(self):
        self.calls = []
    def goto(self, url, **kwargs):
        self.calls.append(("goto", url))
    def screenshot(self, **kwargs):
        return b"PNGDATA"

@pytest.fixture
def page(request):
    p = FakePage()
    yield p
    # Written during THIS fixture's finalizer, i.e. during pytest's teardown
    # phase - after report.when == "call" has already been reported.
    from slugify import slugify
    output_dir = request.config.getoption("--output")
    test_dir = os.path.join(output_dir, slugify(request.node.nodeid))
    os.makedirs(test_dir, exist_ok=True)
    with open(os.path.join(test_dir, "video.webm"), "wb") as fh:
        fh.write(b"webm-bytes")
    with open(os.path.join(test_dir, "trace.zip"), "wb") as fh:
        fh.write(b"zip-bytes")

def test_fails_with_late_artifacts(page):
    page.goto("https://example.test")
    assert False, "trigger failure so screenshot + artifact pickup both run"

def test_passes_with_late_artifacts(page):
    page.goto("https://example.test")
"""


def test_teardown_phase_pickup_after_late_artifacts(pytester, monkeypatch, mock_ingest, tmp_path):
    # RED before the Task 3 fix: find_run_artifacts() ran at call-time
    # completion, before this fixture's finalizer had written video.webm/
    # trace.zip, so only screenshot.png was ever uploaded. GREEN after: the
    # teardown-phase makereport hook runs find_run_artifacts() + submit_path()
    # AFTER the files exist, so all three uploads show up.
    base, rec = mock_ingest
    pytester.makepyfile(test_late=_LATE_ARTIFACT_FIXTURE)
    for k, v in {"M00N_SERVER_URL": base, "M00N_API_KEY": "m00n_test"}.items():
        monkeypatch.setenv(k, v)
    output_dir = tmp_path / "test-results"
    result = pytester.runpytest_subprocess(
        "-p", "m00n_reporter.plugin", "--output", str(output_dir))
    result.assert_outcomes(passed=1, failed=1)

    uploads = [r for r in rec.requests
               if r["path"] in ("/api/ingest/v2/attachment/upload",
                                "/api/ingest/v2/attachment/stream")]
    fail_complete = _complete_for(rec, "test_fails_with_late_artifacts")
    fail_uploads = [r for r in uploads if r["fields"]["testId"] == fail_complete["testId"]]
    names = sorted(f["filename"] for r in fail_uploads for f in r["files"])
    assert names == ["screenshot.png", "trace.zip", "video.webm"]

    # the passing attempt never fails, so no artifacts are collected for it
    # (matches the existing failure-only screenshot policy)
    pass_complete = _complete_for(rec, "test_passes_with_late_artifacts")
    pass_uploads = [r for r in uploads if r["fields"]["testId"] == pass_complete["testId"]]
    assert pass_uploads == []


def test_teardown_phase_pickup_only_once_per_attempt(pytester, monkeypatch, mock_ingest, tmp_path):
    # Guard: even if pytest_runtest_makereport(when="teardown") were somehow
    # invoked more than once for the same attempt, submit_path must only be
    # called once per artifact - proven indirectly here by asserting exactly
    # one upload per artifact file for the single failing attempt.
    base, rec = mock_ingest
    pytester.makepyfile(test_late=_LATE_ARTIFACT_FIXTURE.replace(
        "def test_passes_with_late_artifacts(page):\n    page.goto(\"https://example.test\")\n",
        ""))
    for k, v in {"M00N_SERVER_URL": base, "M00N_API_KEY": "m00n_test"}.items():
        monkeypatch.setenv(k, v)
    output_dir = tmp_path / "test-results"
    result = pytester.runpytest_subprocess(
        "-p", "m00n_reporter.plugin", "--output", str(output_dir))
    result.assert_outcomes(failed=1)

    uploads = [r for r in rec.requests
               if r["path"] in ("/api/ingest/v2/attachment/upload",
                                "/api/ingest/v2/attachment/stream")]
    all_names = [f["filename"] for r in uploads for f in r["files"]]
    assert sorted(all_names) == ["screenshot.png", "trace.zip", "video.webm"]
