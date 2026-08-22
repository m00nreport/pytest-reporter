"""A page that outlives the test that instrumented it.

Category 7 of the family failure-mode checklist, and the worst-behaved member of
it: this does not lose data, it invents it. A module- or session-scoped `page`
fixture is a documented Playwright pattern (it is how you avoid paying for a
browser context per test), and under it the wrappers were bound to whichever
collector happened to be active when the page was first seen. Every click in
every later test in the module was then filed under test 1 - which reads, in the
dashboard, as test 1 having performed actions it never performed, while tests 2..n
show no steps at all and look like they did nothing.
"""
from m00n_reporter import playwright_layer as pl
from m00n_reporter.steps import StepCollector, set_active_collector


class _DummyBatcher:
    def add(self, event):
        pass


def _collector(test_id):
    return StepCollector("run-1", test_id, _DummyBatcher(), realtime=False)


class FakePage:
    def __init__(self):
        self.calls = []

    def click(self, selector, **kwargs):
        self.calls.append(("click", selector))

    def goto(self, url, **kwargs):
        self.calls.append(("goto", url))


def _titles(collector):
    return [s["title"] for s in collector.finalize()]


def test_a_shared_page_files_steps_under_the_test_that_is_running():
    page = FakePage()

    # Test 1 is what instruments the page, because it is the first to use it.
    first = _collector("test-1")
    set_active_collector(first)
    pl.instrument_page(page, first)
    page.goto("https://example.test/one")
    first_steps = _titles(first)

    # Test 2 gets the SAME page object - that is the whole point of a
    # module-scoped fixture - and a collector of its own.
    second = _collector("test-2")
    set_active_collector(second)
    pl.instrument_page(page, second)  # a no-op today: already instrumented
    page.click("#submit")
    second_steps = _titles(second)

    set_active_collector(None)

    assert first_steps == ["page.goto('https://example.test/one')"], (
        f"test 1 must own only its own action, not test 2's: {first_steps}")
    assert second_steps == ["page.click('#submit')"], (
        f"test 2's click must be filed under test 2: {second_steps}")


def test_nothing_is_filed_once_the_run_moves_on():
    # Module teardown, a fixture finalizer, a background thread: page actions
    # after the last test belong to no test. Filing them under the last one is
    # the same invention in a smaller costume, and the collector it would reach
    # has already been sent.
    page = FakePage()
    last = _collector("test-1")
    set_active_collector(last)
    pl.instrument_page(page, last)
    page.goto("https://example.test")
    reported = _titles(last)          # the test ends: steps are sent
    set_active_collector(None)

    page.click("#teardown")           # the module-scoped fixture closing down

    assert reported == ["page.goto('https://example.test')"]
    assert _titles(last) == reported, "a finalized collector must not grow"
    assert page.calls[-1] == ("click", "#teardown"), "the call itself still runs"


def test_a_collector_passed_directly_still_works_with_no_active_test():
    # The other direction, and the reason the parameter stays: instrument_page
    # called outside the plugin - by a user, or by these tests - has no active
    # collector to resolve, and must still record.
    page = FakePage()
    col = _collector("test-x")
    pl.instrument_page(page, col)
    page.goto("https://example.test")

    assert _titles(col) == ["page.goto('https://example.test')"]
