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
- built-in rename detection (`-M`) only
- `core.hooksPath=/dev/null` so repository hooks never run
- no working-tree checkout of reviewed SHAs

Binary paths are detected via `--numstat` (`-` placeholders) and marked on
`FileChange.binary`. Oversized unified diffs set `truncated=True` and must be
treated as incomplete coverage (architecture V0.1).

## Bare cache interface

`BareCacheLayout` declares the future `/data/oar/.../cache/<project>` bare
repo layout. V0.1 does **not** clone, fetch, mirror, or evict. Callers still
pass an existing repository path into `GitRepository`.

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
