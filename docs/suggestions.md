# Knowledge suggestions (#49)

Status: structured advisory suggestions after skill/knowledge selection.
Synthetic fixtures only. Live OneDev rendering remains unverified.

## Behaviour

After trusted knowledge and skill selection, the same review completion
may include optional `knowledge_suggestions`. There is no extra LLM call
by default. Suggestions are advisory. A human decides whether to edit
skills or references. OAR never writes knowledge, never executes skill
assets, and never treats a suggestion as a finding or a merge signal.

Each suggestion requires:

| Field | Meaning |
|---|---|
| `id` | Stable suggestion identifier |
| `action` | `add`, `update` or `remove` |
| `target` | Approved skill ID, or `skill_id/reference_id` |
| `related_findings` | Finding IDs from the same result |
| `title` | Short human title |
| `proposed_content` | Proposed skill/reference text; empty for `remove` |
| `rationale` | Why a human might edit the skill |

Optional `rule_ids` preserve traceability. Citations must match rule
content actually supplied in that run, including delivered retrieval.
Related findings' rule citations are retained on the suggestion.

## Targets

Targets are catalog skill IDs and approved reference IDs, not filesystem
paths. Path traversal, absolute paths, Markdown filenames and executable
suffixes are rejected for that suggestion. `update`/`remove` require an
ID already approved in the run catalog. `add` may propose a new skill
ID, or a new reference under an approved skill. Executable payloads
such as shebang scripts are rejected. Catalog listing is approval of
the ID, not proof that the model understood the skill.

Invalid optional suggestions are isolated: the review keeps otherwise
valid findings, coverage gates and verdict, and records a bounded
sanitized rejection path with the original suggestion index. If no skill catalog was loaded, suggestions
are omitted rather than failing the review.

## Presentation

Finding text and knowledge suggestion headings, labels and action
display labels are Traditional Chinese (#57 / #49). Schema keys,
action enums, skill/rule/finding IDs, paths, code and literal excerpts
stay unchanged. Model-authored suggestion title, proposed content and
rationale are requested in Traditional Chinese in the same review
request. There is no language configuration and no extra LLM call.
Markdown/HTML is escaped. Findings, coverage, stale checks and
publication guards stay in place. Incomplete, failed or stale results
are not published as current.

## Non-goals

No automatic knowledge writes, no executable skills, no additional
default LLM call, no language selector, and no live OneDev claim.

Suggestion `rule_ids` follow the #77 rule ID contract
(`[A-Za-z][A-Za-z0-9_-]{0,63}`, exact case-sensitive identity);
suggestion targets (skill/reference IDs) remain lowercase-only.
