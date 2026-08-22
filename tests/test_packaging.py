"""What the distribution promises, checked against what the code needs.

A dependency floor is a promise, and a wrong one is not a documentation problem:
pip resolves it, and the result is an environment where this plugin raises at
import. A pytest plugin that raises at import kills every pytest invocation in
that environment, including suites that have nothing to do with reporting - so
our packaging mistake becomes their broken CI, and nothing in the traceback
suggests they should look at us.
"""
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[1]
PYPROJECT = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
SOURCES = list((ROOT / "src" / "m00n_reporter").glob("*.py"))


def _declared(name):
    match = re.search(r"^dependencies\s*=\s*\[(.*?)\]", PYPROJECT, re.S | re.M)
    assert match, "dependencies not found in pyproject.toml"
    for entry in re.findall(r'"([^"]+)"', match.group(1)):
        if entry.split(">")[0].split("=")[0].strip() == name:
            return entry
    return None


def test_pluggy_is_declared_when_the_new_hookimpl_api_is_used():
    # @pytest.hookimpl(wrapper=True) is pluggy 1.2 API. pytest 7 permits
    # pluggy>=0.12, so declaring only pytest lets a resolver produce a
    # combination this code cannot import.
    uses_wrapper = any("wrapper=True" in path.read_text(encoding="utf-8") for path in SOURCES)
    if not uses_wrapper:
        return  # the requirement is gone; nothing to declare

    declared = _declared("pluggy")
    assert declared, "wrapper=True needs pluggy>=1.2 declared as a dependency"
    floor = re.search(r">=\s*(\d+)\.(\d+)", declared)
    assert floor, f"pluggy needs a lower bound, got {declared!r}"
    major, minor = int(floor.group(1)), int(floor.group(2))
    assert (major, minor) >= (1, 2), f"pluggy floor {major}.{minor} is below the 1.2 that wrapper=True needs"


def test_the_version_in_code_matches_the_distribution():
    # A __version__ that lags the distribution shows up in every launch's
    # metadata and in bug reports, and sends whoever reads it to the wrong tag.
    from m00n_reporter import __version__

    declared = re.search(r'^version\s*=\s*"([^"]+)"', PYPROJECT, re.M)
    assert declared, "version not found in pyproject.toml"
    assert __version__ == declared.group(1), (
        f"__version__ is {__version__} on a {declared.group(1)} distribution"
    )
