"""Private signed-hint boundary. Requires exact deployed contract verification."""
import hashlib
import hmac
import json
import os
from functools import partial
from argparse import Namespace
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


class _FlatContract:
    """Only for verified raw SHA256 HMAC hex and the documented flat body."""
    def __init__(self, secret):
        self._secret = secret

    def signature(self, raw):
        return hmac.new(self._secret, raw, hashlib.sha256).hexdigest().encode("ascii")

    def decode(self, raw):
        def unique(pairs):
            if len(dict(pairs)) != len(pairs):
                raise ValueError("duplicate key")
            return dict(pairs)
        return Hint(**json.loads(raw.decode("utf-8"), object_pairs_hook=unique))


def _sync(config, project, number):
    from .clients.onedev_probe import ENV_BASE_URL
    from .feedback import normalize_server_id
    if normalize_server_id(os.environ.get(ENV_BASE_URL, "")) != config.feedback.verified_contract.server:
        return False
    from .cli import _run_feedback_sync
    args = Namespace(project=project, pr_number=number, allow_http=False, timeout=3)
    return _run_feedback_sync(args, config, quiet=True) == 0


def with_hook(app, settings, hook):
    from .config import load_config
    if hook.get("enabled", False) is False:
        return app
    config = load_config(hook["cli_config"])
    contract = config.feedback.verified_contract
    project = settings["project"]
    prs = hook["prs"]
    ignored = hook["ignored_actors"]
    key = os.environ.get("OAR_WEBHOOK_SECRET", "").encode("utf-8")
    if (hook.get("enabled") is not True or hook.get("verified") is not True
            or hook.get("format") != "flat-hmac-sha256-hex-v1"
            or contract is None or not contract.server.startswith("https://")
            or (hook["server"], hook["version"], hook["project"])
            != (contract.server, contract.version, project)
            or not config.feedback.enabled or not config.feedback.allowlist_for(project)
            or not 32 <= len(key) <= 512
            or not all(isinstance(ids, list) and 1 <= len(ids) <= 64
                       and all(type(v) is int and 0 < v < 2**63 for v in ids)
                       for ids in (prs, ignored))):
        raise ValueError("unverified webhook contract")
    targets = {(contract.server, project, n): partial(_sync, config, project, n) for n in prs}
    gate = HintGate(adapter=_FlatContract(key), targets=targets, ignored_actors=ignored)

    def route(env, respond):
        if env.get("PATH_INFO") != "/webhook":
            return app(env, respond)
        status = "403 Forbidden"
        try:
            size = env.get("CONTENT_LENGTH", "")
            if (env.get("REQUEST_METHOD") == "POST" and not env.get("QUERY_STRING")
                    and env.get("REMOTE_ADDR") == "127.0.0.1"
                    and env.get("HTTP_HOST") == settings["origin"][8:]
                    and not env.get("HTTP_TRANSFER_ENCODING")
                    and env.get("CONTENT_TYPE") == "application/json"
                    and len(size) <= 4 and size.isdigit() and 0 < int(size) <= 8192):
                raw = env["wsgi.input"].read(int(size))
                if len(raw) == int(size):
                    outcome = gate.receive(raw, env["HTTP_X_OAR_SIGNATURE"].encode("ascii"))
                    if outcome in ("busy", "retry"):
                        status = "503 Service Unavailable"
                    elif outcome in ("synced", "duplicate", "ignored"):
                        status = "204 No Content"
        except Exception:
            pass
        respond(status, [("Cache-Control", "no-store")])
        return [b""]
    return route
