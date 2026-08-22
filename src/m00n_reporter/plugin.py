"""pytest plugin wiring. Iron rule: never fail the test run - every hook body
is guarded. Deliberate improvements over the JS reporter 1.0.10 (aligned with
its planned 1.0.11): health probe prefers /api/ingest/health, validates the
JSON body, and never disables the reporter when run/start succeeded; and
fire-and-forget calls retry transient 5xx via the client worker thread.
test/start stays fire-and-forget (does not block the test body), but
_complete_attempt waits on its completion event before posting test/complete
synchronously, so the two calls cannot land at the server out of order when
test/start's retries are still in flight."""
import http.client
import json
import os
import ssl
import sys
import uuid
from urllib.parse import urlsplit

import pytest

from .attachments import (AttachmentPool, END_UPLOAD_WAIT_TIMEOUT,
                          set_active_attachment_context)
from . import playwright_layer
from .ci import detect_ci_attributes
from .client import HttpClient
from .config import resolve_config
from .steps import StepBatcher, StepCollector, set_active_collector
from .util import now_iso, strip_ansi

V2 = "/api/ingest/v2"
_PREFIX = "[m00nreport]"
_HEALTH_PATHS = ("/api/ingest/health", "/healthz")
_PROBE_TIMEOUT = 2.0

# This module is a plugin object in its own right (it carries pytest_addoption /
# pytest_configure). It is loaded either automatically via the "m00nreport"
# pytest11 entry point OR explicitly via `-p m00n_reporter.plugin`. When the
# package is installed AND someone force-loads it by module path, pytest would
# register this same module object twice under two different names and pluggy
# raises "Plugin already registered under a different name", crashing the run.
# _PLUGIN_ALIASES + pytest_plugin_registered below block the duplicate alias so
# both load paths coexist - consistent with the iron rule (never crash the run).
_THIS = sys.modules[__name__]
_PLUGIN_ALIASES = ("m00nreport", __name__)


def _info(message):
    """Normal output, on stdout.

    Separate from _warn because a run summary is neither an error nor optional,
    and some CI systems colour stderr as failure while others hide it entirely.
    """
    try:
        print(message)
    except Exception:
        pass


def build_title_path(rel_file, domain):
    r"""The segments that identify one test.

    Two things here were wrong and both produced a SECOND autotest for one test,
    which is worse than an outright failure: the dashboard groups history by this
    path, so each spelling carries half the history and neither looks wrong from
    the inside.

    The file separator is normalised because pytest reports the platform's own -
    "tests\unit\test_login.py" on Windows and "tests/unit/test_login.py" in CI -
    so the same suite run in both places arrived as two different tests.

    The domain is split on dots OUTSIDE brackets only. A plain split tore
    "test_x[1.5]" into "test_x[1" and "5]", and a version string, a URL or a float
    in a parameter id is among the most ordinary things to parametrize on.
    """
    segments = []
    if rel_file:
        segments.append(str(rel_file).replace("\\", "/"))
    segments.extend(_split_domain(domain or ""))
    return segments


def _split_domain(domain):
    """Splits on dots at bracket depth zero, so parameter ids stay whole."""
    parts = []
    current = []
    depth = 0
    for ch in domain:
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth = max(0, depth - 1)
        if ch == "." and depth == 0:
            if current:
                parts.append("".join(current))
                current = []
            continue
        current.append(ch)
    if current:
        parts.append("".join(current))
    return parts


def _warn(message):
    """Emit a single '[m00nreport] ...' notice without ever raising."""
    try:
        print(message, file=sys.stderr)
    except Exception:
        pass


def pytest_plugin_registered(plugin, manager):
    # Runs (historically) for this module's own registration. Whatever name we
    # were registered under wins; block the other known alias so the second
    # loader is skipped instead of raising.
    if plugin is not _THIS:
        return
    try:
        registered_as = manager.get_name(plugin)
        for alias in _PLUGIN_ALIASES:
            if alias != registered_as and manager.get_plugin(alias) is None \
                    and not manager.is_blocked(alias):
                manager.set_blocked(alias)
    except Exception as exc:  # never let plugin bookkeeping fail the run
        _warn(f"{_PREFIX} plugin registration guard failed: {exc}")


def pytest_addoption(parser):
    # Same guard class as pytest_configure below: option/ini registration is
    # low-risk but must never be able to crash collection either.
    try:
        group = parser.getgroup("m00nreport")
        group.addoption("--m00n-server-url", dest="m00n_server_url", default=None,
                        help="M00N Report server URL (env M00N_SERVER_URL)")
        group.addoption("--m00n-api-key", dest="m00n_api_key", default=None,
                        help="Project API key m00n_... (env M00N_API_KEY)")
        group.addoption("--m00n-launch", dest="m00n_launch", default=None,
                        help="Launch title (env M00N_LAUNCH)")
        group.addoption("--m00n-tags", dest="m00n_tags", default=None,
                        help="Comma-separated tags (env M00N_TAGS)")
        group.addoption("--m00n-attributes", dest="m00n_attributes", default=None,
                        help="JSON object of custom run attributes")
        group.addoption("--m00n-debug", dest="m00n_debug", action="store_true", default=False)
        group.addoption("--m00n-disable", dest="m00n_disable", action="store_true", default=False)
        for ini in ("m00n_server_url", "m00n_api_key", "m00n_launch", "m00n_tags",
                    "m00n_attributes", "m00n_debug"):
            parser.addini(ini, help=f"m00nreport: {ini}", default=None)
    except Exception as exc:  # never let option registration fail the run
        _warn(f"{_PREFIX} Reporter disabled: {exc}")


def _detect_xdist_role(config):
    """Classify this process for pytest-xdist coordination.

    Returns (role, shared_run_id):
      - "worker": a distributed worker. xdist populates config.workerinput on
        workers only; the master seeds our run id there via
        pytest_configure_node, so we read it back here (may be None if the
        master failed to start a run - the worker then stays inert).
      - "master": the xdist controller (--dist != "no", not a worker). It owns
        run/start and run/end; workers report the tests.
      - "standalone": a plain, non-xdist run. Behavior is unchanged from before
        xdist support existed.
    """
    if hasattr(config, "workerinput") or os.environ.get("PYTEST_XDIST_WORKER"):
        run_id = None
        try:
            run_id = getattr(config, "workerinput", {}).get("m00n_run_id")
        except Exception:
            run_id = None
        return "worker", run_id
    try:
        dist = config.getoption("dist", "no")
    except Exception:
        dist = "no"
    if dist and dist != "no":
        return "master", None
    return "standalone", None


def pytest_configure(config):
    # Markers must always register regardless of what happens below, so this
    # call stays unguarded by design.
    config.addinivalue_line(
        "markers", "m00n(case_id=..., tags=[...]): link this test to a M00N Report "
        "test case and add per-test tags")
    try:
        cfg = resolve_config(config, os.environ)
        if cfg is None:
            _warn_partial_config(config)
            return
        role, shared_run_id = _detect_xdist_role(config)
        config.pluginmanager.register(
            M00nReporter(cfg, role=role, shared_run_id=shared_run_id),
            "m00nreporter-instance")
    except Exception as exc:
        # e.g. a malformed --m00n-server-url / M00N_SERVER_URL (urlsplit(...).port
        # raises ValueError on something like "http://host:notaport") must never
        # escalate to a pytest INTERNALERROR - degrade to a single warning instead.
        _warn(f"{_PREFIX} Reporter disabled: {exc}")


def _get_opt(config, name):
    try:
        return config.getoption(name, default=None)
    except (ValueError, KeyError):
        return None


def _warn_partial_config(config):
    """resolve_config() returned None - stay silent unless exactly one of
    (server url, api key) is discoverable, which usually means a typo/missing
    env var rather than a deliberately unconfigured reporter."""
    if _get_opt(config, "m00n_disable"):
        return
    has_url = bool(os.environ.get("M00N_SERVER_URL") or _get_opt(config, "m00n_server_url"))
    has_key = bool(os.environ.get("M00N_API_KEY") or _get_opt(config, "m00n_api_key"))
    if has_url != has_key:
        _warn(f"{_PREFIX} serverUrl and apiKey are required. Reporter disabled.")


class M00nReporter:
    """Owns one test run's lifecycle. Registered only when config resolves.

    Every hook delegates to a private worker wrapped in try/except so a bug or a
    dead server degrades to a single '[m00nreport]' notice - the test run itself
    never fails because of the reporter.

    pytest-xdist coordination (reportportal/allure-style master/worker split):
      - "standalone" (no xdist): starts the run at collection_finish, reports
        every test, closes the run at sessionfinish - unchanged from before.
      - "master" (xdist controller): starts the run ONCE at pytest_configure_node
        (the master never collects items, so `total` is omitted) and shares the
        run id with every worker via node.workerinput. It runs no per-test hooks
        (workers execute the tests) but owns run/end at sessionfinish, whose
        status comes from the controller-aggregated session.testsfailed.
      - "worker": inherits the master's run id from config.workerinput, skips the
        health probe + run/start entirely, reports its slice of tests, and at
        sessionfinish flushes/drains but never sends run/end (the master owns it).
    """

    def __init__(self, cfg, role="standalone", shared_run_id=None):
        self._cfg = cfg
        self._client = HttpClient(cfg.server_url, cfg.api_key, debug=cfg.debug)
        self._batcher = StepBatcher(self._client)
        self._pool = AttachmentPool(self._client)
        # What the summary reports: attempts this process sent, not what the
        # server holds. Those differ while uploads are still in flight, and the
        # honest number is the one we can observe.
        self._started_tests = 0
        self._reported_tests = 0
        self._role = role
        self._run_id = None
        self._enabled = True
        self._probe_ok = False
        self._service_failures = 0
        self._run_started = False  # master guard: start the run at most once
        if role == "worker":
            # The master seeded (or failed to seed) our run id via workerinput.
            # Either way a worker never starts its own run - the master owns
            # run/start and run/end. With no shared id, stay inert.
            if shared_run_id:
                self._run_id = shared_run_id
            else:
                self._enabled = False

    # ---------------- lifecycle hooks (all guarded) ----------------

    def pytest_collection_finish(self, session):
        # Never on a collection-only invocation. --collect-only is what an IDE runs
        # on every save to refresh its test tree, and what a CI job runs to shard a
        # suite, so this created a real launch - with a real run id and zero tests -
        # every few seconds while someone was typing. They then have to find their
        # actual runs among them.
        #
        # --setup-only and --setup-plan are the same shape: pytest walks fixtures
        # and reports nothing, so a run started here is one that never ends.
        option = getattr(session.config, "option", None)
        if any(getattr(option, name, False)
               for name in ("collectonly", "setuponly", "setupplan")):
            return

        # run/start is deferred to here so total == the collected item count.
        # Standalone only: under xdist the master starts the run at
        # pytest_configure_node (it never reaches collection) and workers inherit
        # the run id, so neither may start a run here. Workers DO fire this hook
        # (they collect the full suite), so the role guard is load-bearing.
        if self._role != "standalone":
            return
        try:
            self._start_run(total=len(session.items))
        except Exception as exc:
            self._enabled = False
            _warn(f"{_PREFIX} failed to start run: {exc}. Reporter disabled.")

    @pytest.hookimpl(optionalhook=True)
    def pytest_configure_node(self, node):
        # xdist controller hook (optional so the plugin loads fine without
        # xdist installed): fired on the MASTER once per worker, before that
        # worker starts. Start the run exactly once here - this is the earliest
        # point the master can, and it must precede every worker so the shared
        # run id is available in node.workerinput when the worker boots. The
        # master does not collect items, so `total` is unknown and omitted.
        if self._role != "master":
            return
        try:
            if not self._run_started:
                self._run_started = True
                self._start_run(total=None)
            if self._run_id is not None:
                node.workerinput["m00n_run_id"] = self._run_id
        except Exception as exc:
            self._enabled = False
            _warn(f"{_PREFIX} failed to start run: {exc}. Reporter disabled.")

    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodedown(self, node, error):
        # The counters live in the workers, because the workers are what run the
        # tests - the master runs no per-test hook at all. Its own counters
        # therefore stay at zero, and the summary it prints is the only one the
        # user sees, so it used to end every successful parallel run with
        # "Tests: 0/0 reported" directly under pytest's own "40 passed".
        #
        # workeroutput is xdist's channel for exactly this, and it arrives here,
        # before the terminal summary. A worker that died without publishing
        # simply contributes nothing, which under-reports rather than lies.
        if self._role != "master":
            return
        output = getattr(node, "workeroutput", None) or {}
        try:
            self._started_tests += int(output.get("m00n_started", 0) or 0)
            self._reported_tests += int(output.get("m00n_reported", 0) or 0)
        except (TypeError, ValueError):
            pass

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_setup(self, item):
        # A wrapper so our start logic runs before the skipping plugin's
        # tryfirst setup hook can raise Skipped - guaranteeing a test/start is
        # emitted even for skipped tests.
        try:
            self._start_attempt(item)
        except Exception as exc:
            _warn(f"{_PREFIX} failed to record test start: {exc}")
        return (yield)

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_call(self, item):
        # funcargs are populated by the time the call phase runs (setup is
        # done), which is where the Playwright `page` fixture becomes reachable.
        # Instrument BEFORE the test body executes so page.<method>() calls in
        # the body surface as pw:api steps. Guarded + inert without playwright.
        try:
            self._instrument_playwright(item)
        except Exception as exc:
            _warn(f"{_PREFIX} failed to instrument playwright page: {exc}")
        return (yield)

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_makereport(self, item, call):
        # Modern wrapper form: `result` is the real TestReport (or the yield
        # raises directly if a wrapped hookimpl raised - that exception is a
        # foreign failure and must propagate untouched). Only our own guarded
        # calls below run: _complete_attempt() for setup/call reports (test
        # status + steps + failure screenshot, all decided while the page is
        # still live), _collect_teardown_artifacts() for the teardown report
        # (video/trace - pytest-playwright's own ArtifactsRecorder writes
        # those files during the page/context fixture TEARDOWN, i.e. AFTER
        # the call-phase report already fired, so they cannot be picked up
        # any earlier than this hook).
        result = yield
        try:
            if result.when == "teardown":
                self._collect_teardown_artifacts(item)
            else:
                self._complete_attempt(item, result)
        except Exception as exc:
            _warn(f"{_PREFIX} failed to record test result: {exc}")
        return result

    def pytest_terminal_summary(self, terminalreporter, exitstatus, config):
        """The end-of-run report, in pytest's own summary area.

        Printed only when a run actually started, which matches the NUnit
        reporter and is deliberate in both. An unconfigured reporter stays
        completely silent - someone who never configured it never asked for
        reporting, and test_disabled_without_config_no_requests pins that. A
        configured reporter that could not start keeps its single warning, which
        already says what a summary would repeat.

        Workers say nothing: under xdist they share the master's run, and one
        summary per worker would be n copies of the same three lines.
        """
        if self._run_id is None or self._role == "worker":
            return
        try:
            reported = self._reported_tests
            started = max(self._started_tests, reported)
            failed = sum(len(terminalreporter.stats.get(k, ()))
                         for k in ("failed", "error"))
            terminalreporter.write_sep("-", "M00N Report")
            terminalreporter.write_line(f"  Run ID:    {self._run_id}")
            if started:
                terminalreporter.write_line(f"  Tests:     {reported}/{started} reported")
            if failed:
                terminalreporter.write_line(f"  Failed:    {failed}")
        except Exception as exc:
            # A summary that raises would be worse than no summary.
            _warn(f"{_PREFIX} could not print the run summary: {exc}")

    def pytest_sessionfinish(self, session, exitstatus):
        if self._role == "worker":
            # Hand our slice of the count to the master, which is the only
            # process that prints a summary. Set by xdist on the worker's config;
            # absent under an xdist too old to support it, in which case the
            # master falls back to omitting the count rather than printing zero.
            output = getattr(session.config, "workeroutput", None)
            if output is not None:
                output["m00n_started"] = self._started_tests
                output["m00n_reported"] = self._reported_tests
        try:
            self._finish_run(session)
        except Exception as exc:
            _warn(f"{_PREFIX} failed to finalize run: {exc}")

    # ---------------- run/start + health probe ----------------

    def _start_run(self, total=None):
        # IMPROVEMENT over JS 1.0.10: the probe is advisory only. A failed probe
        # never disables the reporter when run/start itself succeeds; it only
        # selects the warning wording when run/start fails.
        self._probe_ok = self._health_probe()
        attributes = {**detect_ci_attributes(os.environ), **self._cfg.attributes}
        body = {
            "launch": self._cfg.launch,
            "tags": self._cfg.tags,
            "startedAt": now_iso(),
            "attributes": attributes,
        }
        # Omit `total` when unknown (xdist master: it never collects items, the
        # workers do). Standalone always passes the collected item count.
        if total is not None:
            body["total"] = total
        resp = self._client.post_json(V2 + "/run/start", body, timeout=60.0)
        run_id = resp.get("runId") if isinstance(resp, dict) else None
        if run_id:
            self._run_id = run_id
            self._enabled = True
            # Said at the moment it becomes true, not at the end. Until this
            # existed, a healthy run and a plugin that never activated produced
            # identical terminal output, so the only way to tell was to open the
            # dashboard - verified on a live stack, where a 16 test run landed 16
            # tests and 14 attachments in silence.
            if self._role != "worker":
                _info(f"{_PREFIX} Run started: {run_id}")
            return
        # run/start failed - disable and pick the wording from the probe state.
        self._enabled = False
        if not self._probe_ok:
            _warn(f"{_PREFIX} Server unavailable ({self._cfg.server_url}). "
                  f"Reporter disabled - tests will continue without reporting.")
        elif resp.get("permanent"):
            _warn(f"{_PREFIX} {resp.get('error', 'permanent error')}. "
                  f"Reporter disabled.")
        else:
            _warn(f"{_PREFIX} {resp.get('error', 'service unavailable')}. "
                  f"Reporter disabled for this run.")

    def _health_probe(self):
        for path in _HEALTH_PATHS:
            if self._probe_get(path):
                return True
        return False

    def _probe_get(self, path):
        conn = None
        try:
            parts = urlsplit(self._cfg.server_url.rstrip("/"))
            secure = parts.scheme == "https"
            host = parts.hostname
            port = parts.port or (443 if secure else 80)
            base = parts.path or ""
            if secure:
                conn = http.client.HTTPSConnection(
                    host, port, timeout=_PROBE_TIMEOUT,
                    context=ssl.create_default_context())
            else:
                conn = http.client.HTTPConnection(host, port, timeout=_PROBE_TIMEOUT)
            conn.request("GET", base + path)
            resp = conn.getresponse()
            raw = resp.read()
            if resp.status != 200:
                return False
            data = json.loads(raw) if raw else {}
            return isinstance(data, dict) and data.get("ok") is True
        except Exception:
            return False
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    # ---------------- per-attempt start ----------------

    def _start_attempt(self, item):
        # The master holds a run id but never executes tests (workers do); its
        # per-test hooks fire only via aggregated reports, so no-op cleanly.
        if self._role == "master" or not self._enabled or self._run_id is None:
            return
        test_id = str(uuid.uuid4())
        # pytest-rerunfailures sets execution_count (1-based) per attempt.
        retry = getattr(item, "execution_count", 1) - 1
        rel_file, _lineno, domain = item.location
        title_path = build_title_path(rel_file, domain)
        started_at = now_iso()
        collector = StepCollector(self._run_id, test_id, self._batcher,
                                  realtime=self._cfg.realtime)
        set_active_collector(collector)
        set_active_attachment_context(self._pool, self._run_id, test_id,
                                      self._cfg.debug)
        item._m00n = {
            "test_id": test_id,
            "retry": retry,
            "title_path": title_path,
            "file_path": rel_file,
            "annotations": self._annotations(item),
            "started_at": started_at,
            "collector": collector,
        }
        self._started_tests += 1
        item._m00n["start_event"] = self._client.fire(V2 + "/test/start", {
            "runId": self._run_id,
            "testId": test_id,
            "titlePath": title_path,
            "filePath": rel_file,
            "retry": retry,
            "startedAt": started_at,
        })

    def _instrument_playwright(self, item):
        # Additive, guarded, inert without the optional layer: wrap the live
        # `page` fixture's curated methods so they emit pw:api steps into this
        # attempt's collector, and remember the page for a failure screenshot.
        if self._role == "master" or not self._enabled or self._run_id is None:
            return
        if not playwright_layer.is_available():
            return
        state = getattr(item, "_m00n", None)
        if state is None:
            return
        funcargs = getattr(item, "funcargs", None) or {}
        page = funcargs.get("page")
        if page is None:
            return
        collector = state.get("collector")
        if collector is None:
            return
        playwright_layer.instrument_page(page, collector)
        state["page"] = page

    @staticmethod
    def _annotations(item):
        marker = item.get_closest_marker("m00n")
        if marker is None:
            return {}
        annotations = {}
        case_id = marker.kwargs.get("case_id")
        if case_id is not None:
            annotations["caseId"] = str(case_id)
        tags = marker.kwargs.get("tags")
        if tags:
            annotations["tags"] = list(tags)
        return annotations

    # ---------------- per-attempt completion ----------------

    def _complete_attempt(self, item, report):
        if self._role == "master" or not self._enabled or self._run_id is None:
            return
        state = getattr(item, "_m00n", None)
        if state is None:
            return
        # The attempt is done on the call report, or on a setup report that
        # skipped/failed (the test never reached its body). This method is
        # never invoked for report.when == "teardown" (routed separately to
        # _collect_teardown_artifacts by pytest_runtest_makereport above), so
        # fixture finalizer errors (teardown-phase failures, e.g. a broken
        # fixture cleanup) still leave the test's already-reported status
        # unchanged - they are not surfaced to M00N Report. Known v1
        # limitation, unrelated to teardown-phase artifact pickup.
        finishes = report.when == "call" or (
            report.when == "setup" and (report.skipped or report.failed))
        if not finishes:
            return

        # test/start was fired asynchronously (client.fire) so it does not
        # block the test body; wait here for that background attempt to
        # finish (success or retries exhausted) before posting test/complete
        # synchronously, so the two calls cannot race out of order at the
        # server under injected retry latency. Bounded: never blocks the run
        # indefinitely (iron rule) - if the wait times out we still report,
        # matching the client's own worst-case retry budget with headroom.
        start_event = state.get("start_event")
        if start_event is not None:
            start_event.wait(timeout=30.0)

        steps = state["collector"].finalize()
        set_active_collector(None)
        set_active_attachment_context(None, None, None)
        status = self._status(report)
        # Remember the outcome for the teardown-phase hook below - it decides
        # whether to scan for video/trace artifacts once the page/context
        # fixtures have actually finished writing them.
        state["status"] = status
        # Playwright failure screenshot only (guarded, additive, inert without
        # the layer). Runs AFTER finalize so it does not fold a page.screenshot()
        # step into the recorded steps. The page is still live at this point,
        # which is exactly why the screenshot (unlike video/trace) is captured
        # here rather than at teardown.
        try:
            self._capture_failure_screenshot(item, state, status)
        except Exception as exc:
            _warn(f"{_PREFIX} failed to capture failure screenshot: {exc}")
        payload = {
            "testId": state["test_id"],
            "runId": self._run_id,
            "filePath": state["file_path"],
            "titlePath": state["title_path"],
            "annotations": state["annotations"],
            "retry": state["retry"],
            "startedAt": state["started_at"],
            "endedAt": now_iso(),
            "status": status,
            "duration": int(report.duration * 1000),
            "error": self._error(report),
            "steps": steps,
            "attachments": [],
        }
        self._reported_tests += 1
        resp = self._client.post_json(V2 + "/test/complete", payload, timeout=60.0)
        self._trip_breaker(resp)

    def _capture_failure_screenshot(self, item, state, status):
        # Only on failure, only when the layer is live, and only the live-page
        # screenshot - this is the one Playwright artifact that MUST run here
        # (call-phase completion) rather than at teardown, because the page is
        # about to be closed by its own fixture's teardown.
        if status != "failed":
            return
        if not playwright_layer.is_available():
            return
        page = state.get("page")
        if page is None:
            return
        data = playwright_layer.capture_failure_screenshot(page)
        if data:
            self._pool.submit_bytes(self._run_id, state["test_id"],
                                    "screenshot.png", "image/png", data)

    # ---------------- teardown-phase artifact pickup ----------------

    def _collect_teardown_artifacts(self, item):
        # pytest-playwright's ArtifactsRecorder writes video.webm/trace.zip
        # during the page/context fixture TEARDOWN (did_finish_test etc.),
        # which runs strictly after the call-phase report already fired (and
        # after _complete_attempt/_capture_failure_screenshot above). So
        # find_run_artifacts() is only meaningful here, in the teardown-phase
        # report - calling it any earlier structurally returns [] because the
        # files do not exist on disk yet. Uploads attach by testId, so posting
        # them after test/complete already went out is valid (the server
        # correlates by testId, not by request ordering).
        if self._role == "master" or not self._enabled or self._run_id is None:
            return
        state = getattr(item, "_m00n", None)
        if state is None:
            return
        try:
            # Guard: only ever process a given attempt's artifacts once, and
            # drop the attempt's state (page reference, collector, ...)
            # afterward so nothing lingers once this attempt is fully done -
            # each rerun attempt gets its own fresh state from _start_attempt,
            # this just prevents any stray double-processing of THIS one.
            if state.get("artifacts_collected"):
                return
            state["artifacts_collected"] = True
            status = state.get("status")
            if status != "failed":
                # Either _complete_attempt never ran for this attempt (nothing
                # to attach artifacts to) or the attempt did not fail - no
                # artifacts to collect either way.
                return
            if not playwright_layer.is_available():
                return
            try:
                output_dir = item.config.getoption("--output")
            except Exception:
                output_dir = None
            if not output_dir:
                return
            test_id = state["test_id"]
            for path in playwright_layer.find_run_artifacts(output_dir, item.nodeid):
                self._pool.submit_path(self._run_id, test_id, path)
        finally:
            try:
                item._m00n = None
            except Exception:
                pass

    @staticmethod
    def _status(report):
        outcome = report.outcome
        if outcome == "passed":
            return "passed"
        if outcome == "skipped":
            return "skipped"
        # "failed" and pytest-rerunfailures' "rerun" both mean this attempt failed.
        return "failed"

    @staticmethod
    def _error(report):
        if report.passed or report.skipped:
            return None
        text = report.longreprtext or ""
        if not text.strip():
            return None
        # message = the short crash line. NOTE: the interface prose says "first
        # line of longreprtext", but that first line is the source context (e.g.
        # "def test_fails():"), which does not carry the failure message. The
        # pinning test requires the message text itself, so we take the crash
        # summary (reprcrash) and fall back to the first non-empty line.
        message = None
        reprcrash = getattr(getattr(report, "longrepr", None), "reprcrash", None)
        crash_msg = getattr(reprcrash, "message", None)
        if crash_msg:
            message = crash_msg.splitlines()[0]
        if not message:
            non_empty = [ln for ln in text.splitlines() if ln.strip()]
            message = non_empty[0] if non_empty else text
        name = "AssertionError" if "AssertionError" in text else "Error"
        return {
            "message": strip_ansi(message),
            "stack": strip_ansi(text),
            "name": name,
        }

    def _trip_breaker(self, resp):
        if isinstance(resp, dict) and resp.get("serviceUnavailable"):
            self._service_failures += 1
            if self._service_failures >= 5:
                self._enabled = False
                _warn(f"{_PREFIX} Multiple service failures detected. "
                      f"Disabling reporter for remaining tests.")
        else:
            self._service_failures = 0

    # ---------------- run/end ----------------

    def _finish_run(self, session):
        # client.close() must always run so the worker thread gets its
        # sentinel, even if flush/post_json/wait_all above raises. Attachment
        # uploads are waited on AFTER run/end but BEFORE close - uploads may
        # legitimately finish after the run itself completed (JS onEnd parity).
        try:
            try:
                self._batcher.flush()
            except Exception:
                pass
            self._client.flush_fires(timeout=10.0)
            # Workers drain their own test/complete + steps + attachments here
            # but never send run/end: the master owns the run lifecycle and
            # aggregates every worker's reports into session.testsfailed. Under
            # xdist the master's sessionfinish fires last (after all workers
            # have reported), so its run/end lands after the final test/complete.
            if self._role != "worker" and self._run_id is not None:
                status = "failed" if session.testsfailed else "finished"
                self._client.post_json(V2 + "/run/end", {
                    "runId": self._run_id,
                    "status": status,
                    "endedAt": now_iso(),
                }, timeout=60.0)
            try:
                self._pool.wait_all(END_UPLOAD_WAIT_TIMEOUT)
            except Exception as exc:
                _warn(f"{_PREFIX} failed waiting for attachment uploads: {exc}")
        finally:
            self._client.close()
