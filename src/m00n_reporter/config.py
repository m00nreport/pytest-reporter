"""Option resolution: CLI > ini > env > default."""
import json
import time
from dataclasses import dataclass, field

from .util import parse_tags


@dataclass
class ReporterConfig:
    server_url: str
    api_key: str
    launch: str
    tags: list = field(default_factory=list)
    attributes: dict = field(default_factory=dict)
    realtime: bool = True
    debug: bool = False


def _get(pytest_config, opt_name, ini_name, env, env_name):
    value = None
    if pytest_config is not None:
        try:
            value = pytest_config.getoption(opt_name, default=None)
        except (ValueError, KeyError):
            value = None
        if value in (None, "", False):
            try:
                ini = pytest_config.getini(ini_name)
                value = ini if ini not in (None, "") else None
            except (ValueError, KeyError):
                value = None
    if value in (None, "", False):
        value = env.get(env_name) or None
    return value


def resolve_config(pytest_config, env):
    if pytest_config is not None:
        try:
            if pytest_config.getoption("m00n_disable", default=False):
                return None
        except (ValueError, KeyError):
            pass
    server_url = _get(pytest_config, "m00n_server_url", "m00n_server_url", env, "M00N_SERVER_URL")
    api_key = _get(pytest_config, "m00n_api_key", "m00n_api_key", env, "M00N_API_KEY")
    if not server_url or not api_key:
        return None

    launch = _get(pytest_config, "m00n_launch", "m00n_launch", env, "M00N_LAUNCH") \
        or "Run " + time.strftime("%x")
    tags = parse_tags(_get(pytest_config, "m00n_tags", "m00n_tags", env, "M00N_TAGS"))
    raw_attrs = _get(pytest_config, "m00n_attributes", "m00n_attributes", env, "M00N_ATTRIBUTES")
    attributes = {}
    if isinstance(raw_attrs, dict):
        attributes = raw_attrs
    elif isinstance(raw_attrs, str) and raw_attrs.strip():
        try:
            parsed = json.loads(raw_attrs)
            if isinstance(parsed, dict):
                attributes = parsed
        except ValueError:
            pass  # malformed attributes never crash the run
    debug = str(_get(pytest_config, "m00n_debug", "m00n_debug", env, "M00N_DEBUG") or "") \
        .lower() in ("1", "true", "yes")
    return ReporterConfig(server_url=server_url, api_key=api_key, launch=launch,
                          tags=tags, attributes=attributes, debug=debug)
