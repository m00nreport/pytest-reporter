import re

from m00n_reporter.util import now_iso, parse_tags, strip_ansi


def test_strip_ansi_removes_color_codes():
    assert strip_ansi("\x1b[31mred\x1b[0m plain") == "red plain"


def test_strip_ansi_passes_through_plain_and_none():
    assert strip_ansi("hello") == "hello"
    assert strip_ansi(None) is None
    assert strip_ansi(42) == "42"  # coerces non-strings like the JS String()


def test_now_iso_is_utc_z():
    value = now_iso()
    assert re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d+Z$", value)


def test_parse_tags_string_and_list():
    assert parse_tags("smoke, regression ,") == ["smoke", "regression"]
    assert parse_tags(["a", " b ", "", None]) == ["a", "b"]
    assert parse_tags(None) == []
    assert parse_tags(123) == []
