"""pytest plugin wiring. Iron rule: never fail the test run - every hook body
is guarded.

The health probe prefers /api/ingest/health, validates the JSON body, and is
advisory: it never disables the reporter when run/start itself succeeded.
Fire-and-forget calls retry transient 5xx on the client worker thread.

test/start stays fire-and-forget so it does not block the test body, but
_post_result waits on its completion event before posting test/complete
synchronously, so the two cannot land at the server out of order while
test/start's retries are in flight."""
import http.client
import json
import os
import re
import ssl
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, wait
from urllib.parse import urlsplit

import pytest

from .attachments import (AttachmentPool, END_UPLOAD_WAIT_TIMEOUT,
                          set_active_attachment_context)
from . import playwright_layer
from .ci import detect_ci_attributes
from .client import MAX_WAIT, HttpClient
from .config import resolve_config
from .journal import Journal, create_folder, remove_folder, unsent_results
from .steps import StepBatcher, StepCollector, set_active_collector
from .util import ms_since, now_iso, strip_ansi

V2 = "/api/ingest/v2"
_PREFIX = "[m00nreport]"
_HEALTH_PATHS = ("/api/ingest/health", "/healthz")
_PROBE_TIMEOUT = 2.0

# This module is a plugin object in its own right (it carries pytest_addoption /
# pytest_configure), loaded either via the "m00nreport" pytest11 entry point or
# explicitly via `-p m00n_reporter.plugin`. Both at once would register one
# module object under two names, which pluggy rejects with "Plugin already
# registered under a different name". _PLUGIN_ALIASES + pytest_plugin_registered
# below block the losing alias so the two load paths coexist.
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

    The dashboard groups history by this path, so two spellings of one test are
    two autotests carrying half the history each.

    The file separator is normalised because pytest reports the platform's own -
    "tests\unit\test_login.py" on Windows, "tests/unit/test_login.py" in CI - and
    the same suite must identify a test the same way in both places.

    The domain is split on dots OUTSIDE brackets only, so a version string, a URL
    or a float in a parameter id stays inside its own segment.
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


def title_path_from_nodeid(nodeid):
    """The same segments build_title_path gives, when only the node id is known."""
    rel_file, _, rest = nodeid.partition("::")
    rest = re.sub(r"@[^\[\]]*$", "", rest)  # the group --dist loadgroup appends
    # From the first "[" on it is the parameter id, which may hold "::" itself.
    names, bracket, params = rest.partition("[")
    return build_title_path(rel_file, names.replace("::", ".") + bracket + params)


def _warn(message):
    """Emit a single '[m00nreport] ...' notice without ever raising."""
    try:
        print(message, file=sys.stderr)
    except Exception:
        pass


def pytest_plugin_registered(plugin, manager):
    # Whatever name this module was registered under wins; block the other known
    # alias so the second loader is skipped instead of raising.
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


def _subtest_name(report):
    """How pytest prints it: "[message] (i=1)". Empty when it has neither."""
    context = getattr(report, "context", None)
    message = getattr(context, "msg", None)
    params = getattr(context, "kwargs", None) or {}
    parts = [f"[{message}]"] if message is not None else []
    if params:
        parts.append("(" + ", ".join(f"{k}={v}" for k, v in params.items()) + ")")
    return " ".join(parts)


def _merge_subtest_errors(failed_subtests, own_error):
    """One error for a test, out of its failed subtests and its own failure."""
    if not failed_subtests:
        return own_error
    sections = []
    for sub in failed_subtests:
        stack = (sub["error"] or {}).get("stack") or ""
        sections.append(f"Subtest {sub['name']}".rstrip() + f"\n{stack}")
    if own_error:
        return {**own_error, "stack": "\n\n".join([own_error["stack"], *sections])}
    first = failed_subtests[0]
    reason = " ".join(filter(None, [first["name"], (first["error"] or {}).get("message")]))
    count = len(failed_subtests)
    return {
        "message": f"Subtest failed: {reason}" if count == 1
        else f"{count} subtests failed, first: {reason}",
        "stack": "\n\n".join(sections),
        "name": (first["error"] or {}).get("name") or "Error",
    }


def _collection_error(report):
    """The exception as the message. The first line of pytest's own text only
    names the file, with a path that differs between machines."""
    text = strip_ansi(report.longreprtext or "")
    # "E   ValueError: ..." opens the text of an exception, which may have more
    # lines. Of several raised from each other the last one is what stopped it.
    blocks = re.findall(r"(?:^E .*\n?)+", text, re.MULTILINE)
    raised = re.search(r"^E {3}(\S.*)", blocks[-1], re.MULTILINE) if blocks else None
    message = raised.group(1) if raised else (text.strip() or "Collection failed").splitlines()[0]
    name = re.match(r"[\w.]+(?=:|$)", message)
    return {"message": message, "stack": text, "name": name.group(0) if name else "Error"}


def _run_status(session, crashed=False):
    """The verdict of pytest's exit code, which can be a no without a failed test."""
    code = getattr(session, "exitstatus", pytest.ExitCode.OK)
    if session.testsfailed or (crashed and code == pytest.ExitCode.OK):
        return "failed"
    if code == pytest.ExitCode.INTERRUPTED:
        return "interrupted"
    fine = (pytest.ExitCode.OK, pytest.ExitCode.NO_TESTS_COLLECTED)
    return "finished" if code in fine else "failed"


def _detect_xdist_role(config):
    """Classify this process for pytest-xdist coordination.

    Returns (role, shared_run_id):
      - "worker": a distributed worker. xdist populates config.workerinput on
        workers only; the master seeds our run id there via
        pytest_configure_node, so we read it back here (may be None if the
        master failed to start a run - the worker then stays inert).
      - "master": the xdist controller (--dist != "no", not a worker). It owns
        run/start and run/end; workers report the tests.
      - "standalone": a plain, non-xdist run, owning the whole run lifecycle by
        itself.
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
        workerinput = getattr(config, "workerinput", {})
        journal = Journal(workerinput.get("m00n_state_dir"), workerinput.get("workerid"))
        config.pluginmanager.register(
            M00nReporter(cfg, role=role, shared_run_id=shared_run_id, journal=journal),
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
        every test, closes the run at sessionfinish.
      - "master" (xdist controller): starts the run ONCE at pytest_configure_node
        (the master never collects items, so `total` is omitted) and shares the
        run id with every worker via node.workerinput. It runs no per-test hooks
        (workers execute the tests) but owns run/end at sessionfinish, whose
        status comes from the controller-aggregated session.testsfailed.
      - "worker": inherits the master's run id from config.workerinput, skips the
        health probe + run/start entirely, reports its slice of tests, and at
        sessionfinish flushes/drains but never sends run/end (the master owns it).
    """

    def __init__(self, cfg, role="standalone", shared_run_id=None, journal=None):
        self._cfg = cfg
        self._client = HttpClient(cfg.server_url, cfg.api_key, debug=cfg.debug)
        self._batcher = StepBatcher(self._client)
        self._pool = AttachmentPool(self._client)
        # What the summary reports: attempts this process sent, not what the
        # server holds. The two differ while uploads are in flight, and only the
        # first is observable from here.
        self._started_tests = 0
        self._reported_tests = 0
        self._role = role
        self._run_id = None
        self._enabled = True
        self._probe_ok = False
        self._service_failures = 0
        self._breaker_lock = threading.Lock()
        self._run_started = False  # master guard: start the run at most once
        self._journal = journal or Journal()
        self._state_dir = None  # the master's: the folder of all the journals
        self._open_attempt = None  # started here and not completed yet
        self._unnamed_subtest = None  # (attempt, failed subtest) waiting for a name
        self._collection_errors = {}  # node id -> error, for a run not started yet
        self._background_pool = None  # sends results, several at a time
        self._background_sent = []
        self._undelivered = set()  # test ids of results that wait to be sent
        self._crashed = set()  # test ids the master has reported as a crash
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
        # Never on an invocation that reports nothing. --collect-only is what an
        # IDE runs on every save and what a CI job runs to shard a suite;
        # --setup-only and --setup-plan walk fixtures and stop. A run started on
        # any of them is a launch with zero tests that never ends.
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
            if self._run_id is not None:
                for nodeid in self._collection_errors:
                    self._report_collection_error(nodeid)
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
                if self._state_dir is None:
                    self._state_dir = create_folder()
                node.workerinput["m00n_state_dir"] = self._state_dir
        except Exception as exc:
            self._enabled = False
            _warn(f"{_PREFIX} failed to start run: {exc}. Reporter disabled.")

    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodedown(self, node, error):
        # The workers run the tests, so the counters live there while the master
        # prints the only summary the user sees. workeroutput is xdist's channel
        # for exactly this and arrives here, before the terminal summary. A
        # worker that died published nothing, so its counts come from the last
        # attempt it wrote down.
        if self._role != "master":
            return
        try:
            output = getattr(node, "workeroutput", None)
            if not output:
                journal = self._journal_of(node)
                output = journal.read()
                if output:
                    # Here and not in handlecrashitem: xdist may give the test
                    # to another worker before it calls that one.
                    journal.mark_crashed(output["nodeid"], output["start"]["retry"] + 1)
            self._started_tests += int(output.get("m00n_started", 0) or 0)
            self._reported_tests += int(output.get("m00n_reported", 0) or 0)
        except (AttributeError, KeyError, TypeError, ValueError):
            pass

    def _journal_of(self, node):
        return Journal(self._state_dir, node.gateway.id)

    @pytest.hookimpl(optionalhook=True)
    def pytest_handlecrashitem(self, crashitem, report):
        # A firstresult hook: returning anything would stop rerunfailures from
        # scheduling the test again.
        if self._role != "master":
            return
        try:
            self._report_crash(crashitem, report)
        except Exception as exc:
            _warn(f"{_PREFIX} failed to record a crashed test: {exc}")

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
        try:
            return (yield)
        finally:
            state = getattr(item, "_m00n", None)
            if state is not None:
                state["body_done"] = True

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_makereport(self, item, call):
        # `result` is the real TestReport, or the yield raises directly if a
        # wrapped hookimpl raised - a foreign failure, which propagates
        # untouched. Setup and call reports go to _complete_attempt (status,
        # steps and the failure screenshot, all decided while the page is still
        # live); the teardown report goes to _correct_after_teardown and to
        # _collect_teardown_artifacts, the earliest point at which pytest-playwright has written video/trace.
        result = yield
        try:
            state = getattr(item, "_m00n", None)
            if result.when == "teardown":
                if state is not None:
                    self._correct_after_teardown(state, result)
                self._collect_teardown_artifacts(item)
                if state is not None:
                    self._note(state, finished=True)
            elif state and result.when == "call" and (
                    state["completed"] or not state["body_done"]):
                # Not the test's own report but one of a subtest, which pytest
                # makes with the same item: in the body, in setup or in teardown.
                if result.failed:
                    subtest = {"name": "", "error": self._error(result)}
                    state["failed_subtests"].append(subtest)
                    self._unnamed_subtest = (state, subtest)
            else:
                self._complete_attempt(item, result)
        except Exception as exc:
            _warn(f"{_PREFIX} failed to record test result: {exc}")
        return result

    def pytest_collectreport(self, report):
        # A file that does not load. Every worker finds it, the master is told.
        if self._role == "worker" or not report.failed \
                or report.nodeid in self._collection_errors:
            return
        try:
            self._collection_errors[report.nodeid] = _collection_error(report)
            if self._run_id is not None:
                self._report_collection_error(report.nodeid)
        except Exception as exc:
            _warn(f"{_PREFIX} failed to record a collection error: {exc}")

    def pytest_runtest_logreport(self, report):
        # A subtest gets its name only after makereport, so it is added here.
        if self._unnamed_subtest is None:
            return
        try:
            state, subtest = self._unnamed_subtest
            self._unnamed_subtest = None
            subtest["name"] = _subtest_name(report)
            self._note(state)
        except Exception as exc:
            _warn(f"{_PREFIX} failed to name a subtest: {exc}")

    def pytest_terminal_summary(self, terminalreporter, exitstatus, config):
        """The end-of-run report, in pytest's own summary area.

        Printed only when a run actually started, matching the NUnit reporter.
        An unconfigured reporter stays completely silent, since someone who
        never configured it never asked for reporting; a configured reporter
        that could not start keeps its single warning, which already says what a
        summary would repeat.

        Workers say nothing: under xdist they share the master's run, and one
        summary per worker would be n copies of the same three lines.
        """
        if self._run_id is None or self._role == "worker":
            return
        try:
            reported = self._reported_tests - len(self._undelivered)
            started = max(self._started_tests, reported)
            # By node id: pytest lists a failed subtest and its test separately.
            failed = len({report.nodeid for k in ("failed", "error")
                          for report in terminalreporter.stats.get(k, ())})
            terminalreporter.write_sep("-", "M00N Report")
            terminalreporter.write_line(f"  Run ID:    {self._run_id}")
            if started:
                terminalreporter.write_line(f"  Tests:     {reported}/{started} reported")
            if failed:
                terminalreporter.write_line(f"  Failed:    {failed}")
        except Exception as exc:
            # A summary that raises would be worse than no summary.
            _warn(f"{_PREFIX} could not print the run summary: {exc}")

    def pytest_unconfigure(self):
        # Not in sessionfinish, which pytest skips when the start is aborted.
        remove_folder(self._state_dir)

    @pytest.hookimpl(wrapper=True, trylast=True)
    def pytest_sessionfinish(self, session):
        # A wrapper comes after the plugins that set the exit code, and also when
        # pytest's own teardown of the session raises here.
        try:
            result = yield
        except BaseException:
            self._end_session(session, crashed=True)
            raise
        self._end_session(session)
        return result

    def _end_session(self, session, crashed=False):
        try:
            self._complete_stopped_attempt()
        except Exception as exc:
            _warn(f"{_PREFIX} failed to record a stopped test: {exc}")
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
            self._finish_run(session, crashed)
        except Exception as exc:
            _warn(f"{_PREFIX} failed to finalize run: {exc}")

    # ---------------- run/start + health probe ----------------

    def _start_run(self, total=None):
        # The probe is advisory: it never disables the reporter when run/start
        # itself succeeds, and only selects the warning wording when it fails.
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
            # Announced the moment it becomes true, not at the end: without this
            # line a healthy run and a plugin that never activated look
            # identical in the terminal.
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
        # pytest-rerunfailures sets execution_count (1-based) per attempt, but
        # does not know every attempt that came before a crash.
        retry = max(getattr(item, "execution_count", 1) - 1,
                    getattr(item, "_m00n_retry", -1) + 1,
                    self._journal.next_retry(item.nodeid))
        item._m00n_retry = retry
        rel_file, _lineno, domain = item.location
        title_path = build_title_path(rel_file, domain)
        started_at = now_iso()
        collector = StepCollector(self._run_id, test_id, self._batcher,
                                  realtime=self._cfg.realtime)
        set_active_collector(collector)
        set_active_attachment_context(self._pool, self._run_id, test_id,
                                      self._cfg.debug)
        start = {
            "runId": self._run_id,
            "testId": test_id,
            "titlePath": title_path,
            "filePath": rel_file,
            "retry": retry,
            "startedAt": started_at,
        }
        item._m00n = self._open_attempt = {
            "nodeid": item.nodeid,
            "test_id": test_id,
            "start": start,
            "annotations": self._annotations(item),
            "collector": collector,
            "failed_subtests": [],
            "body_done": False,
            "completed": False,
            "sent": None,  # what test/complete said, to correct it after teardown
        }
        self._started_tests += 1
        self._note(item._m00n)
        item._m00n["start_event"] = self._client.fire(V2 + "/test/start", start)

    def _note(self, state, finished=False):
        self._journal.write({
            "nodeid": state["nodeid"],
            "start": state["start"],
            "annotations": state["annotations"],
            "failed_subtests": state["failed_subtests"],
            "finished": finished,
            "m00n_started": self._started_tests,
            "m00n_reported": self._reported_tests,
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
        # skipped or failed (the test never reached its body). A failure in a
        # fixture finalizer comes later, see _correct_after_teardown.
        finishes = report.when == "call" or (
            report.when == "setup" and (report.skipped or report.failed))
        if not finishes:
            return

        steps = state["collector"].finalize()
        set_active_collector(None)
        set_active_attachment_context(None, None, None)
        failed_subtests = state["failed_subtests"]
        # pytest itself fails such a test only while printing it, later than this.
        status = "failed" if failed_subtests else self._status(report)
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
        self._post_result(state, status, int(report.duration * 1000),
                          self._error(report), steps)

    def _post_result(self, state, status, duration, error, steps):
        # test/start is fired asynchronously so it does not block the test body.
        # Wait for it here before posting test/complete synchronously, or the
        # two can reach the server out of order while its retries are in flight.
        # Bounded, and reporting continues on timeout: the run is never blocked
        # indefinitely.
        start_event = state.get("start_event")
        if start_event is not None:
            start_event.wait(timeout=30.0)
        body = self._result(state, status, duration, error, steps)
        if not state["completed"]:
            self._reported_tests += 1
        state["completed"] = True
        state["sent"] = (status, duration, error, steps, len(state["failed_subtests"]))
        self._open_attempt = None
        earlier = state.get("in_background")
        if earlier is None or earlier.done():
            resp = self._client.post_json(V2 + "/test/complete", body, timeout=60.0, patient=False)
            if not resp.get("paused"):
                self._trip_breaker(resp)
                return
        # The server takes nothing for now. The test does not wait for it: its
        # own time limit, pytest-timeout's for one, would count the wait.
        state["in_background"] = self._send_later(
            body, after=earlier, kept=self._journal.keep_unsent(body))

    def _send_later(self, body, after=None, start=None, kept=None):
        if self._background_pool is None:
            self._background_pool = ThreadPoolExecutor(8, thread_name_prefix="m00nreport-send")
        self._undelivered.add(body["testId"])
        future = self._background_pool.submit(self._deliver, body, after, start, kept)
        self._background_sent.append(future)
        return future

    def _deliver(self, body, after, start, kept):
        if after is not None:
            wait([after])  # the server keeps the last result it gets for a test
        if start is not None and self._enabled:
            self._trip_breaker(self._client.post_json(V2 + "/test/start", start, timeout=60.0))
        if not self._enabled:
            return
        resp = self._client.post_json(V2 + "/test/complete", body, timeout=60.0)
        self._trip_breaker(resp)
        if not resp.get("error"):
            self._undelivered.discard(body["testId"])
            self._journal.forget_unsent(kept)

    def _send_unsent_of_workers(self):
        # A worker that was killed, or that ran out of time, leaves them behind.
        last = {}
        for body in unsent_results(self._state_dir):
            test_id = body.get("testId")
            if test_id and test_id not in self._crashed:
                last[test_id] = self._send_later(body, after=last.get(test_id))

    def _correct_after_teardown(self, state, report):
        # The result went out with the body, while the page was still open. The
        # server keeps the last one it gets for a test.
        if not self._enabled or state["sent"] is None:
            return
        _status, duration, error, steps, subtests = state["sent"]
        if not report.failed and len(state["failed_subtests"]) == subtests:
            return
        teardown = self._error(report)
        if error and teardown:
            error = {**error, "stack": f"{error['stack']}\n\nTeardown\n{teardown['stack']}"}
        state["status"] = "failed"
        self._post_result(state, "failed", duration, error or teardown, steps)

    def _report_collection_error(self, nodeid):
        start = {
            "runId": self._run_id,
            "testId": str(uuid.uuid4()),
            "titlePath": title_path_from_nodeid(nodeid) + ["Collection failed"],
            "filePath": nodeid.partition("::")[0],
            "retry": 0,
            "startedAt": now_iso(),
        }
        self._started_tests += 1
        self._reported_tests += 1
        result = self._result({"start": start, "annotations": {}, "failed_subtests": []},
                              "failed", 0, self._collection_errors[nodeid], [])
        # One broken import can stop hundreds of files.
        self._send_later(result, start=start)

    @staticmethod
    def _result(attempt, status, duration, error, steps):
        return {
            **attempt["start"],
            "annotations": attempt["annotations"],
            "endedAt": now_iso(),
            "status": status,
            "duration": duration,
            "error": _merge_subtest_errors(attempt["failed_subtests"], error),
            "steps": steps,
            "attachments": [],
        }

    def _complete_stopped_attempt(self):
        # pytest.exit() and Ctrl-C leave the body without a report, and a failed
        # subtest would go unreported with it.
        state = self._open_attempt
        if not self._enabled or not state:
            return
        failed = bool(state["failed_subtests"])
        reason = "The run was stopped during this test."
        self._post_result(
            state, "failed" if failed else "interrupted",
            ms_since(state["start"]["startedAt"]),
            None if failed else {"message": reason, "stack": reason, "name": "Interrupted"},
            state["collector"].finalize())

    def _report_crash(self, nodeid, report):
        if not self._enabled or self._run_id is None:
            return
        journal = self._journal_of(report.node)
        attempt = journal.read()
        if attempt.get("nodeid") != nodeid:
            # Not noted down: a new id, which the title path still groups with
            # whatever the worker had sent.
            title_path = title_path_from_nodeid(nodeid)
            self._started_tests += 1
            attempt = {"annotations": {}, "failed_subtests": [], "start": {
                "runId": self._run_id,
                "testId": str(uuid.uuid4()),
                "titlePath": title_path,
                "filePath": title_path[0],
                "retry": journal.next_retry(nodeid),
                "startedAt": now_iso(),
            }}
            journal.mark_crashed(nodeid, attempt["start"]["retry"] + 1)
        if not attempt.get("finished"):
            self._reported_tests += 1
        # Not _error(): on the master a report prints the worker's name first.
        reason = strip_ansi(str(report.longrepr))
        # Not from here: xdist hands out tests from this same thread.
        self._crashed.add(attempt["start"]["testId"])
        self._send_later(self._result(
            attempt, "failed", ms_since(attempt["start"]["startedAt"]),
            {"message": reason, "stack": reason, "name": "Error"}, []))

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
        # during the page/context fixture TEARDOWN, which runs strictly after
        # the call-phase report. find_run_artifacts() is therefore only
        # meaningful here: called any earlier it returns [], because the files
        # are not on disk yet. Uploads attach by testId, so sending them after
        # test/complete is valid - the server correlates by id, not by ordering.
        if self._role == "master" or not self._enabled or self._run_id is None:
            return
        state = getattr(item, "_m00n", None)
        if state is None:
            return
        try:
            # Process a given attempt's artifacts once, then drop its state
            # (page reference, collector) so nothing lingers. Each rerun attempt
            # gets fresh state from _start_attempt.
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
        # The first line of longreprtext is the source context ("def
        # test_fails():"), not the failure message, so the message comes from
        # the crash summary (reprcrash) with the first non-empty line as
        # fallback.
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
        if not (isinstance(resp, dict) and resp.get("serviceUnavailable")):
            self._service_failures = 0
            return
        with self._breaker_lock:
            self._service_failures += 1
            tripped = self._service_failures == 5
        if tripped:
            self._enabled = False
            self._client.pause.release()
            _warn(f"{_PREFIX} Multiple service failures detected. "
                  f"Disabling reporter for remaining tests.")

    # ---------------- run/end ----------------

    def _finish_background(self, ends_at):
        if self._background_pool is None:
            return
        if self._client.pause.active():
            _warn(f"{_PREFIX} The server takes no more requests this minute. "
                  "Waiting to send the rest of the results.")
        try:
            self._client.pause.wait_futures(self._background_sent, 60.0, ends_at)
        finally:
            self._background_pool.shutdown(wait=False, cancel_futures=True)
            if self._undelivered:
                _warn(f"{_PREFIX} {len(self._undelivered)} result(s) did not reach the server.")

    def _finish_run(self, session, crashed=False):
        # client.close() must always run so the worker thread gets its
        # sentinel, even if flush/post_json/wait_all above raises. Attachment
        # uploads are waited on AFTER run/end but BEFORE close - uploads may
        # legitimately finish after the run itself completed (JS onEnd parity).
        ends_at = time.monotonic() + MAX_WAIT
        interrupted = None
        try:
            try:
                self._batcher.flush()
            except Exception:
                pass
            try:
                self._send_unsent_of_workers()
                self._finish_background(ends_at)
                self._client.flush_fires(timeout=10.0)
            except KeyboardInterrupt as exc:
                # Nobody waits any longer, but the launch is still closed.
                interrupted = exc
                self._client.pause.release()
            # Workers drain their own test/complete + steps + attachments here
            # but never send run/end: the master owns the run lifecycle and
            # aggregates every worker's reports into session.testsfailed. Under
            # xdist the master's sessionfinish fires last (after all workers
            # have reported), so its run/end lands after the final test/complete.
            if self._role != "worker" and self._run_id is not None:
                status = _run_status(session, crashed)
                resp = self._client.post_json(V2 + "/run/end", {
                    "runId": self._run_id,
                    "status": status,
                    "endedAt": now_iso(),
                }, timeout=60.0, patient=interrupted is None)
                if resp.get("error"):
                    _warn(f"{_PREFIX} The launch could not be closed: {resp['error']}")
            if interrupted is not None:
                raise interrupted
            try:
                self._pool.wait_all(END_UPLOAD_WAIT_TIMEOUT, ends_at)
            except Exception as exc:
                _warn(f"{_PREFIX} failed waiting for attachment uploads: {exc}")
        finally:
            self._client.close()
