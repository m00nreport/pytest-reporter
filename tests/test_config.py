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
