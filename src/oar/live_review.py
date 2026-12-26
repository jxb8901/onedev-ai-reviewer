"""Live PR review orchestration (issue #33).

Wires existing OneDev, Git, OpenAI-compatible LLM, knowledge, ReviewEngine,
result validation, CommentPublisher and SHA recheck into one advisory live
review path. Synthetic/mock CLI evidence stays separate; this module never
publishes mock/simulated results to OneDev.

Authoritative tips come from ``git ls-remote`` against trusted remotes for
the PR ``sourceBranch`` / ``targetBranch`` (OneDev branches REST is 404 on
16.5.8; historical update tip hashes are not current). Mapped bare repos
under ``repository.root`` are created with ``clone --bare`` when missing
and ``allow_fetch`` is enabled. Enterprise contracts remain unverified
until #13.
"""

from __future__ import print_function

import os
import sys
from oar.compat import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence, Tuple

from oar.clients.git import (
    BareCacheLayout,
    CommitIdentity,
    GitError,
    GitRepoConfig,
    GitRepository,
    GitTlsPolicy,
    build_onedev_clone_url,
    clone_bare,
    format_git_diagnostic,
    normalize_remote_url,
    path_looks_like_git_repo,
    remote_name_for_project,
)
from oar.clients.onedev import (
    OneDevClient,
    OneDevClientConfig,
    OneDevCredentials,
    OneDevError,
    extract_commit_identity,
    format_onedev_diagnostic,
)
from oar.clients.onedev_probe import ENV_BASE_URL, ENV_TOKEN, ENV_USER
from oar.config import (
    Config,
    ConfigError,
    KnowledgeConfig,
    RepositoryConfig,
    SelectedModel,
    SkillsConfig,
)
from oar.knowledge import (
    ContextBudget,
    FileKnowledgeProvider,
    KnowledgeError,
    KnowledgeSpec,
)
from oar.llm import build_openai_client
from oar.skills import (
    CombinedKnowledgeProvider,
    SkillError,
    SkillKnowledgeProvider,
    SkillSpec,
)
from oar.publisher import CommentPublisher, OneDevCommentTransport
from oar.reviewer import ReviewEngine, ReviewInput, ReviewReport, ShaProvider


class LiveReviewError(Exception):
    """Fail-closed live review setup/identity error (not an LLM failure)."""

    def __init__(self, message, stage="live_review", cause=None):
        # type: (str, str, Optional[BaseException]) -> None
        super(LiveReviewError, self).__init__(message)
        self.stage = stage
        if cause is not None:
            self.__cause__ = cause


@dataclass(frozen=True)
class LiveReviewAdapters(object):
    """Optional injected clients for synthetic HTTP/Git acceptance tests."""

    onedev_client: Optional[Any] = None
    llm_client: Optional[Any] = None
    git_repository: Optional[Any] = None
    onedev_opener: Optional[Any] = None
    llm_opener: Optional[Any] = None
    git_url_for_project: Optional[Callable[[str], str]] = None
    network_env: Optional[Mapping[str, str]] = None


# Populated for the duration of ``run_live_review`` so nested helpers can
# redact without threading secrets through every signature. Prefer explicit
# secrets_list / debug arguments when available.
_ACTIVE_CAUSE_SECRETS = ()  # type: Tuple[str, ...]
_ACTIVE_DEBUG = False


def _format_cause(exc, secrets_list=None, debug=None, client=None):
    # type: (BaseException, Optional[Sequence[str]], Optional[bool], Any) -> str
    """Trusted local cause text for live CLI errors (redacted; no bodies).

    OneDev and LLM failures use the shared #32 formatters so operators see
    method/path/URL/query/TLS/status and cause chains. Other exceptions keep
    a concise type/message/stage summary with secret redaction.
    """
    from oar.diagnostics import redact_known, safe_message
    from oar.llm import LLMError, format_llm_diagnostic

    merged = []  # type: list
    for source in (secrets_list, _ACTIVE_CAUSE_SECRETS):
        for item in source or ():
            if isinstance(item, str) and item and item not in merged:
                merged.append(item)
    secrets = tuple(merged)
    use_debug = _ACTIVE_DEBUG if debug is None else bool(debug)
    current = exc  # type: Optional[BaseException]
    seen = set()  # type: set
    depth = 0
    while current is not None and depth < 8:
        marker = id(current)
        if marker in seen:
            break
        seen.add(marker)
        if isinstance(current, OneDevError):
            text = format_onedev_diagnostic(
                current, secrets_list=secrets, debug=use_debug
            )
            return " | ".join(
                line.strip() for line in text.splitlines() if line.strip()
            )
        if isinstance(current, GitError):
            return format_git_diagnostic(current, secrets_list=secrets)
        if isinstance(current, LLMError):
            text = format_llm_diagnostic(
                current,
                client=client,
                secrets_list=secrets,
                debug=use_debug,
            )
            return " | ".join(
                line.strip() for line in text.splitlines() if line.strip()
            )
        current = getattr(current, "__cause__", None)
        depth += 1
    parts = [type(exc).__name__]
    msg = safe_message(str(exc), secrets_list=secrets, limit=240)
    if msg:
        parts.append(msg)
    stage = getattr(exc, "stage", None)
    if isinstance(stage, str) and stage:
        parts.append("stage={0}".format(stage))
    http_status = getattr(exc, "http_status", None)
    if isinstance(http_status, int) and not isinstance(http_status, bool):
        parts.append("http_status={0}".format(http_status))
    joined = ": ".join(parts) if len(parts) > 1 else parts[0]
    return redact_known(joined, secrets_list=secrets)


def _branch_ref(branch):
    # type: (str) -> str
    if (
        not isinstance(branch, str)
        or not branch.strip()
        or any(ch.isspace() or ch == "\0" for ch in branch)
        or ".." in branch
        or branch.startswith("-")
        or branch.startswith("/")
        or branch.startswith("refs/")
    ):
        raise LiveReviewError(
            "pull request branch name is invalid",
            stage="onedev_pr_get",
        )
    return "refs/heads/{0}".format(branch.strip())


def _require_int_field(value, *, field, stage):
    # type: (Any, str, str) -> int
    if isinstance(value, bool) or not isinstance(value, int):
        # JSON may decode large ids as int; reject bool and non-int.
        try:
            if isinstance(value, str) and value.strip().isdigit():
                value = int(value.strip())
            else:
                raise TypeError
        except (TypeError, ValueError):
            raise LiveReviewError(
                "pull request {0} is missing or not an integer".format(field),
                stage=stage,
            )
    return int(value)


def _require_branch_field(value, *, field, stage):
    # type: (Any, str, str) -> str
    if not isinstance(value, str) or not value.strip():
        raise LiveReviewError(
            "pull request {0} is missing".format(field),
            stage=stage,
        )
    # Validate via _branch_ref.
    _branch_ref(value)
    return value.strip()


def _assert_pr_identity(
    pr,  # type: Mapping[str, Any]
    *,
    request_id,  # type: int
    pr_number,  # type: int
    target_project_id,  # type: int
    source_project_id,  # type: int
    source_branch,  # type: str
    target_branch,  # type: str
    stage="onedev_pr_get",  # type: str
):
    # type: (...) -> None
    if pr.get("id") != request_id:
        raise LiveReviewError(
            "pull request id mismatch after resolve",
            stage=stage,
        )
    if pr.get("number") != pr_number:
        raise LiveReviewError(
            "pull request number mismatch after resolve",
            stage=stage,
        )
    actual_target = _require_int_field(
        pr.get("targetProjectId"), field="targetProjectId", stage=stage
    )
    actual_source = _require_int_field(
        pr.get("sourceProjectId"), field="sourceProjectId", stage=stage
    )
    if actual_target != target_project_id:
        raise LiveReviewError(
            "pull request target project mismatch after resolve",
            stage=stage,
        )
    if actual_source != source_project_id:
        raise LiveReviewError(
            "pull request source project changed or mismatched",
            stage=stage,
        )
    actual_source_branch = _require_branch_field(
        pr.get("sourceBranch"), field="sourceBranch", stage=stage
    )
    actual_target_branch = _require_branch_field(
        pr.get("targetBranch"), field="targetBranch", stage=stage
    )
    if actual_source_branch != source_branch:
        raise LiveReviewError(
            "pull request sourceBranch changed (retargeted)",
            stage=stage,
        )
    if actual_target_branch != target_branch:
        raise LiveReviewError(
            "pull request targetBranch changed (retargeted)",
            stage=stage,
        )


class OneDevPublishIdentity(object):
    """Resolve authenticated userId via GET /users/me for explicit publish."""

    def __init__(self, client):
        # type: (Any) -> None
        self._client = client

    def resolve_authenticated_user_id(self):
        # type: () -> int
        return self._client.get_authenticated_user_id()


class LsRemoteShaProvider(object):
    """Re-read PR metadata + authoritative tips immediately before publish."""

    def __init__(
        self,
        client,  # type: Any
        git,  # type: GitRepository
        *,
        request_id,  # type: int
        expected_pr_number,  # type: int
        expected_target_project_id,  # type: int
        expected_source_project_id,  # type: int
        expected_source_branch,  # type: str
        expected_target_branch,  # type: str
        source_url,  # type: str
        target_url,  # type: str
        network_env=None,  # type: Optional[Mapping[str, str]]
        tls_policy=None,  # type: Optional[GitTlsPolicy]
    ):
        # type: (...) -> None
        self._client = client
        self._git = git
        self._request_id = request_id
        self._expected_pr_number = expected_pr_number
        self._expected_target_project_id = expected_target_project_id
        self._expected_source_project_id = expected_source_project_id
        self._expected_source_branch = expected_source_branch
        self._expected_target_branch = expected_target_branch
        self._source_url = source_url
        self._target_url = target_url
        self._network_env = network_env
        self._tls_policy = tls_policy

    def current_shas(self, review):
        # type: (ReviewInput) -> Tuple[str, str]
        try:
            pr = self._client.get_pull_request(self._request_id)
        except OneDevError as exc:
            raise LiveReviewError(
                "could not re-read pull request metadata before publish "
                "({0})".format(_format_cause(exc)),
                stage="publish.stale_check",
                cause=exc,
            ) from exc
        _assert_pr_identity(
            pr,
            request_id=self._request_id,
            pr_number=self._expected_pr_number,
            target_project_id=self._expected_target_project_id,
            source_project_id=self._expected_source_project_id,
            source_branch=self._expected_source_branch,
            target_branch=self._expected_target_branch,
            stage="publish.stale_check",
        )
        source_ref = _branch_ref(self._expected_source_branch)
        target_ref = _branch_ref(self._expected_target_branch)
        try:
            source = self._git.ls_remote(
                source_ref,
                url=self._source_url,
                network_env=self._network_env,
                tls_policy=self._tls_policy,
            )
            target = self._git.ls_remote(
                target_ref,
                url=self._target_url,
                network_env=self._network_env,
                tls_policy=self._tls_policy,
            )
        except GitError as exc:
            raise LiveReviewError(
                "could not re-read authoritative tips via ls-remote before "
                "publish ({0})".format(_format_cause(exc)),
                stage="publish.stale_check",
                cause=exc,
            ) from exc
        return source, target


def _onedev_credentials(environ):
    # type: (Mapping[str, str]) -> Tuple[str, OneDevCredentials]
    url = (environ.get(ENV_BASE_URL) or "").strip()
    user = (environ.get(ENV_USER) or "").strip()
    token = (environ.get(ENV_TOKEN) or "").strip()
    missing = [
        name
        for name, value in (
            (ENV_BASE_URL, url),
            (ENV_USER, user),
            (ENV_TOKEN, token),
        )
        if not value
    ]
    if missing:
        raise LiveReviewError(
            "missing OneDev credentials for live review: "
            + ", ".join(missing),
            stage="onedev_credentials",
        )
    return url, OneDevCredentials(username=user, token=token)


def build_onedev_client(
    config,  # type: Config
    environ,  # type: Mapping[str, str]
    *,
    allow_http=False,  # type: bool
    timeout_s=30.0,  # type: float
    opener=None,  # type: Optional[Any]
):
    # type: (...) -> OneDevClient
    url, credentials = _onedev_credentials(environ)
    tls = config.tls.onedev_settings()
    for warning in tls.warning_messages("onedev"):
        sys.stderr.write("WARNING: {0}\n".format(warning))
    client_config = OneDevClientConfig(
        base_url=url,
        credentials=credentials,
        timeout_s=timeout_s,
        verify_tls=tls.verify,
        ca_file=tls.ca_file,
        tls_security_level=tls.security_level,
        allow_http=allow_http,
    )
    return OneDevClient(client_config, opener=opener)


def _project_path_for_id(onedev, project_id, *, label):
    # type: (Any, int, str) -> str
    try:
        project = onedev.get_project(project_id)
    except OneDevError as exc:
        raise LiveReviewError(
            "could not resolve {0} project path ({1})".format(
                label, _format_cause(exc)
            ),
            stage="onedev_project",
            cause=exc,
        ) from exc
    path = project.get("path")
    if not isinstance(path, str) or not path.strip():
        raise LiveReviewError(
            "{0} project path is missing on OneDev project {1}".format(
                label, project_id
            ),
            stage="onedev_project",
        )
    return path.strip()


def resolve_repository_path(
    repository,  # type: RepositoryConfig
    project,  # type: str
    repo_override=None,  # type: Optional[Path]
):
    # type: (...) -> Path
    """Resolve trusted local repo path: ``--repo`` override or root mapping."""
    if repo_override is not None:
        return Path(repo_override)
    if repository.root is None or not str(repository.root).strip():
        raise LiveReviewError(
            "live review requires repository.root in trusted config "
            "or an explicit --repo override",
            stage="repository",
        )
    root = Path(repository.root)
    mapped = repository.projects.get(project)
    if mapped is not None:
        path = (root / mapped).resolve()
    else:
        path = BareCacheLayout(root).project_dir(project)
    return path


def _clone_url_for_project(
    project_path,  # type: str
    *,
    base_url,  # type: str
    adapters,  # type: LiveReviewAdapters
):
    # type: (...) -> str
    if adapters.git_url_for_project is not None:
        try:
            url = adapters.git_url_for_project(project_path)
        except Exception as exc:
            raise LiveReviewError(
                "git URL resolver failed for project {0!r} ({1})".format(
                    project_path, _format_cause(exc)
                ),
                stage="clone_url",
                cause=exc,
            ) from exc
        if not isinstance(url, str) or not url.strip():
            raise LiveReviewError(
                "git URL resolver returned an empty URL for {0!r}".format(
                    project_path
                ),
                stage="clone_url",
            )
        return url.strip()
    try:
        return build_onedev_clone_url(base_url, project_path)
    except GitError as exc:
        raise LiveReviewError(
            "could not build trusted clone URL ({0})".format(_format_cause(exc)),
            stage="clone_url",
            cause=exc,
        ) from exc


def _ensure_local_repo(
    path,  # type: Path
    *,
    clone_url,  # type: str
    allow_fetch,  # type: bool
    git_executable,  # type: str
    timeout_s,  # type: float
    network_env,  # type: Optional[Mapping[str, str]]
    repo_override,  # type: bool
    tls_policy=None,  # type: Optional[GitTlsPolicy]
):
    # type: (...) -> Path
    if path_looks_like_git_repo(path, bare_only=False):
        return Path(path).resolve()
    if repo_override:
        raise LiveReviewError(
            "explicit --repo path is not a Git repository: {0}".format(path),
            stage="repository",
        )
    if not allow_fetch:
        raise LiveReviewError(
            "mapped repository path does not exist for automatic bare "
            "clone; enable repository.allow_fetch (or --fetch) or pass "
            "--repo with an existing trusted clone ({0})".format(path),
            stage="repository",
        )
    try:
        return clone_bare(
            clone_url,
            path,
            git_executable=git_executable,
            timeout_s=timeout_s,
            network_env=network_env,
            tls_policy=tls_policy,
        )
    except GitError as exc:
        raise LiveReviewError(
            "automatic bare clone failed ({0})".format(_format_cause(exc)),
            stage="clone",
            cause=exc,
        ) from exc


def _ensure_commit(
    git,  # type: GitRepository
    sha,  # type: str
    *,
    what,  # type: str
    allow_fetch,  # type: bool
    url,  # type: str
    fetch_ref=None,  # type: Optional[str]
    network_env=None,  # type: Optional[Mapping[str, str]]
    tls_policy=None,  # type: Optional[GitTlsPolicy]
):
    # type: (...) -> str
    display = sha if isinstance(sha, str) else ""
    if git.commit_exists(sha):
        return git.resolve_commit(sha, what=what)
    if not allow_fetch:
        raise LiveReviewError(
            "{0} commit is missing locally ({1}); enable "
            "repository.allow_fetch (or --fetch) after configuring a "
            "trusted remote, or fetch manually".format(what, display),
            stage="git_missing_commit",
        )
    # Prefer direct trusted URL + object id (no unnecessary mutable refs).
    # When a branch ref is known, fetch that full ref path into FETCH_HEAD
    # only (single-sided refspec), preserving nested branch names.
    try:
        if fetch_ref:
            git.fetch_refs(
                url,
                [fetch_ref],
                network_env=network_env,
                tls_policy=tls_policy,
            )
        if not git.commit_exists(sha):
            git.fetch_refs(
                url,
                [sha],
                network_env=network_env,
                tls_policy=tls_policy,
            )
    except GitError as exc:
        raise LiveReviewError(
            "controlled fetch failed while resolving {0} {1} ({2})".format(
                what, display, _format_cause(exc)
            ),
            stage="fetch",
            cause=exc,
        ) from exc
    if not git.commit_exists(sha):
        raise LiveReviewError(
            "{0} commit still missing after controlled fetch ({1})".format(
                what, display
            ),
            stage="git_missing_commit",
        )
    return git.resolve_commit(sha, what=what)


def _authoritative_tip(
    git,  # type: GitRepository
    *,
    ref,  # type: str
    url,  # type: str
    network_env,  # type: Optional[Mapping[str, str]]
    what,  # type: str
    tls_policy=None,  # type: Optional[GitTlsPolicy]
):
    # type: (...) -> str
    try:
        return git.ls_remote(
            ref, url=url, network_env=network_env, tls_policy=tls_policy
        )
    except GitError as exc:
        raise LiveReviewError(
            "authoritative {0} tip via ls-remote failed for {1!r} ({2})".format(
                what, ref, _format_cause(exc)
            ),
            stage="ls_remote",
            cause=exc,
        ) from exc


def resolve_verified_review_input(
    onedev,  # type: Any
    git,  # type: GitRepository
    *,
    project,  # type: str
    pr_number,  # type: int
    source_url,  # type: str
    target_url,  # type: str
    target_project_id,  # type: int
    source_project_id,  # type: int
    source_branch,  # type: str
    target_branch,  # type: str
    request_id,  # type: int
    pr,  # type: Mapping[str, Any]
    allow_fetch=False,  # type: bool
    network_env=None,  # type: Optional[Mapping[str, str]]
    tls_policy=None,  # type: Optional[GitTlsPolicy]
):
    # type: (...) -> ReviewInput
    """Verify PR identity once, then resolve authoritative ls-remote tips."""
    _assert_pr_identity(
        pr,
        request_id=request_id,
        pr_number=pr_number,
        target_project_id=target_project_id,
        source_project_id=source_project_id,
        source_branch=source_branch,
        target_branch=target_branch,
    )
    try:
        # Historical candidates retained for diagnostics only — not tips.
        updates = onedev.get_pull_request_updates(request_id)
        extract_commit_identity(pr, updates, expected_request_id=request_id)
    except OneDevError as exc:
        raise LiveReviewError(
            "OneDev identity resolve failed ({0})".format(_format_cause(exc)),
            stage=getattr(exc, "stage", "onedev") or "onedev",
            cause=exc,
        ) from exc

    target_ref = _branch_ref(target_branch)
    source_ref = _branch_ref(source_branch)

    source = _authoritative_tip(
        git,
        ref=source_ref,
        url=source_url,
        network_env=network_env,
        what="source",
        tls_policy=tls_policy,
    )
    target = _authoritative_tip(
        git,
        ref=target_ref,
        url=target_url,
        network_env=network_env,
        what="target",
        tls_policy=tls_policy,
    )

    source = _ensure_commit(
        git,
        source,
        what="source",
        allow_fetch=allow_fetch,
        url=source_url,
        fetch_ref=source_ref,
        network_env=network_env,
        tls_policy=tls_policy,
    )
    target = _ensure_commit(
        git,
        target,
        what="target",
        allow_fetch=allow_fetch,
        url=target_url,
        fetch_ref=target_ref,
        network_env=network_env,
        tls_policy=tls_policy,
    )

    try:
        git_identity = git.resolve_identity(source_sha=source, target_sha=target)
        diff_result = git.diff_merge_base_to_source(
            source_sha=git_identity.source_sha,
            target_sha=git_identity.target_sha,
        )
    except GitError as exc:
        raise LiveReviewError(
            "Git identity/diff failed ({0})".format(_format_cause(exc)),
            stage=getattr(exc, "stage", "git") or "git",
            cause=exc,
        ) from exc

    title = pr.get("title") if isinstance(pr.get("title"), str) else ""
    description = (
        pr.get("description") if isinstance(pr.get("description"), str) else ""
    )
    review = ReviewInput.from_diff_result(
        diff_result,
        project=project,
        pr_number=pr_number,
        title=title,
        description=description,
    )
    if not review.diff_complete or review.diff_truncated or review.diff_empty:
        raise LiveReviewError(
            "verified merge-base diff is incomplete, truncated, or empty",
            stage="git_diff",
        )
    if not review.changed_paths:
        raise LiveReviewError(
            "verified merge-base diff has no changed paths",
            stage="git_diff",
        )
    return review


def _build_knowledge_provider(
    knowledge, selected, skills=None, extra_system=""
):
    # type: (KnowledgeConfig, SelectedModel, Optional[SkillsConfig], str) -> Optional[object]
    from oar.config import unified_reserve_for

    reserve = unified_reserve_for(selected.model, knowledge)
    budget = ContextBudget(
        context_limit_tokens=selected.model.context_limit_tokens,
        output_reserve_tokens=reserve,
        safety_margin_tokens=knowledge.safety_margin_tokens,
        already_used_bytes=0,
        max_context_length=selected.model.max_context_length,
        server_context_limit=selected.model.server_context_limit,
        safety_margin_ratio=selected.model.safety_margin_ratio,
    )
    extra = extra_system or ""
    knowledge_provider = None  # type: Optional[FileKnowledgeProvider]
    if knowledge.root is not None:
        spec = KnowledgeSpec(
            root=Path(knowledge.root),
            mandatory=knowledge.mandatory,
            optional=knowledge.optional,
            max_file_bytes=knowledge.max_file_bytes,
            max_total_bytes=knowledge.max_total_bytes,
        )
        knowledge_provider = FileKnowledgeProvider(
            spec=spec, budget=budget, extra_system=extra
        )
    skill_provider = None  # type: Optional[SkillKnowledgeProvider]
    if skills is not None and skills.roots:
        skill_provider = SkillKnowledgeProvider(
            spec=SkillSpec(
                roots=skills.roots,
                mandatory=skills.mandatory,
                optional=skills.optional,
                match_optional=skills.match_optional,
                max_file_bytes=skills.max_file_bytes,
                max_total_bytes=skills.max_total_bytes,
            ),
            budget=budget,
            extra_system=extra,
        )
    if knowledge_provider is None:
        return skill_provider
    if skill_provider is None:
        return knowledge_provider
    return CombinedKnowledgeProvider(
        knowledge=knowledge_provider, skills=skill_provider
    )


def run_live_review(
    *,
    project,  # type: str
    pr_number,  # type: int
    config,  # type: Config
    selected,  # type: SelectedModel
    knowledge,  # type: KnowledgeConfig
    skills=None,  # type: Optional[SkillsConfig]
    repo_override=None,  # type: Optional[Path]
    publish=False,  # type: bool
    allow_http=False,  # type: bool
    allow_fetch=None,  # type: Optional[bool]
    git_executable=None,  # type: Optional[str]
    timeout_s=30.0,  # type: float
    git_timeout_s=60.0,  # type: float
    environ=None,  # type: Optional[Mapping[str, str]]
    adapters=None,  # type: Optional[LiveReviewAdapters]
    run_id="",  # type: str
    debug=False,  # type: bool
    extra_system="",  # type: str
    telemetry=None,  # type: Any
    capability=None,  # type: Any
    on_reasoning=None,  # type: Any
    tool_protocol="none",  # type: str
    profile_id="",  # type: str
    source_tools=None,  # type: Any
):
    # type: (...) -> ReviewReport
    """Run one live advisory review. Dry-run unless ``publish`` is True."""
    env = os.environ if environ is None else environ
    adapters = adapters or LiveReviewAdapters()
    repository = config.repository
    fetch_ok = (
        repository.allow_fetch if allow_fetch is None else bool(allow_fetch)
    )
    git_bin = git_executable or repository.git_executable or "git"

    from oar.diagnostics import expand_credential_secrets

    api_key = ""
    if selected.model.api_key_env:
        try:
            api_key = selected.model.secret_from_env(env) or ""
        except ConfigError as exc:
            raise LiveReviewError(
                str(exc), stage="llm_credentials", cause=exc
            ) from exc
    token = (env.get(ENV_TOKEN) or "").strip()
    user = (env.get(ENV_USER) or "").strip()
    known_secrets = expand_credential_secrets(
        username=user, token=token, api_key=api_key
    )

    # Prefer explicit secrets_list threading; keep a process-local fallback
    # only for nested helpers that cannot take an extra argument yet.
    global _ACTIVE_CAUSE_SECRETS, _ACTIVE_DEBUG
    previous_secrets = _ACTIVE_CAUSE_SECRETS
    previous_debug = _ACTIVE_DEBUG
    _ACTIVE_CAUSE_SECRETS = known_secrets
    _ACTIVE_DEBUG = bool(debug)
    try:
        return _run_live_review_body(
            config=config,
            selected=selected,
            knowledge=knowledge,
            skills=skills,
            project=project,
            pr_number=pr_number,
            publish=publish,
            repo_override=repo_override,
            allow_http=allow_http,
            allow_fetch=allow_fetch,
            git_executable=git_executable,
            timeout_s=timeout_s,
            git_timeout_s=git_timeout_s,
            environ=environ,
            adapters=adapters,
            run_id=run_id,
            known_secrets=known_secrets,
            debug=bool(debug),
            extra_system=extra_system or "",
            telemetry=telemetry,
            capability=capability,
            on_reasoning=on_reasoning,
            tool_protocol=tool_protocol or "none",
            profile_id=profile_id or "",
            source_tools=source_tools,
        )
    finally:
        _ACTIVE_CAUSE_SECRETS = previous_secrets
        _ACTIVE_DEBUG = previous_debug


def _run_live_review_body(
    *,
    config,  # type: Config
    selected,  # type: SelectedModel
    knowledge,  # type: KnowledgeConfig
    skills=None,  # type: Optional[SkillsConfig]
    project,  # type: str
    pr_number,  # type: int
    publish=False,  # type: bool
    repo_override=None,  # type: Optional[Path]
    allow_http=False,  # type: bool
    allow_fetch=None,  # type: Optional[bool]
    git_executable=None,  # type: Optional[str]
    timeout_s=30.0,  # type: float
    git_timeout_s=60.0,  # type: float
    environ=None,  # type: Optional[Mapping[str, str]]
    adapters=None,  # type: Optional[LiveReviewAdapters]
    run_id="",  # type: str
    known_secrets=(),  # type: Tuple[str, ...]
    debug=False,  # type: bool
    extra_system="",  # type: str
    telemetry=None,  # type: Any
    capability=None,  # type: Any
    on_reasoning=None,  # type: Any
    tool_protocol="none",  # type: str
    profile_id="",  # type: str
    source_tools=None,  # type: Any
):
    # type: (...) -> ReviewReport
    env = os.environ if environ is None else environ
    adapters = adapters or LiveReviewAdapters()
    from oar.profiles import live_protocol_allowed

    # #88 trusted policy (enabled by default in V0.3): explicit caller
    # policy wins; otherwise the trusted config policy applies.  The
    # CLI degrades default-on policy to single-shot with a diagnostic
    # when no capability protocol is available before calling here;
    # policy reaching this layer enabled requires a verified
    # json/native capability and never falls back silently.
    if source_tools is None:
        source_tools = getattr(
            getattr(config, "review", None), "source_tools", None
        )
    if getattr(source_tools, "enabled", False) and (
        (tool_protocol or "none") not in ("json", "native")
    ):
        raise LiveReviewError(
            "source tools are enabled but tool protocol is not "
            "json/native; none remains single-shot and source tools "
            "are never silently dropped",
            stage="source_tools",
        )
    if not live_protocol_allowed(tool_protocol or "none", capability):
        raise LiveReviewError(
            "live tool protocol {0!r} requires verified #30 capability "
            "evidence".format(tool_protocol),
            stage="tools",
        )
    repository = config.repository
    fetch_ok = (
        repository.allow_fetch if allow_fetch is None else bool(allow_fetch)
    )
    git_bin = git_executable or repository.git_executable or "git"

    # Network Git reuses the operator's credential.helper / SSH agent via
    # preserved HOME/XDG/SSH_AUTH_SOCK. Do not inject REST-token ASKPASS.
    network_env = dict(adapters.network_env or {})

    if adapters.onedev_client is not None:
        onedev = adapters.onedev_client
        base_url = (env.get(ENV_BASE_URL) or "").strip() or "https://onedev.example.invalid"
    else:
        base_url, _creds = _onedev_credentials(env)
        onedev = build_onedev_client(
            config,
            env,
            allow_http=allow_http,
            timeout_s=timeout_s,
            opener=adapters.onedev_opener,
        )

    # Git HTTPS uses the same trusted OneDev TLS policy as REST (#74),
    # scoped to the exact configured origin. Synthetic adapters with a
    # local-path Git URL get no TLS overrides; an HTTPS URL on another
    # origin fails closed in the Git layer. allow_http is a synthetic
    # test escape for REST only and never downgrades Git.
    tls_policy = None
    if not allow_http:
        try:
            tls_policy = GitTlsPolicy.for_onedev(
                base_url, config.tls.onedev_settings()
            )
        except GitError as exc:
            raise LiveReviewError(
                "trusted OneDev TLS policy is unusable for Git ({0})".format(
                    _format_cause(exc)
                ),
                stage="tls_config",
                cause=exc,
            ) from exc
        for warning in tls_policy.warning_messages():
            if "verify=false" in warning:
                # REST client construction already warned; keep one
                # Git-specific line so the exception scope is explicit.
                sys.stderr.write("WARNING: {0}\n".format(warning))

    # Single PR resolve — fail closed on missing/invalid identity fields.
    try:
        target_project_id = onedev.get_project_id(project)
        pr_row = onedev.find_pull_request_by_number(
            project, pr_number, expected_project_id=target_project_id
        )
        request_id = int(pr_row["id"])
        pr = onedev.get_pull_request(request_id)
    except OneDevError as exc:
        raise LiveReviewError(
            "OneDev PR resolve failed ({0})".format(_format_cause(exc)),
            stage=getattr(exc, "stage", "onedev") or "onedev",
            cause=exc,
        ) from exc

    source_project_id = _require_int_field(
        pr.get("sourceProjectId"),
        field="sourceProjectId",
        stage="onedev_pr_get",
    )
    source_branch = _require_branch_field(
        pr.get("sourceBranch"), field="sourceBranch", stage="onedev_pr_get"
    )
    target_branch = _require_branch_field(
        pr.get("targetBranch"), field="targetBranch", stage="onedev_pr_get"
    )
    _assert_pr_identity(
        pr,
        request_id=request_id,
        pr_number=pr_number,
        target_project_id=target_project_id,
        source_project_id=source_project_id,
        source_branch=source_branch,
        target_branch=target_branch,
    )

    target_project_path = project
    if source_project_id == target_project_id:
        source_project_path = target_project_path
    else:
        source_project_path = _project_path_for_id(
            onedev, source_project_id, label="source"
        )

    target_url = _clone_url_for_project(
        target_project_path, base_url=base_url, adapters=adapters
    )
    source_url = _clone_url_for_project(
        source_project_path, base_url=base_url, adapters=adapters
    )
    # Target uses configured remote name (usually origin from bare clone).
    # Cross-project sources use a deterministic per-project remote name so
    # successive PRs from different sources do not collide on a fixed
    # "source" remote. Tip/fetch still prefer direct trusted URLs.
    target_remote = repository.remote or "origin"
    if normalize_remote_url(source_url) == normalize_remote_url(target_url):
        source_remote = target_remote
    else:
        source_remote = remote_name_for_project(source_project_path)

    if adapters.git_repository is not None:
        git = adapters.git_repository
    else:
        repo_path = resolve_repository_path(
            repository, project, repo_override=repo_override
        )
        repo_path = _ensure_local_repo(
            repo_path,
            clone_url=target_url,
            allow_fetch=fetch_ok,
            git_executable=git_bin,
            timeout_s=git_timeout_s,
            network_env=network_env or None,
            repo_override=repo_override is not None,
            tls_policy=tls_policy,
        )
        git = GitRepository(
            GitRepoConfig(
                path=repo_path,
                git_executable=git_bin,
                timeout_s=git_timeout_s,
            )
        )
        try:
            # Validate/create remotes when present; tip/fetch still use URLs.
            git.ensure_remote_url(target_remote, target_url, create=True)
            if source_remote != target_remote:
                git.ensure_remote_url(source_remote, source_url, create=True)
        except GitError as exc:
            raise LiveReviewError(
                "trusted remote identity check failed ({0})".format(
                    _format_cause(exc)
                ),
                stage="remote_identity",
                cause=exc,
            ) from exc

    review = resolve_verified_review_input(
        onedev,
        git,
        project=project,
        pr_number=pr_number,
        source_url=source_url,
        target_url=target_url,
        target_project_id=target_project_id,
        source_project_id=source_project_id,
        source_branch=source_branch,
        target_branch=target_branch,
        request_id=request_id,
        pr=pr,
        allow_fetch=fetch_ok,
        network_env=network_env or None,
        tls_policy=tls_policy,
    )

    source_context = None
    if getattr(source_tools, "enabled", False):
        # ImmutableSourceContext requires the Git client's identity
        # type; the diagnostics CommitIdentity is a different class
        # and would fail its isinstance check on every live run.
        from oar.source_context import (
            ImmutableSourceContext,
            SourceContextError,
            SourceLimits,
        )

        try:
            source_context = ImmutableSourceContext(
                git,
                CommitIdentity(
                    source_sha=review.source_sha,
                    target_sha=review.target_sha,
                    merge_base_sha=review.merge_base_sha,
                ),
                limits=SourceLimits(
                    max_result_bytes=max(
                        32768, int(source_tools.max_output_bytes)
                    )
                ),
            )
        except Exception as exc:
            raise LiveReviewError(
                "immutable source context is unavailable for the "
                "verified review identity ({0})".format(
                    _format_cause(exc)
                ),
                stage="source_tools",
                cause=exc if isinstance(exc, BaseException) else None,
            ) from exc

    if adapters.llm_client is not None:
        llm = adapters.llm_client
    else:
        try:
            llm = build_openai_client(
                selected.model,
                config.tls,
                environ=env,
                opener=adapters.llm_opener,
            )
        except ConfigError as exc:
            raise LiveReviewError(
                str(exc), stage="llm_credentials", cause=exc
            ) from exc

    try:
        if skills is None:
            skills = getattr(config, "skills", None)
        provider = _build_knowledge_provider(
            knowledge,
            selected,
            skills,
            extra_system=extra_system or "",
        )
    except (KnowledgeError, SkillError, ConfigError, ValueError, OSError) as exc:
        raise LiveReviewError(
            "knowledge setup failed ({0})".format(_format_cause(exc)),
            stage="knowledge",
            cause=exc,
        ) from exc

    from oar.config import unified_reserve_for

    reserve = unified_reserve_for(selected.model, knowledge)
    sha_provider = LsRemoteShaProvider(
        onedev,
        git,
        request_id=request_id,
        expected_pr_number=pr_number,
        expected_target_project_id=target_project_id,
        expected_source_project_id=source_project_id,
        expected_source_branch=source_branch,
        expected_target_branch=target_branch,
        source_url=source_url,
        target_url=target_url,
        network_env=network_env or None,
        tls_policy=tls_policy,
    )  # type: ShaProvider
    transport = OneDevCommentTransport(
        onedev,
        resolve_request_id=lambda _project, _number: request_id,
    )
    inline_cfg = getattr(
        getattr(config, "publication", None), "inline_comments", None
    )
    inline_enabled = bool(getattr(inline_cfg, "enabled", False))
    inline_max = getattr(inline_cfg, "max_comments", 20)
    verified_contract = getattr(inline_cfg, "verified_contract", None)

    def _publish_freshness(report):
        # type: (ReviewReport) -> None
        source, target = sha_provider.current_shas(review)
        if source != review.source_sha or target != review.target_sha:
            raise LiveReviewError(
                "source or target SHA moved during publication",
                stage="publish.stale_check",
            )

    def _publish_identity():
        # type: () -> int
        return OneDevPublishIdentity(onedev).resolve_authenticated_user_id()

    publisher = CommentPublisher(
        transport,
        dry_run=not publish,
        known_secrets=tuple(known_secrets),
        navigation_base_url=base_url,
        allow_http=allow_http,
        inline_enabled=inline_enabled,
        inline_max_comments=inline_max if isinstance(inline_max, int) else 20,
        onedev_client=onedev if inline_enabled else None,
        request_id=request_id if inline_enabled else None,
        project_id=target_project_id if inline_enabled else None,
        freshness_check=_publish_freshness if publish else None,
        identity_check=_publish_identity if publish else None,
        verified_contract=verified_contract if inline_enabled else None,
        inline_server=base_url if inline_enabled else "",
    )
    links = getattr(getattr(config, "feedback", None), "web_links", {})
    engine = ReviewEngine(
        llm,
        feedback_origin=(links["origin"] if links.get("verified") is True
                         and links.get("server") == base_url
                         and links.get("project") == review.project else ""),
        memory_config=config if publish and getattr(
            getattr(config, "feedback", None), "memory_prs", None) else None,
        knowledge=provider,
        publisher=publisher if publish else None,
        sha_provider=sha_provider if publish else None,
        identity_resolver=(
            OneDevPublishIdentity(onedev) if publish else None
        ),
        context_limit_tokens=selected.model.context_limit_tokens,
        max_context_length=selected.model.max_context_length,
        server_context_limit=selected.model.server_context_limit,
        output_reserve_tokens=reserve,
        safety_margin_tokens=knowledge.safety_margin_tokens,
        safety_margin_ratio=selected.model.safety_margin_ratio,
        known_secrets=tuple(known_secrets),
        debug=bool(debug),
        extra_system=extra_system or "",
        telemetry=telemetry,
        capability=capability,
        on_reasoning=on_reasoning,
        tool_protocol=tool_protocol or "none",
        max_output_tokens=selected.model.max_output_tokens,
        recovery=getattr(
            getattr(config, "review", None), "recovery", None
        ),
        # #80: trusted server identity is the configured OneDev base
        # URL; profile comes from trusted profile resolution.
        server_id=base_url,
        profile_id=profile_id or "",
        source_tools=source_tools,
        source_context=source_context,
    )
    report = engine.run(
        review,
        model=selected.alias,
        run_id=run_id,
        publish=publish,
    )
    # #81: persist the published run identity/originals/publication
    # outcome in the local feedback store when trusted config enables
    # it. Registration failure is a visible local diagnostic on the
    # report and never changes the review/publication outcome.
    feedback_cfg = getattr(config, "feedback", None)
    if feedback_cfg is not None and getattr(feedback_cfg, "enabled", False):
        from oar.compat import replace as _replace
        from oar.feedback_store import FeedbackStore, register_report_run

        if not report.published and (
            str(getattr(report, "publication_outcome", "") or "")
            != "ambiguous"
        ):
            # Dry-run / definitely-unpublished: do not even open the
            # store -- opening creates or migrates the SQLite file,
            # which would be a write in a no-writes run.
            report = _replace(
                report, feedback_registration="skipped:not-published"
            )
            return report
        try:
            forbidden = []
            knowledge_root = getattr(knowledge, "root", None)
            if knowledge_root:
                forbidden.append(knowledge_root)
            for root in tuple(getattr(skills, "roots", ()) or ()):
                forbidden.append(root)
            from oar.config import resolve_feedback_store_path

            with FeedbackStore(
                resolve_feedback_store_path(config),
                max_store_bytes=feedback_cfg.max_store_bytes,
                forbidden_roots=forbidden,
            ) as store:
                status = register_report_run(store, report)
        except Exception as exc:  # independent of review outcome
            status = "failed:{0}".format(
                getattr(exc, "code", type(exc).__name__)
            )
        report = _replace(report, feedback_registration=status)
    return report
