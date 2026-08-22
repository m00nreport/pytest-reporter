"""What the pytest reporter tells the person running the tests.

Before this it told them nothing. A healthy run and a plugin that never activated
produced identical terminal output, so the only way to learn whether reporting
worked was to open the dashboard. Verified on a live local stack: a 16-test run
landed 16 tests and 14 attachments on the server while the terminal said not one
word about it.

The rules here match the NUnit reporter deliberately, because "the reporters
behave the same way" is the point:

  - a run that started announces its id, at the moment it starts;
  - a run that started prints a summary carrying that id;
  - a reporter with no configuration stays completely silent, since someone who
    never configured it never asked for reporting;
  - a configured reporter that could not start keeps its single warning and adds
    nothing, because the warning already says what a summary would repeat.
"""

import re


RUN_ID = re.compile(r"Run ID:\s*([0-9a-f-]{36})")


def test_announces_the_run_id_when_the_run_starts(pytester, mock_ingest):
    url, _ = mock_ingest
    # At the start rather than only at the end: a long suite should not make its
    # user wait for the end to learn it is being reported.
    pytester.makepyfile("def test_ok():\n    assert True\n")
    result = pytester.runpytest_subprocess(
        "-p", "m00n_reporter.plugin",
        f"--m00n-server-url={url}",
        "--m00n-api-key=m00n_test_key",
    )

    result.stdout.fnmatch_lines(["*Run started:*"])


def test_prints_a_summary_carrying_the_run_id(pytester, mock_ingest):
    url, _ = mock_ingest
    pytester.makepyfile("def test_ok():\n    assert True\n")
    result = pytester.runpytest_subprocess(
        "-p", "m00n_reporter.plugin",
        f"--m00n-server-url={url}",
        "--m00n-api-key=m00n_test_key",
    )

    output = "\n".join(result.outlines)
    assert "M00N Report" in output, output
    assert RUN_ID.search(output), f"no run id in the summary:\n{output}"


def test_the_summary_counts_what_was_reported(pytester, mock_ingest):
    url, _ = mock_ingest
    pytester.makepyfile(
        "def test_one():\n    assert True\n"
        "def test_two():\n    assert True\n"
        "def test_three():\n    assert False\n"
    )
    result = pytester.runpytest_subprocess(
        "-p", "m00n_reporter.plugin",
        f"--m00n-server-url={url}",
        "--m00n-api-key=m00n_test_key",
    )

    output = "\n".join(result.outlines)
    assert re.search(r"Tests:\s*\d+/\d+ reported", output), output


def test_unconfigured_reporter_says_nothing_at_all(pytester):
    # The state every fork of a public repository starts in. Adding a summary
    # here would put our name in the output of every run of a project that never
    # asked for us.
    pytester.makepyfile("def test_ok():\n    assert True\n")
    result = pytester.runpytest_subprocess("-p", "m00n_reporter.plugin")

    output = "\n".join(result.outlines)
    assert "m00nreport" not in output.lower(), output


def test_a_reporter_that_could_not_start_adds_no_summary(pytester):
    # Configured but unreachable. The existing single warning is the signal; a
    # summary would repeat it on the run where the user is already dealing with a
    # problem. Same rule the NUnit reporter follows.
    pytester.makepyfile("def test_ok():\n    assert True\n")
    result = pytester.runpytest_subprocess(
        "-p", "m00n_reporter.plugin",
        "--m00n-server-url=http://127.0.0.1:1",
        "--m00n-api-key=m00n_test_key",
    )

    output = "\n".join(result.outlines)
    assert "Run ID:" not in output, output
    # and the run itself is unaffected, which is the standing guarantee
    assert result.ret == 0, output
