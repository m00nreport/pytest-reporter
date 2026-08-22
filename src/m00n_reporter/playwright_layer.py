"""Optional Playwright instrumentation layer.

Fully inert unless the real ``playwright`` package is importable: this module
imports nothing browser-related at import time (playwright and python-slugify
are imported lazily, only when actually needed), so the reporter loads and the
49-test core suite passes in a venv WITHOUT pytest-playwright/playwright.

Iron rule: every path here is guarded. Instrumentation, screenshot capture and
artifact scanning failures degrade to a no-op (or an empty list) - never a
raised exception into user or pytest code.

Slug derivation for :func:`find_run_artifacts` mirrors pytest-playwright's own
per-test output directory. In the INSTALLED pytest-playwright 0.8.0
(``pytest_playwright/pytest_playwright.py``):

  * the ``output_path`` fixture (def output_path, ~line 218) computes
    ``os.path.join(<--output dir>, _truncate_file_name(slugify(request.node.nodeid)))``;
  * ``ArtifactsRecorder._build_artifact_test_folder`` (~line 547) then joins each
    artifact file name under that ``output_path``;
  * ``_truncate_file_name`` (~line 224) is mirrored verbatim below;
  * ``slugify`` is ``from slugify import slugify`` (python-slugify, imported at
    module top, ~line 62).

So the per-test artifact directory is
``<output_dir>/_truncate_file_name(slugify(node_id))`` and video/trace files land
directly inside it (``video.webm`` / ``video-N.webm``, ``trace.zip`` /
``trace-N.zip``).
"""
import os

from .steps import get_active_collector

_PREFIX = "[m00nreport]"

# Curated Page methods we wrap. Instance-level attribute assignment of bound
# wrappers; names the page object lacks are skipped.
_WRAPPED_METHODS = (
    "goto", "click", "dblclick", "fill", "type", "press", "check", "uncheck",
    "select_option", "hover", "drag_and_drop", "set_input_files",
    "wait_for_selector", "wait_for_url", "wait_for_load_state", "reload",
    "go_back", "go_forward", "screenshot", "evaluate",
)

_TITLE_ARG_MAX = 120  # first positional arg repr is truncated to this many chars


# ---------------- availability probe ----------------

def _import_probe():
    """Import the real Playwright sync API. Factored out so tests (and the
    pytester e2e conftest) can monkeypatch it to simulate an import failure."""
    import playwright.sync_api  # noqa: F401


def is_available():
    """True iff the real Playwright sync API imports."""
    try:
        _import_probe()
        return True
    except Exception:
        return False


# ---------------- page instrumentation ----------------

def _format_title(name, args):
    if args:
        arg_repr = repr(args[0])
        if len(arg_repr) > _TITLE_ARG_MAX:
            arg_repr = arg_repr[:_TITLE_ARG_MAX]
        return f"page.{name}({arg_repr})"
    return f"page.{name}()"


def _make_wrapper(original, name, collector):
    """Build the bound-method wrapper. Emits start_step(pw:api) before the call
    and end_step after, re-raising the original exception unchanged so control
    flow is untouched.

    The collector is resolved per call, not captured: a `page` fixture may be
    module- or session-scoped, in which case one page object is wrapped once and
    then used by every test in the module. Binding the collector at wrap time
    filed all of their steps under whichever test came first. ``collector`` is
    the fallback for a page instrumented outside a running test.

    Micro-hardening (iron rule): start_step + title formatting run inside their
    own guard. If either raises for any reason (a hostile __repr__ on an arg, a
    broken collector, ...) the wrapper falls through to calling the ORIGINAL
    method completely untouched - no step, no interference, no exception
    surfacing from our instrumentation into user code."""

    def wrapper(*args, **kwargs):
        handle = None
        target = None
        try:
            target = get_active_collector() or collector
            handle = target.start_step(_format_title(name, args), category="pw:api")
        except Exception:
            handle = None
        if handle is None:
            return original(*args, **kwargs)
        try:
            result = original(*args, **kwargs)
        except BaseException as exc:  # close the step, then propagate unchanged
            try:
                target.end_step(handle, error=exc)
            except Exception:
                pass
            raise
        try:
            target.end_step(handle, error=None)
        except Exception:
            pass
        return result

    wrapper._m00n_wrapped = True
    return wrapper


def _wrap_method(page, name, collector):
    try:
        original = getattr(page, name, None)
        if original is None or not callable(original):
            return
        if getattr(original, "_m00n_wrapped", False):
            return
        setattr(page, name, _make_wrapper(original, name, collector))
    except Exception:
        # A method that cannot be read or re-bound (slotted object, read-only
        # attribute, ...) is skipped silently - iron rule.
        pass


def instrument_page(page, collector):
    """Instance-level wrap of the curated Page methods present on ``page``.

    Each wrapped call emits ``collector.start_step(title, category='pw:api')``
    before and ``end_step(handle, error=...)`` after. Steps nest naturally when
    the user calls page methods inside ``with step(...)`` because the collector
    tracks nesting from its open-step count. Double-instrumentation is prevented
    via a ``_m00n_instrumented`` marker; all failures are swallowed.
    """
    try:
        if getattr(page, "_m00n_instrumented", False):
            return
        for name in _WRAPPED_METHODS:
            _wrap_method(page, name, collector)
        try:
            page._m00n_instrumented = True
        except Exception:
            # Marker could not be set (e.g. slotted page). Per-method
            # _m00n_wrapped guards still prevent double-wrapping.
            pass
    except Exception:
        pass


# ---------------- failure screenshot ----------------

def capture_failure_screenshot(page):
    """Return PNG bytes from ``page.screenshot()`` or None on any error."""
    try:
        data = page.screenshot()
        if isinstance(data, (bytes, bytearray)):
            return bytes(data)
        return None
    except Exception:
        return None


# ---------------- run-artifact discovery ----------------

def _truncate_file_name(file_name):
    """Verbatim mirror of pytest_playwright.pytest_playwright._truncate_file_name."""
    if len(file_name) < 256:
        return file_name
    import hashlib
    return (f"{file_name[:100]}-"
            f"{hashlib.sha256(file_name.encode()).hexdigest()[:7]}-"
            f"{file_name[-100:]}")


def _slug_dir_name(node_id):
    """Mirror pytest-playwright's per-test dir name: _truncate_file_name(slugify(node_id)).
    Returns None if slugify is unavailable or the slug is empty (best-effort)."""
    try:
        from slugify import slugify
    except Exception:
        return None
    slug = slugify(node_id)
    if not slug:
        return None
    return _truncate_file_name(slug)


def _is_artifact(entry):
    lower = entry.lower()
    if lower.endswith(".webm"):
        return True
    if entry == "trace.zip":
        return True
    # pytest-playwright names traces trace.zip for a single context and
    # trace-N.zip when a test opens multiple contexts (did_finish_test, ~line 574).
    if lower.startswith("trace-") and lower.endswith(".zip"):
        return True
    return False


def find_run_artifacts(output_dir, node_id):
    """Best-effort scan of pytest-playwright's output dir for THIS test's slug
    directory. Returns absolute-ish paths of ``*.webm`` and ``trace.zip`` /
    ``trace-N.zip`` files. Empty list on any doubt."""
    try:
        if not output_dir or not node_id:
            return []
        slug = _slug_dir_name(node_id)
        if not slug:
            return []
        test_dir = os.path.join(output_dir, slug)
        if not os.path.isdir(test_dir):
            return []
        results = []
        for entry in sorted(os.listdir(test_dir)):
            full = os.path.join(test_dir, entry)
            if os.path.isfile(full) and _is_artifact(entry):
                results.append(full)
        return results
    except Exception:
        return []
