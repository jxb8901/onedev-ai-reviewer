"""Live PR review orchestration (issue #33).

Wires existing OneDev, Git, OpenAI-compatible LLM, knowledge, ReviewEngine,
result validation, CommentPublisher and SHA recheck into one advisory live
review path. Synthetic/mock CLI evidence stays separate; this module never
publishes mock/simulated results to OneDev.

Enterprise OneDev and gateway contracts remain unverified until #13. Public
fixtures stay synthetic only.
"""

from __future__ import print_function

import os
import sys
from oar.compat import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence, Tuple

from oar.clients.git import GitError, GitRepoConfig, GitRepository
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
    """Optional injected clients for synthetic HTTP/Git acceptance tests.

    Production CLI leaves every field None and builds trusted clients.
    """

    onedev_client: Optional[Any] = None
    llm_client: Optional[Any] = None
    git_repository: Optional[Any] = None
    onedev_opener: Optional[Any] = None
    llm_opener: Optional[Any] = None


class OneDevShaProvider(object):
    """Re-read OneDev source/target tip candidates immediately before publish."""

    def __init__(self, client, request_id):
        # type: (Any, int) -> None
        self._client = client
        self._request_id = request_id

    def current_shas(self, review):
        # type: (ReviewInput) -> Tuple[str, str]
        try:
            pr = self._client.get_pull_request(self._request_id)
            updates = self._client.get_pull_request_updates(self._request_id)
            identity = extract_commit_identity(
                pr, updates, expected_request_id=self._request_id
            )
        except OneDevError as exc:
            raise LiveReviewError(
                "could not re-read pull request SHAs before publish",
                stage="publish.stale_check",
                cause=exc,
            ) from exc
        return (
            str(identity["source_tip_candidate"]),
            str(identity["target_tip_at_update_candidate"]),
        )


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


def resolve_verified_review_input(
    onedev,  # type: Any
    git,  # type: GitRepository
    *,
    project,  # type: str
    pr_number,  # type: int
):
    # type: (...) -> Tuple[ReviewInput, int]
    """Resolve PR identity via OneDev and verified merge-base diff via Git.

    Fail closed on missing/mismatched SHA evidence. Never checks out
    reviewed commits or runs repository hooks.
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
        updates = onedev.get_pull_request_updates(request_id)
        candidates = extract_commit_identity(
            pr, updates, expected_request_id=request_id
        )
    except OneDevError as exc:
        raise LiveReviewError(
            "OneDev identity resolve failed ({0})".format(type(exc).__name__),
            stage=getattr(exc, "stage", "onedev") or "onedev",
            cause=exc,
        ) from exc

    source_candidate = str(candidates["source_tip_candidate"])
    target_candidate = str(candidates["target_tip_at_update_candidate"])
    onedev_base = str(candidates["merge_base_candidate"])

    try:
        git_identity = git.resolve_identity(
            source_sha=source_candidate, target_sha=target_candidate
        )
        if git_identity.merge_base_sha != onedev_base:
            raise LiveReviewError(
                "OneDev baseCommitHash does not match git merge-base; "
                "refusing mismatched identity evidence",
                stage="identity_verify",
            )
        diff_result = git.diff_merge_base_to_source(
            source_sha=git_identity.source_sha,
            target_sha=git_identity.target_sha,
        )
    except GitError as exc:
        raise LiveReviewError(
            "Git identity/diff failed ({0})".format(type(exc).__name__),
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
    return review, request_id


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
    repo_path,  # type: Path
    config,  # type: Config
    selected,  # type: SelectedModel
    knowledge,  # type: KnowledgeConfig
    publish=False,  # type: bool
    allow_http=False,  # type: bool
    git_executable="git",  # type: str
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
    if token:
        known_secrets.append(token)

    if adapters.onedev_client is not None:
        onedev = adapters.onedev_client
    else:
        onedev = build_onedev_client(
            config,
            env,
            allow_http=allow_http,
            timeout_s=timeout_s,
            opener=adapters.onedev_opener,
        )

    if adapters.git_repository is not None:
        git = adapters.git_repository
    else:
        git = GitRepository(
            GitRepoConfig(
                path=repo_path,
                git_executable=git_executable,
                timeout_s=git_timeout_s,
            )
        )

    review, request_id = resolve_verified_review_input(
        onedev, git, project=project, pr_number=pr_number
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
            "knowledge setup failed ({0})".format(type(exc).__name__),
            stage="knowledge",
            cause=exc,
        ) from exc

    from oar.config import unified_reserve_for

    reserve = unified_reserve_for(selected.model, knowledge)
    sha_provider = OneDevShaProvider(onedev, request_id)  # type: ShaProvider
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
