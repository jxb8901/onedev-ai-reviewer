"""Advisory checks for a single independently approved project audience."""
import os
import re
from urllib.parse import parse_qsl, quote

def permission_adapter(version):
    # No approved least-privilege account + effective role API on 16.5.8.
    # Never map an operator-supplied path or a boolean to a trusted adapter.
    raise ValueError("no verified account permission adapter")


def resolve_candidate(config, server, version, project, name):
    """Authenticated source-backed checks only. IDs never prove permission."""
    from .clients.onedev_probe import ENV_BASE_URL
    from .feedback import normalize_server_id
    from .live_review import build_onedev_client
    env = dict(os.environ)
    if (not config.tls.onedev_verify or not server.startswith("https://")
            or normalize_server_id(env.get(ENV_BASE_URL, "")) != server
            or not re.fullmatch(r"[A-Za-z0-9_@-][A-Za-z0-9_.@-]{0,63}", name)):
        raise ValueError("unsafe lookup")
    client = build_onedev_client(config, env, allow_http=False, timeout_s=3)
    if client.read_server_version() != version:
        raise ValueError("server version drift")
    project_id = client.get_project_id(project)
    user_id = client.request("GET", "/users/ids/" + quote(name, safe=""),
                             stage="onedev_account_id")
    if (type(project_id) is not int or project_id <= 0
            or type(user_id) is not int or user_id <= 0
            or str(user_id) not in (config.feedback.allowlist_for(project) or ())):
        raise ValueError("unavailable")
    return client, project_id, user_id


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
        self.version = settings["version"]
        self.verify = permission_adapter(self.version)

    def eligible(self, name):
        try:
            client, project_id, user_id = resolve_candidate(
                self.config, self.server, self.version, self.project, name)
            return self.verify(client, project_id, user_id, name) is True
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


def link_origin(config, server, project):
    """Offline agreement with the operator-controlled service configuration."""
    import json
    from pathlib import Path
    from .web_service import create_app

    try:
        cfg = config.feedback
        links = cfg.web_links
        contract = cfg.verified_contract
        if (not cfg.enabled or links.get("enabled") is not True
                or links.get("verified") is not True or not contract
                or not cfg.allowlist_for(project) or server != contract.server):
            return ""
        path = Path(links["service_config"])
        if not path.is_absolute() or path.is_symlink() or not path.is_file():
            return ""
        with path.open("rb") as source:
            data = source.read(65537)
        if len(data) > 65536:
            return ""
        settings = json.loads(data.decode("utf-8"), object_pairs_hook=_unique)
        scope = dict(project=project, server=server, version=contract.version,
                     origin=links["origin"])
        if (settings.get("enabled") is not True
                or any(settings.get(k) != v or links.get(k) != v for k, v in scope.items())
                or not Path(settings["cli_config"]).samefile(config.source)):
            return ""
        # Validate host syntax and the same adapter gate, without network I/O.
        create_app(enabled=True, origin=scope["origin"], audience=Audience(settings))
        return scope["origin"]
    except Exception:
        return ""
