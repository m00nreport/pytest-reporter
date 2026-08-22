"""How a test's identity is built.

A titlePath is not cosmetic: the dashboard groups history by it, so two spellings
of one test are two tests with half the history each, and neither looks wrong
from the inside.
"""
import pytest

from m00n_reporter.plugin import build_title_path


class TestSeparators:
    """Windows produces backslashes and Linux produces slashes, for the same file."""

    def test_a_windows_path_is_normalised(self):
        # The same suite must identify a test the same way from a developer's
        # Windows machine and from Linux CI, or the dashboard holds two
        # autotests for it.
        assert build_title_path(r"tests\unit\test_login.py", "test_ok") == [
            "tests/unit/test_login.py",
            "test_ok",
        ]

    def test_a_posix_path_is_unchanged(self):
        assert build_title_path("tests/unit/test_login.py", "test_ok") == [
            "tests/unit/test_login.py",
            "test_ok",
        ]

    def test_a_mixed_path_is_normalised_too(self):
        # A conftest that joins with os.path.join under a POSIX-style rootdir.
        assert build_title_path(r"tests/unit\test_login.py", "test_ok")[0] == (
            "tests/unit/test_login.py"
        )


class TestDomainSplitting:
    """A class and a method are two segments. A parameter is not."""

    def test_a_class_and_method_are_separate_segments(self):
        assert build_title_path("t.py", "TestLogin.test_ok") == ["t.py", "TestLogin", "test_ok"]

    def test_a_bare_function_is_one_segment(self):
        assert build_title_path("t.py", "test_ok") == ["t.py", "test_ok"]

    @pytest.mark.parametrize(
        "domain,expected",
        [
            ("test_x[1.5]", ["test_x[1.5]"]),
            ("test_x[a.b.c]", ["test_x[a.b.c]"]),
            ("TestC.test_x[1.5]", ["TestC", "test_x[1.5]"]),
            ("test_url[https://example.com/a.html]", ["test_url[https://example.com/a.html]"]),
            ("test_v[v1.2.3-rc.1]", ["test_v[v1.2.3-rc.1]"]),
        ],
    )
    def test_a_dot_inside_parameters_does_not_split(self, domain, expected):
        # A plain domain.split(".") tears "test_x[1.5]" into "test_x[1" and
        # "5]". Floats, version strings and URLs are among the most ordinary
        # things to parametrize on.
        assert build_title_path("t.py", domain) == ["t.py"] + expected

    def test_an_unclosed_bracket_does_not_lose_the_name(self):
        # Hostile rather than realistic, but the parser must not drop text when it
        # meets one: losing the name is worse than an odd split.
        assert build_title_path("t.py", "test_x[oops")[-1] == "test_x[oops"

    def test_nested_brackets_are_respected(self):
        assert build_title_path("t.py", "test_x[a[1.5]b]") == ["t.py", "test_x[a[1.5]b]"]


class TestEmptyInput:
    def test_an_empty_domain_still_yields_the_file(self):
        assert build_title_path("t.py", "") == ["t.py"]

    def test_an_empty_file_does_not_produce_a_blank_segment(self):
        # A blank leading segment renders as an empty row in the dashboard and
        # groups every such test together.
        assert build_title_path("", "test_ok") == ["test_ok"]


class TestCollectionOnlyInvocations:
    """An invocation that reports nothing must not create a launch."""

    def test_collect_only_creates_no_run(self, pytester, mock_ingest):
        # This is what an IDE runs on every save to refresh its test tree, and
        # what a CI job runs to shard a suite. A launch per discovery pass would
        # bury the runs someone actually cares about.
        url, recorder = mock_ingest
        pytester.makepyfile("def test_ok():\n    assert True\n")

        pytester.runpytest_subprocess(
            "-p", "m00n_reporter.plugin", "--collect-only",
            f"--m00n-server-url={url}", "--m00n-api-key=m00n_test_key",
        )

        assert recorder.requests == [], f"a discovery pass created {len(recorder.requests)} requests"

    def test_setup_plan_creates_no_run(self, pytester, mock_ingest):
        # Same shape: pytest walks fixtures and reports nothing, so a run started
        # here is one that never ends.
        url, recorder = mock_ingest
        pytester.makepyfile("def test_ok():\n    assert True\n")

        pytester.runpytest_subprocess(
            "-p", "m00n_reporter.plugin", "--setup-plan",
            f"--m00n-server-url={url}", "--m00n-api-key=m00n_test_key",
        )

        assert recorder.requests == []

    def test_an_ordinary_run_still_creates_one(self, pytester, mock_ingest):
        # The other direction, and the one that matters: a guard written slightly
        # wider would stop reporting entirely.
        url, recorder = mock_ingest
        pytester.makepyfile("def test_ok():\n    assert True\n")

        pytester.runpytest_subprocess(
            "-p", "m00n_reporter.plugin",
            f"--m00n-server-url={url}", "--m00n-api-key=m00n_test_key",
        )

        assert any(r.get("path", "").endswith("/run/start") for r in recorder.requests)
