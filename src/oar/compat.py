"""Python 3.6.8 compatibility helpers (OAR-29).

Runtime target is RHEL 8.10 / CPython 3.6.8. Prefer stdlib APIs; fall back
to the vendored dataclasses backport only when the interpreter is older
than 3.7. Typing constructs that land later (Protocol, builtin generics)
are normalized here so call sites stay importable on 3.6.
"""

from __future__ import print_function

import sys

try:
    from dataclasses import dataclass, field, fields, replace, is_dataclass
except ImportError:  # pragma: no cover - exercised on Python 3.6 only
    from oar._vendor.dataclasses import (  # type: ignore
        dataclass,
        field,
        fields,
        replace,
        is_dataclass,
    )

try:
    from typing import Protocol
except ImportError:  # pragma: no cover - Python < 3.8
    try:
        from typing_extensions import Protocol  # type: ignore
    except ImportError:

        class Protocol(object):  # type: ignore
            """Structural stand-in; used only as a base for type checkers."""

            pass


PY_VERSION = sys.version_info[:3]
MIN_SUPPORTED = (3, 6, 8)


def python_supported(info=None):
    """Return True when *info* meets the approved 3.6.8 floor."""
    current = info if info is not None else sys.version_info
    return current[:3] >= MIN_SUPPORTED


__all__ = [
    "Protocol",
    "PY_VERSION",
    "MIN_SUPPORTED",
    "python_supported",
    "dataclass",
    "field",
    "fields",
    "replace",
    "is_dataclass",
]
