from m00n_reporter.config import resolve_config


class StubConfig:
    def __init__(self, options=None, ini=None):
        self._options = options or {}
        self._ini = ini or {}

    def getoption(self, name, default=None):
        return self._options.get(name, default)

    def getini(self, name):
        if name not in self._ini:
            raise ValueError(name)
        return self._ini[name]


def test_disabled_without_credentials():
    assert resolve_config(StubConfig(), {}) is None


def test_env_only_enables():
    cfg = resolve_config(StubConfig(), {
        "M00N_SERVER_URL": "http://127.0.0.1:4001",
        "M00N_API_KEY": "m00n_x",
        "M00N_TAGS": "smoke, api",
    })
    assert cfg.server_url == "http://127.0.0.1:4001"
    assert cfg.api_key == "m00n_x"
    assert cfg.tags == ["smoke", "api"]
    assert cfg.launch.startswith("Run ")
    assert cfg.realtime is True


def test_cli_beats_ini_beats_env():
    cfg = resolve_config(
        StubConfig(options={"m00n_launch": "From CLI"},
                   ini={"m00n_launch": "From ini", "m00n_server_url": "http://ini:1"}),
        {"M00N_SERVER_URL": "http://env:1", "M00N_API_KEY": "m00n_x",
         "M00N_LAUNCH": "From env"},
    )
    assert cfg.launch == "From CLI"
    assert cfg.server_url == "http://ini:1"


def test_explicit_disable_flag():
    cfg = resolve_config(
        StubConfig(options={"m00n_disable": True}),
        {"M00N_SERVER_URL": "http://x:1", "M00N_API_KEY": "m00n_x"},
    )
    assert cfg is None


def test_attributes_json_parsing():
    cfg = resolve_config(
        StubConfig(options={"m00n_attributes": '{"environment": "staging"}'}),
        {"M00N_SERVER_URL": "http://x:1", "M00N_API_KEY": "m00n_x"},
    )
    assert cfg.attributes == {"environment": "staging"}


# --- M00N_ATTRIBUTE_<NAME>, the family-wide convention -----------------------
#
# Attributes could only be set as one JSON string in M00N_ATTRIBUTES. Quoting a
# JSON object inside a CI YAML value is exactly the thing that silently arrives
# as a literal string, which made branch and committer - the two fields that make
# a launch card identifiable - the hardest ones to set. Confirmed against a live
# stack: a run with M00N_ATTRIBUTE_BRANCH set landed with attributes = {}.

def test_per_name_env_attributes_are_read():
    cfg = resolve_config(None, {
        "M00N_SERVER_URL": "http://x", "M00N_API_KEY": "m00n_k",
        "M00N_ATTRIBUTE_BRANCH": "feat/parity",
        "M00N_ATTRIBUTE_TRIGGERED_BY": "oleg",
    })
    assert cfg.attributes == {"branch": "feat/parity", "triggered_by": "oleg"}


def test_per_name_env_overlays_rather_than_replaces_the_json_form():
    # An existing M00N_ATTRIBUTES must keep working; the more specific setting wins.
    cfg = resolve_config(None, {
        "M00N_SERVER_URL": "http://x", "M00N_API_KEY": "m00n_k",
        "M00N_ATTRIBUTES": '{"environment": "staging", "branch": "from-json"}',
        "M00N_ATTRIBUTE_BRANCH": "from-env",
    })
    assert cfg.attributes == {"environment": "staging", "branch": "from-env"}


def test_unrelated_variables_are_not_swept_in():
    # The environment holds M00N_API_KEY. A prefix match written slightly wider
    # would put the project key on a launch card.
    cfg = resolve_config(None, {
        "M00N_SERVER_URL": "http://x", "M00N_API_KEY": "m00n_secret",
        "M00N_TAGS": "smoke", "PATH": "/usr/bin",
    })
    assert cfg.attributes == {}


def test_an_empty_or_unnamed_attribute_is_ignored():
    cfg = resolve_config(None, {
        "M00N_SERVER_URL": "http://x", "M00N_API_KEY": "m00n_k",
        "M00N_ATTRIBUTE_BRANCH": "",
        "M00N_ATTRIBUTE_": "orphan",
    })
    assert cfg.attributes == {}
