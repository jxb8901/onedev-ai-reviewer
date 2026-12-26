"""Private signed-hint boundary. No deployed OneDev adapter or HTTP route."""
import hashlib
import hmac
import threading
import time
from collections import OrderedDict
from typing import NamedTuple


class Hint(NamedTuple):
    server: str
    project: str
    pr: int
    kind: str
    actor: int


class HintGate:
    """Bounded single-flight reconciliation against preconfigured targets.

    The trusted version-specific adapter supplies expected signature bytes
    and decodes authenticated bytes. No production adapter is selected.
    """

    def __init__(self, *, adapter=None, targets=None, ignored_actors=(),
                 clock=time.monotonic):
        self._adapter = adapter
        self._targets = dict(targets or {})
        self._ignored = frozenset(ignored_actors)
        self._clock = clock
        self._lock = threading.Lock()
        self._recent = OrderedDict()
        self._next = 0.0

    def receive(self, raw, signature):
        if self._adapter is None or not self._targets:
            return "disabled"
        if (type(raw) is not bytes or not 1 <= len(raw) <= 8192
                or type(signature) is not bytes or not 1 <= len(signature) <= 512):
            return "rejected"
        if not self._lock.acquire(False):
            return "busy"
        try:
            try:
                expected = self._adapter.signature(raw)
                if type(expected) is not bytes or not hmac.compare_digest(expected, signature):
                    return "rejected"
                hint = self._adapter.decode(raw)
                if (type(hint) is not Hint or type(hint.pr) is not int
                        or hint.pr <= 0 or type(hint.actor) is not int or hint.actor <= 0
                        or type(hint.project) is not str or type(hint.server) is not str):
                    return "rejected"
                target = self._targets.get((hint.server, hint.project, hint.pr))
                if target is None:
                    return "rejected"
                if hint.actor in self._ignored or hint.kind not in ("created", "edited"):
                    return "ignored"
            except Exception:
                return "rejected"
            now = self._clock()
            key = hashlib.sha256(raw).digest()
            if key in self._recent and now - self._recent[key] < 300:
                return "duplicate"
            if now < self._next:
                return "busy"
            self._next = now + 1
            try:
                # Only trusted callbacks may perform #81 REST reconciliation.
                # Never pass body, event author, origin or URLs to the callback.
                if target() is not True:
                    return "retry"
            except Exception:
                return "retry"
            self._recent[key] = now
            self._recent.move_to_end(key)
            if len(self._recent) > 256:
                self._recent.popitem(last=False)
            return "synced"
        finally:
            self._lock.release()
