"""M00N Report reporter for pytest."""
from .attachments import attach  # noqa: F401  (public API: attach(path_or_bytes, ...))
from .steps import step  # noqa: F401  (public API: with step('...'):)

__version__ = "1.1.0"
