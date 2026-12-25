# Knowledge loader & context budget (OAR-10)

Status: basic loader implemented with synthetic fixtures only. No live
model or OneDev calls. Enterprise knowledge stays outside the public
repository (samples under `samples/knowledge/` are fictional).

## Trust boundary

Only trusted operator configuration and explicit CLI flags select the
knowledge root and file lists. PR content cannot choose paths, expand
the root, or override budgets. The loader never executes Markdown,
follows shell instructions, or writes knowledge.

## Selection

Explicit paths only (V0.1 — no AI catalog selection):

- **mandatory** — must load completely or the review is `INCOMPLETE`
- **optional** — may be omitted when the remaining budget is tight;
  omissions are recorded with reasons (never silently dropped without
  a manifest entry)

Paths are **knowledge-root-relative** `.md` files. Absolute paths,
backslashes, `..` / `.` segments, empty segments, control characters,
non-`.md` names, and duplicates fail closed. Symlinks are rejected via
`openat` + `O_NOFOLLOW` + `fstat` (regular files only; no FIFO/device).
File bodies are read with a hard byte cap; oversized content is
**never truncated**.

## Context budget

Conservative planning without a tokenizer (same assumption as the
review engine: up to one token per byte). When a review is in scope,
selection uses the **same serialized prompt measurement**
(`measure_prompt_bytes`, including trusted operator instructions) and
the same `output_reserve_tokens` + `safety_margin_tokens` as the
engine, so optional items are omitted before an aggregate prompt
rejection.

Standalone `knowledge-load` (no review) uses:

```
available ≈ context_limit_tokens
          - output_reserve_tokens
          - safety_margin_tokens
          - already_used_bytes
```

Also capped by `max_total_bytes` / `max_file_bytes`. When
`context_limit_tokens` is unset, only the byte caps apply. Defaults:
output reserve `4096`, safety margin `512`, max file `64 KiB`, max
total `128 KiB`.

If mandatory knowledge cannot fit the remaining budget, the load
fails as incomplete. Optional files that do not fit are skipped with
`reason=budget` (or `oversized_file` / `missing` / `symlink` / …).
Selected/skipped reasons and estimates are recorded on the digest
manifest and surfaced on `oar review` stderr / the review report.

## Digest manifest

Each load produces a manifest of selected paths (byte length +
per-file SHA-256), skipped paths with reasons, overall content
digest (name+content+mandatory flag), and budget estimates. The
digest is not recoverable history.

## Config

Optional `knowledge` object in trusted JSON (see
[`config.example.json`](../config.example.json)):

| Field | Meaning |
|---|---|
| `root` | Absolute or operator path to the knowledge directory (`null` = unset) |
| `mandatory` / `optional` | Arrays of root-relative `.md` paths |
| `max_file_bytes` / `max_total_bytes` | Hard read/selection caps |
| `output_reserve_tokens` / `safety_margin_tokens` | Budget reserves |

`root` is required when any path list is non-empty.

## CLI

```sh
PYTHONPATH=src python3 -m oar knowledge-load \
  --root samples/knowledge \
  --mandatory always.md \
  --optional style.md

# Simulate an oversized diff consuming the budget (optional omitted):
PYTHONPATH=src python3 -m oar knowledge-load \
  --root samples/knowledge \
  --mandatory always.md \
  --optional style.md \
  --context-limit-tokens 9000 \
  --already-used-bytes 4000
```

Exit `0` on successful load (including optional omissions), `1` when
mandatory coverage is incomplete, `2` for usage/config/path errors.

`oar review` accepts `--knowledge-root`, `--knowledge-mandatory`, and
`--knowledge-optional` (layered on config) and records
selected/skipped counts on stderr.

## Limitations

- Skill directories, catalog metadata and the supply manifest are
  documented in [skills.md](skills.md) (#48). Legacy file lists remain
  supported. Profile selection of skill roots and IDs is #37. In-review
  retrieval by catalog ID is #55.
- No AI-assisted selection.
- Human-only knowledge suggestions (#49) target skill IDs and approved
  reference IDs after selection. See [suggestions.md](suggestions.md).
  OAR never writes knowledge.
- Context limit and token estimates are unverified against real
  gateway tokenizers.
- Real acceptance requires an internal knowledge root; public CI uses
  synthetic samples only.
