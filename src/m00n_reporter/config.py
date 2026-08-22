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


_ATTRIBUTE_ENV_PREFIX = "M00N_ATTRIBUTE_"


def _attributes_from_env(env):
    """Read M00N_ATTRIBUTE_<NAME> variables into individual attributes.

    M00N_ATTRIBUTES already accepted the whole set as one JSON string, which is
    awkward in a CI job: quoting a JSON object inside a YAML value is exactly the
    kind of thing that silently ends up as a literal string, and it makes the one
    field a job most wants to set - the branch - the hardest to set.

    Per-name variables are the convention the JUnit reporter uses and the one the
    family is standardising on, so the same M00N_ATTRIBUTE_BRANCH works whichever
    reporter a project happens to run. Both channels stay: this overlays the JSON
    one rather than replacing it, so an existing M00N_ATTRIBUTES keeps working and
    the more specific setting wins.

    M00N_ATTRIBUTE_TRIGGERED_BY becomes the attribute triggered_by: the variable
    half is upper snake by convention, the attribute half is what appears on the
    launch card.
    """
    found = {}
    try:
        items = env.items()
    except AttributeError:
        return found
    for key, value in items:
        if not key.startswith(_ATTRIBUTE_ENV_PREFIX):
            continue
        name = key[len(_ATTRIBUTE_ENV_PREFIX):].lower()
        if name and value:
            found[name] = value
    return found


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
    attributes = {**attributes, **_attributes_from_env(env)}
    debug = str(_get(pytest_config, "m00n_debug", "m00n_debug", env, "M00N_DEBUG") or "") \
        .lower() in ("1", "true", "yes")
    return ReporterConfig(server_url=server_url, api_key=api_key, launch=launch,
                          tags=tags, attributes=attributes, debug=debug)
