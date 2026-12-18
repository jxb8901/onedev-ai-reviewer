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
import shutil
import sys
import tempfile
from oar.compat import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence, Tuple

from oar.clients.git import (
    BareCacheLayout,
    GitError,
    GitRepoConfig,
    GitRepository,
    build_onedev_clone_url,
    clone_bare,
    normalize_remote_url,
    path_looks_like_git_repo,
    write_askpass_script,
)
from oar.clients.onedev import (
    OneDevClient,
    OneDevClientConfig,
    OneDevCredentials,
    OneDevError,
    extract_commit_identity,
)
from oar.clients.onedev_probe import ENV_BASE_URL, ENV_TOKEN, ENV_USER
from oar.config import (
    Config,
    ConfigError,
    KnowledgeConfig,
    RepositoryConfig,
    SelectedModel,
)
from oar.knowledge import (
    ContextBudget,
    FileKnowledgeProvider,
    KnowledgeError,
    KnowledgeSpec,
)
from oar.llm import build_openai_client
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


def _format_cause(exc):
    # type: (BaseException) -> str
    """Actionable redacted cause text (coordinate with #32; no secrets)."""
    parts = [type(exc).__name__]
    msg = str(exc).strip()
    if msg:
        cleaned = " ".join(msg.split())
        if len(cleaned) > 240:
            cleaned = cleaned[:240] + "…"
        parts.append(cleaned)
    stage = getattr(exc, "stage", None)
    if isinstance(stage, str) and stage:
        parts.append("stage={0}".format(stage))
    http_status = getattr(exc, "http_status", None)
    if isinstance(http_status, int) and not isinstance(http_status, bool):
        parts.append("http_status={0}".format(http_status))
    return ": ".join(parts) if len(parts) > 1 else parts[0]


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


class LsRemoteShaProvider(object):
    """Re-read authoritative tips via ls-remote immediately before publish."""

    def __init__(
        self,
        git,  # type: GitRepository
        *,
        source_ref,  # type: str
        target_ref,  # type: str
        source_remote,  # type: str
        target_remote,  # type: str
        source_url,  # type: str
        target_url,  # type: str
        network_env=None,  # type: Optional[Mapping[str, str]]
    ):
        # type: (...) -> None
        self._git = git
        self._source_ref = source_ref
        self._target_ref = target_ref
        self._source_remote = source_remote
        self._target_remote = target_remote
        self._source_url = source_url
        self._target_url = target_url
        self._network_env = network_env

    def current_shas(self, review):
        # type: (ReviewInput) -> Tuple[str, str]
        try:
            source = self._git.ls_remote(
                self._source_ref,
                remote=self._source_remote,
                url=self._source_url,
                network_env=self._network_env,
            )
            target = self._git.ls_remote(
                self._target_ref,
                remote=self._target_remote,
                url=self._target_url,
                network_env=self._network_env,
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
    remote,  # type: str
    fetch_ref=None,  # type: Optional[str]
    network_env=None,  # type: Optional[Mapping[str, str]]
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
    try:
        if fetch_ref:
            git.fetch_refs(
                remote,
                ["+{0}:refs/remotes/{1}/{2}".format(
                    fetch_ref,
                    remote,
                    fetch_ref.split("/")[-1],
                )],
                network_env=network_env,
            )
        else:
            git.fetch_refs(remote, network_env=network_env)
    except GitError as exc:
        raise LiveReviewError(
            "controlled fetch failed while resolving {0} {1} ({2})".format(
                what, display, _format_cause(exc)
            ),
            stage="fetch",
            cause=exc,
        ) from exc
    if not git.commit_exists(sha):
        # Fetch by object id as a last controlled attempt.
        try:
            git.fetch_refs(
                remote,
                [sha],
                network_env=network_env,
            )
        except GitError as exc:
            raise LiveReviewError(
                "{0} commit {1} still missing after controlled fetch ({2})".format(
                    what, display, _format_cause(exc)
                ),
                stage="git_missing_commit",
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
    remote,  # type: str
    url,  # type: str
    network_env,  # type: Optional[Mapping[str, str]]
    what,  # type: str
):
    # type: (...) -> str
    try:
        return git.ls_remote(
            ref, remote=remote, url=url, network_env=network_env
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
    source_remote,  # type: str
    target_remote,  # type: str
    allow_fetch=False,  # type: bool
    network_env=None,  # type: Optional[Mapping[str, str]]
):
    # type: (...) -> Tuple[ReviewInput, int, str, str, str, str]
    """Resolve PR via OneDev metadata + authoritative ls-remote tips.

    Returns
    ``(review_input, request_id, source_ref, target_ref, source_remote, target_remote)``.
    """
    try:
        project_id = onedev.get_project_id(project)
        pr_row = onedev.find_pull_request_by_number(
            project, pr_number, expected_project_id=project_id
        )
        request_id = int(pr_row["id"])
        pr = onedev.get_pull_request(request_id)
        if pr.get("number") != pr_number:
            raise LiveReviewError(
                "pull request number mismatch after resolve",
                stage="onedev_pr_get",
            )
        if pr.get("targetProjectId") != project_id:
            raise LiveReviewError(
                "pull request target project mismatch after resolve",
                stage="onedev_pr_get",
            )
        # Historical candidates retained for diagnostics only — not tips.
        updates = onedev.get_pull_request_updates(request_id)
        extract_commit_identity(pr, updates, expected_request_id=request_id)
    except OneDevError as exc:
        raise LiveReviewError(
            "OneDev identity resolve failed ({0})".format(_format_cause(exc)),
            stage=getattr(exc, "stage", "onedev") or "onedev",
            cause=exc,
        ) from exc

    target_branch = pr.get("targetBranch")
    source_branch = pr.get("sourceBranch")
    if not isinstance(target_branch, str) or not target_branch.strip():
        raise LiveReviewError(
            "pull request targetBranch is missing; cannot ls-remote current "
            "target tip",
            stage="onedev_pr_get",
        )
    if not isinstance(source_branch, str) or not source_branch.strip():
        raise LiveReviewError(
            "pull request sourceBranch is missing; cannot ls-remote current "
            "source tip",
            stage="onedev_pr_get",
        )
    target_ref = _branch_ref(target_branch)
    source_ref = _branch_ref(source_branch)

    source = _authoritative_tip(
        git,
        ref=source_ref,
        remote=source_remote,
        url=source_url,
        network_env=network_env,
        what="source",
    )
    target = _authoritative_tip(
        git,
        ref=target_ref,
        remote=target_remote,
        url=target_url,
        network_env=network_env,
        what="target",
    )

    source = _ensure_commit(
        git,
        source,
        what="source",
        allow_fetch=allow_fetch,
        remote=source_remote,
        fetch_ref=source_ref,
        network_env=network_env,
    )
    target = _ensure_commit(
        git,
        target,
        what="target",
        allow_fetch=allow_fetch,
        remote=target_remote,
        fetch_ref=target_ref,
        network_env=network_env,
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
    return (
        review,
        request_id,
        source_ref,
        target_ref,
        source_remote,
        target_remote,
    )


def _build_knowledge_provider(knowledge, selected):
    # type: (KnowledgeConfig, SelectedModel) -> Optional[FileKnowledgeProvider]
    if knowledge.root is None:
        return None
    from oar.config import unified_reserve_for

    reserve = unified_reserve_for(selected.model, knowledge)
    spec = KnowledgeSpec(
        root=Path(knowledge.root),
        mandatory=knowledge.mandatory,
        optional=knowledge.optional,
        max_file_bytes=knowledge.max_file_bytes,
        max_total_bytes=knowledge.max_total_bytes,
    )
    budget = ContextBudget(
        context_limit_tokens=selected.model.context_limit_tokens,
        output_reserve_tokens=reserve,
        safety_margin_tokens=knowledge.safety_margin_tokens,
        already_used_bytes=0,
        max_context_length=selected.model.max_context_length,
        server_context_limit=selected.model.server_context_limit,
        safety_margin_ratio=selected.model.safety_margin_ratio,
    )
    return FileKnowledgeProvider(spec=spec, budget=budget)


def run_live_review(
    *,
    project,  # type: str
    pr_number,  # type: int
    config,  # type: Config
    selected,  # type: SelectedModel
    knowledge,  # type: KnowledgeConfig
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

    known_secrets = []  # type: list
    if selected.model.api_key_env:
        try:
            secret = selected.model.secret_from_env(env)
        except ConfigError as exc:
            raise LiveReviewError(
                str(exc), stage="llm_credentials", cause=exc
            ) from exc
        if secret:
            known_secrets.append(secret)
    token = (env.get(ENV_TOKEN) or "").strip()
    user = (env.get(ENV_USER) or "").strip()
    if token:
        known_secrets.append(token)

    askpass_dir = None  # type: Optional[str]
    network_env = dict(adapters.network_env or {})
    try:
        if token and user and "GIT_ASKPASS" not in network_env:
            askpass_dir = tempfile.mkdtemp(prefix="oar-git-askpass-")
            _script, ask_env = write_askpass_script(
                Path(askpass_dir), username=user, password=token
            )
            network_env.update(ask_env)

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

        # Resolve PR project ids / paths early for clone URLs + remotes.
        try:
            target_project_id = onedev.get_project_id(project)
            pr_row = onedev.find_pull_request_by_number(
                project, pr_number, expected_project_id=target_project_id
            )
            request_id_preview = int(pr_row["id"])
            pr_preview = onedev.get_pull_request(request_id_preview)
        except OneDevError as exc:
            raise LiveReviewError(
                "OneDev PR resolve failed ({0})".format(_format_cause(exc)),
                stage=getattr(exc, "stage", "onedev") or "onedev",
                cause=exc,
            ) from exc

        source_project_id = pr_preview.get("sourceProjectId", target_project_id)
        try:
            source_project_id = int(source_project_id)
        except (TypeError, ValueError):
            source_project_id = target_project_id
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
        target_remote = repository.remote or "origin"
        source_remote = (
            target_remote
            if normalize_remote_url(source_url) == normalize_remote_url(target_url)
            else "source"
        )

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
            )
            git = GitRepository(
                GitRepoConfig(
                    path=repo_path,
                    git_executable=git_bin,
                    timeout_s=git_timeout_s,
                )
            )
            try:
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

        (
            review,
            request_id,
            source_ref,
            target_ref,
            source_remote,
            target_remote,
        ) = resolve_verified_review_input(
            onedev,
            git,
            project=project,
            pr_number=pr_number,
            source_url=source_url,
            target_url=target_url,
            source_remote=source_remote,
            target_remote=target_remote,
            allow_fetch=fetch_ok,
            network_env=network_env or None,
        )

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
            provider = _build_knowledge_provider(knowledge, selected)
        except (KnowledgeError, ConfigError, ValueError, OSError) as exc:
            raise LiveReviewError(
                "knowledge setup failed ({0})".format(_format_cause(exc)),
                stage="knowledge",
                cause=exc,
            ) from exc

        from oar.config import unified_reserve_for

        reserve = unified_reserve_for(selected.model, knowledge)
        sha_provider = LsRemoteShaProvider(
            git,
            source_ref=source_ref,
            target_ref=target_ref,
            source_remote=source_remote,
            target_remote=target_remote,
            source_url=source_url,
            target_url=target_url,
            network_env=network_env or None,
        )  # type: ShaProvider
        transport = OneDevCommentTransport(
            onedev,
            resolve_request_id=lambda _project, _number: request_id,
        )
        publisher = CommentPublisher(
            transport,
            dry_run=not publish,
            known_secrets=tuple(known_secrets),
        )
        engine = ReviewEngine(
            llm,
            knowledge=provider,
            publisher=publisher if publish else None,
            sha_provider=sha_provider if publish else None,
            context_limit_tokens=selected.model.context_limit_tokens,
            max_context_length=selected.model.max_context_length,
            server_context_limit=selected.model.server_context_limit,
            output_reserve_tokens=reserve,
            safety_margin_tokens=knowledge.safety_margin_tokens,
            safety_margin_ratio=selected.model.safety_margin_ratio,
            known_secrets=tuple(known_secrets),
        )
        return engine.run(
            review,
            model=selected.alias,
            run_id=run_id,
            publish=publish,
        )
    finally:
        if askpass_dir is not None:
            shutil.rmtree(askpass_dir, ignore_errors=True)
