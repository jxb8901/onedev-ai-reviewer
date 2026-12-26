# Git repository access (OAR-04)

Local, read-only Git adapter for advisory review. Uses the host `git`
executable against an already-available clone (worktree or bare). Does **not**
talk to OneDev object storage (ADR-016).

## Identity

Review identity is always explicit:

| Field | Meaning |
|---|---|
| `source_sha` | PR head / source commit (full object id after resolve) |
| `target_sha` | Target-branch tip at review time |
| `merge_base_sha` | `git merge-base target source` |

Checkout `HEAD` is never treated as source. Missing commits fail closed with
stage `resolve_commit` or `merge_base` (shallow clones without a common
ancestor fail at `merge_base`).

## Diff

Diff is **merge-base → source** (`git diff <merge-base> <source>`), with:

- `--no-ext-diff` and empty `diff.external` / `diff.textconv`
- `--no-textconv`
- built-in rename detection (`-M`) only (same setting for name-status,
  numstat, and unified diff)
- `-c diff.ignoreSubmodules=none` so local config cannot shrink coverage
- `core.hooksPath=/dev/null` so repository hooks never run
- `GIT_NO_REPLACE_OBJECTS=1` and `GIT_NO_LAZY_FETCH=1`
- partial/promisor clones rejected at open
- multiple merge bases fail closed (ambiguous identity)
- no working-tree checkout of reviewed SHAs
- concurrent bounded stdout/stderr under a whole-command deadline

Binary paths are detected via `--numstat` (`-` placeholders) and marked on
`FileChange.binary`; unified diff uses `--binary` (patch body in-budget).
Oversized unified diffs set `truncated=True` (CLI exit 1) and must be treated
as incomplete coverage (architecture V0.1). Nonzero git failures are never
returned as a successful truncated diff.

## Bare cache + authoritative tips (#33)

`BareCacheLayout` maps OneDev project paths under `repository.root`. When
`repository.allow_fetch` / `--fetch` is enabled and the mapped path is
missing, live review performs a locked `git clone --bare` from the trusted
OneDev clone URL. Reuse thereafter. Network Git preserves `HOME` /
`XDG_CONFIG_HOME` / `SSH_AUTH_SOCK` so the operator's `credential.helper`
and SSH agent apply; REST tokens are never injected as `GIT_ASKPASS`.

Git HTTPS TLS (#74) follows the trusted `tls.onedev` policy, scoped to
the exact configured OneDev origin per subprocess
(`git -c http.<origin>.*` plus exact-URL `http.<url>.*` pins for
sslVerify/sslCAInfo/sslCipherList/followRedirects, identity
`url.<url>.insteadOf` rewrites, and a read-only effective-config
preflight via `git config --get-urlmatch`): verification
on by default, custom CA supported, explicit approved `verify=false`
or security level only with warnings, never an automatic downgrade or
insecure retry, and no HTTP fallback. The same policy applies to
`ls-remote`, bare clone, controlled fetch and publish freshness
checks; local diff/blob reads are unaffected and SSH transport is
unchanged. Redirects from the scoped origin are refused and submodule
recursion is disabled so the policy cannot leak to other remotes,
redirects or submodules; an HTTPS remote on any other origin fails
closed. Global/system/repository Git config and OS crypto policy are
never mutated. The preflight fails closed when path/user-specific
config or an `insteadOf` rewrite would change the effective policy
or transport URL, or when user/repository CA/cipher settings would
substitute for an unset `tls.onedev` value (system-scope OS policy
is allowed); set `tls.onedev.ca_file`/`security_level` explicitly
instead. Failures report stage, exit status, command, safe
remote/ref and a bounded sanitized stderr excerpt classified as TLS /
authentication / authorization / DNS / connectivity / timeout /
missing-ref / unknown; credentials and URL userinfo never appear.
`oar doctor --check git --project <path>` runs the same read-only
`ls-remote` path as an explicit opt-in probe (never in the default
suite, no LLM calls, no writes).

Authoritative source/target tips use **`git ls-remote`** against trusted
URLs for `refs/heads/<sourceBranch>` and `refs/heads/<targetBranch>`
(OneDev `projects/{id}/branches` is 404 on 16.5.8). Local remote-tracking
refs alone are never treated as current. Cross-project PRs use
deterministic per-project remote names (or direct URL fetch) with URL
identity checks. Publish re-reads PR metadata and refuses retargeted
project/branch identity. `--repo` overrides the local path but still
validates remote identity.

## CLI

```sh
PYTHONPATH=src python3 -m oar git-diff \
  --repo /path/to/clone \
  --source <source_sha> \
  --target <target_sha>
```

Prints a sanitized summary (SHA lengths, change counts, paths, truncation).
Use `--show-diff` only on synthetic fixtures; do not paste enterprise diffs
into the public repository.

## Safety

- Never executes reviewed code, hooks, or build specs from the repository.
- PR content and SHAs are data; credentials and `git` path come from trusted
  configuration only.
- `read_blob` refuses symlinks (`mode 120000`) and validates
  repository-relative paths (no `..`, no absolute paths).

## Immutable source context (#86, 0.3.0.dev1)

`oar.source_context.ImmutableSourceContext` is the read-only source
adapter for later V0.3 source tools (#87/#88). It is bound at
construction to one already-verified `GitRepository` and one captured
`CommitIdentity`: the source/target/merge-base ids must be full object
ids of existing commits in that repository, and the captured
merge-base must be the unique merge-base of the captured target and
source. After construction a caller can name only the explicit `old`
side (merge-base commit) or `new` side (source commit), a
repository-relative path and an optional 1-based line range. Refs,
short SHAs, `HEAD`, branch names, remote URLs, filesystem paths and
working-tree content are never accepted or read; there is no
checkout, fetch, cache, index or write.

Paths and tree entries are validated before any blob read: traversal,
absolute/drive/`~` paths, empty/`.` segments, option-injection or
pathspec-magic prefixes, backslashes, control characters and `.git`
segments are denied without rewriting the path. Every ancestor entry
must be a tree; symlink, gitlink/submodule, directory and other
non-regular entries (including symlink/gitlink ancestors) are denied.
Regular files (including executable mode) are read by full blob id
via `cat-file` only after a header size check against the bounded
limit; binary content (NUL), non-UTF-8 encoding and oversized files
are bounded denials. Glob characters in file names are matched with
the existing literal pathspec.

Results distinguish `complete`, `absent` (path or requested lines not
present at the approved commit), `denied` (stable reason code,
sanitized fixed message) and `truncated` (result line/byte cap cut at
a line boundary; a single line over the byte cap returns no partial
fragment). Returned content carries shared evidence identity — side,
full commit SHA, path, returned line range and `sha256:` content
digest — plus whole-file digest and total line/byte counts, for
#87/#88 citation and re-verification. Public result mappings exclude
raw source text, internal repository paths, stderr and credentials.

All subprocesses reuse the trusted Git client internals above
(argv-only, scrubbed environment, hooks/replace-objects/lazy-fetch
disabled, bounded stdout/stderr) with a per-read overall deadline:
sequential subprocesses (including the two `cat-file` header calls)
share one monotonic deadline and receive only the remaining time,
and decode/slice post-processing is checked against the same
deadline, so timeouts cannot accumulate past the caller's bound.
The adapter performs only local object reads (`rev-parse`,
`merge-base`, `ls-tree`, `cat-file`) and starts no network operation,
so the #74 TLS policy is neither needed nor bypassed. No LLM or
#87 registers the bounded tools and #88 wires them into live review
behind trusted policy, enabled by default in V0.3 (see below).

## Bounded source tools and source-aware review (#87/#88, 0.3.0.dev3/dev5)

`oar.source_tools.build_source_tool_registry` registers
`get_file_content`, `list_files` and `search_code` on the shared
read-only tool registry (#54) over the #86 immutable source context.
Tree enumeration uses one bounded `ls-tree -r -l -z --full-tree` local
object read per call (literal pathspec prefix only); when the stdout
budget is exceeded only complete records are returned and the result
is explicitly truncated. Search reads blobs by full object id under
the context file-size limit and the trusted entry/byte scan budgets.
See [source-tools.md](source-tools.md) for exact contracts, bounds
and truncation/omission semantics. #88 wires the tools into live
review only when trusted `review.source_tools` / profile
`source_tools` policy enables them (enabled by default in V0.3)
under json/native (capability-evidence default protocol or explicit
profile selection) with verified live capability; the immutable
context is constructed from the verified review identity and any
mismatch fails closed before LLM calls or writes.
