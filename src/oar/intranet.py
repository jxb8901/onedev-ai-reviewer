"""Advisory checks for a single independently approved project audience."""
import json
import re
import urllib.request
from urllib.parse import parse_qsl, quote

from .http import RejectRedirectHandler


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate field")
    return result


class Audience:
    def __init__(self, settings):
        from .config import load_config
        from .feedback import normalize_server_id
        self.origin = settings["origin"]
        self.project = settings["project"]
        self.config = load_config(settings["cli_config"])
        self.server = normalize_server_id(settings["server"])
        contract = settings["account_contract"]
        if (settings.get("network_verified") is not True
                or settings.get("audience_safe") is not True
                or settings.get("mode") != "trusted-intranet"
                or not self.server.startswith("https://")
                or not self.config.feedback.enabled
                or not self.config.feedback.allowlist_for(self.project)
                or not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*(/[A-Za-z0-9_-][A-Za-z0-9_.-]*)*",
                                    self.project)
                or not settings["version"]
                or contract.get("verified") is not True
                or (contract.get("server"), contract.get("version"), contract.get("project"))
                != (self.server, settings["version"], self.project)):
            raise ValueError("unverified project scope")
        self.path = contract["lookup_path"]
        if not re.fullmatch(r"/~api/[a-zA-Z0-9_/-]+", self.path):
            raise ValueError("invalid lookup path")
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                                   RejectRedirectHandler())

    def eligible(self, name):
        if not re.fullmatch(r"[A-Za-z0-9_.@-]{1,64}", name):
            return False
        try:
            url = self.server + self.path + "?name=" + quote(name, safe="") + (
                "&project=" + quote(self.project, safe=""))
            with self.opener.open(url, timeout=3) as response:
                if response.getcode() != 200 or response.geturl() != url:
                    return False
                raw = response.read(16385)
            if len(raw) > 16384:
                return False
            matches = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
            if not isinstance(matches, list) or len(matches) != 1:
                return False
            user = matches[0]
            return (user["name"] == name and user["active"] is True
                    and user["project"] == self.project and user["canRead"] is True
                    and type(user["id"]) is int and user["id"] > 0
                    and str(user["id"]) in self.config.feedback.allowlist_for(self.project))
        except Exception:
            return False

    def page(self, env, size):
        path = env["PATH_INFO"]
        method = env["REQUEST_METHOD"]
        if env.get("QUERY_STRING"):
            raise ValueError("unexpected query")
        if path == "/quality" and method == "GET" and size == 0:
            from .web_quality import filters
            return filters()
        if method == "GET" and size == 0 and path.startswith("/feedback/"):
            from .web_forms import form
            return form(path)
        if method == "GET" and size == 0 and path == "/":
            return ('<h1>內網回饋</h1><a href="/quality">品質概覽</a><p>帳戶名稱可被冒用，並未驗證身分。</p>'
                    '<form method="post"><label>OneDev 帳戶 '
                    '<input name="username" maxlength="64" required></label>'
                    '<button>核對帳戶資格</button></form>')
        if (method != "POST" or not size or env.get("HTTP_ORIGIN") != self.origin
                or env.get("CONTENT_TYPE") != "application/x-www-form-urlencoded"):
            raise ValueError("invalid submission")
        raw = env["wsgi.input"].read(size)
        if len(raw) != size or raw.count(b"&") >= 12:
            raise ValueError("invalid size")
        fields = _unique(parse_qsl(raw.decode("ascii"), keep_blank_values=True,
                                   strict_parsing=True, errors="strict"))
        if not self.eligible(fields.pop("username", "")):
            raise ValueError("denied")
        if path == "/quality":
            from .web_quality import dashboard
            return dashboard(self, fields)
        if path.startswith("/feedback/"):
            from .web_forms import prepare
            return prepare(self, path, fields)
        if path == "/" and not fields:
            return "<p>帳戶符合條件，並未驗證訪客身分。</p>"
        raise ValueError("unknown route")
