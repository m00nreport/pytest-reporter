"""Pure helpers shared by the reporter. No I/O, no pytest imports."""
import re
from datetime import datetime, timezone

# Same pattern the JS reporter strips (index.mjs L76): SGR color/style codes.
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def strip_ansi(text):
    if text is None:
        return None
    return _ANSI_RE.sub("", str(text))


def now_iso():
    # ISO 8601 UTC with Z suffix, e.g. 2026-07-17T21:00:00.123456Z
    # timespec="microseconds" keeps the fractional part even when microsecond == 0.
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def ms_since(iso):
    """Milliseconds from a now_iso() value until now; 0 for anything else."""
    try:
        then = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        return max(0, int((datetime.now(timezone.utc) - then).total_seconds() * 1000))
    except (AttributeError, TypeError, ValueError):
        return 0


def parse_tags(value):
    # Parity with JS parseTags: list -> trimmed non-empty strings;
    # string -> comma-split trimmed non-empty; anything else -> [].
    if isinstance(value, (list, tuple)):
        out = []
        for item in value:
            if isinstance(item, str) and item.strip():
                out.append(item.strip())
        return out
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    return []
