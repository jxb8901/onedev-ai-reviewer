# Review skill registry, catalog and manifest (#48)

Status: trusted read-only skill directories, bounded catalog metadata,
deterministic mandatory loading, optional path/import selection, and a
SHA256 supply manifest. Optional in-review retrieval (`get_skill` /
`get_reference`) is **#55**. Profiles that select skill roots, IDs and
an explicit `tool_protocol` are **#37**.

This is **not** a claim of full Agent Skills compatibility. Metadata is
stdlib JSON.

## Trust boundary

Only trusted operator configuration and explicit CLI flags select skill
roots and IDs. PR content cannot choose roots, expand the catalog, or
override budgets. The registry never executes Markdown, follows shell
instructions, or writes skills. Scripts and other executable assets in a
skill directory fail closed.

## Layout

Each skill is a directory named with a stable ID:

```
<root>/<skill-id>/
  SKILL.md
  skill.json          # optional but recommended
  references/*.md     # optional
```

`skill.json` may set `id` (must match the directory), `description`,
`tags`, `match.paths`, `match.imports`, `references` (`id`, `path`,
`required`, `description`) and `rule_ids`. Unknown keys, duplicate IDs
and invalid IDs fail closed. Rule IDs are stable operator-defined
identifiers. Finding citations (#52) are validated against content
actually supplied in this run, not against catalog metadata alone.

A root may contain `README.md`. Other non-directory entries are rejected.
Symlinks are rejected.

## Selection

1. Catalog every skill under the trusted roots.
2. Always load mandatory skill IDs, their `SKILL.md`, and required
   references. Missing or oversized mandatory content is `INCOMPLETE`.
   Content is never truncated.
3. Optional IDs load as optional content when listed. If a skill has
   `match.paths` or `match.imports` and `match_optional` is true, it
   loads only when a changed path or added diff token matches.
4. An optional skill and its required references are selected
   atomically. If a required reference is missing, oversized, or does
   not fit, the whole optional group is omitted with a manifest reason.
5. Optional references are recorded as `deferred_retrieval` until an
   explicit json/native review retrieves them with `get_reference`.
6. Unselected catalog skills are recorded as `not_selected`.
7. Catalog metadata is supplied as the mandatory item
   `skills/catalog.json` (IDs, descriptions, tags, match rules and
   reference IDs). The model-facing catalog omits absolute operator
   roots, directory paths and content hashes; those stay on the local
   manifest.

Legacy `knowledge` file lists remain supported. When both are
configured, all mandatory knowledge and skill content is selected
before any optional content. Optional legacy files cannot exhaust the
shared budget ahead of a mandatory skill. When a review is in scope,
skill and combined provider estimates include trusted operator
instructions in `measure_prompt_bytes`.

Standalone AI catalog selection is not implemented; #55 retrieval
replaces that earlier POC.

## Manifest

Each load records:

- catalog metadata
- selected items with skill ID, reference ID, path, SHA256, byte length,
  mandatory flag, selection reason and rule IDs
- skipped items with reasons (`budget`, `no_match`, `missing`,
  `deferred_retrieval`, `not_selected`, …)
- overall content digest and estimated tokens (1 token ≈ 1 UTF-8 byte)
- `rule_digest` of the exact supplied skill/reference bodies that carry
  rule IDs (skill ID, reference ID, rule ID and SHA256 of the supplied
  body). Catalog listing is not supply.

`SkillKnowledgeProvider.record_supplied` appends dynamically supplied
content to the same manifest. Retrieval stages content as `retrieved`
and commits `supplied` after the following LLM completion succeeds.
A later size, budget, timeout or cancellation failure aborts only the
still-pending batch; earlier delivered skills stay supplied. Retrieval uses the run snapshot digest; changed
content is incomplete. Optional items pruned from the fitted prompt
are not reported as supplied unless a later delivered retrieval
returns them. Tool results record IDs, status, reason, SHA256 and
byte length. Public summaries and JSON omit skill bodies. Supplied
content is not treated as proof that the model understood the skill
(`understood` stays false on tool payloads).

Review attaches a mandatory `rules/supplied.json` item after optional
fitting. The attach budget measurement uses the review tool protocol,
so `json` and `native` prompts are measured with the tool system
instruction. If that item exceeds the prompt budget or a fixed
item/byte bound, the engine prunes the whole optional skill group,
including required references, and does not leave a skill body
without those references. A finding may cite a `rule_id` only when that skill's
`SKILL.md` body was supplied. Generic findings omit `rule_ids`; the
engine does not invent citations. Supplied coverage is not proof of
reasoning or compliance.

## Config (#37-compatible contract)

Optional `skills` object:

| Field | Meaning |
|---|---|
| `roots` | Trusted skill root directories (`[]` = unset). Later profiles select these roots. |
| `mandatory` / `optional` | Arrays of skill IDs |
| `match_optional` | Boolean, default `true` |
| `max_file_bytes` / `max_total_bytes` | Hard read/selection caps |

`roots` is required when any ID list is non-empty. Profiles must reuse
this contract rather than inventing a second skill-root schema.

## CLI

```sh
PYTHONPATH=src python3 -m oar skill-catalog --root samples/skills
PYTHONPATH=src python3 -m oar skill-load \
  --root samples/skills \
  --mandatory always-on \
  --optional python-style \
  --changed-path app.py
```

`oar review` accepts `--skill-root`, `--skill-mandatory` and
`--skill-optional` (layered on config).

## In-review retrieval (#55)

`get_skill` accepts `skill_id` only. `get_reference` accepts
`skill_id` and `reference_id` only. Both IDs must exist in the
trusted run catalog. The tools never accept filesystem paths, never
follow symlinks, and never write. Default review (protocol `none`)
does not offer these tools. A profile may explicitly select `json`
or `native`. If the model returns the final review JSON without a
tool call, the run stays single-shot.

## Limitations

- Finding rule references are validated against initially loaded and
  dynamically delivered skill/reference content. Catalog metadata,
  denied retrieval, and undelivered tool results are not supply.
- Live json/native retrieval still requires verified #30 evidence.
- Project profiles (#37) select skill roots and IDs; they do not
  change citation validation.
- Path globs use `fnmatch`; `**` is not a special recursive operator.
- Import matching searches added diff lines only; it does not parse
  source.
- Token estimates are unverified against real gateway tokenizers.
- Public CI uses synthetic samples only.
- After selection, optional advisory suggestions (#49) may target
  catalog skill IDs or approved `skill_id/reference_id` pairs. Humans
  edit skills; the engine never writes them. See
  [suggestions.md](suggestions.md).

## Rule ID case (#77)

Rule IDs match `[A-Za-z][A-Za-z0-9_-]{0,63}`: conventional uppercase
IDs such as `SQL-001` and `JAVA-001` are accepted, existing lowercase
IDs remain valid, and identity is exact and case-sensitive (never
normalized). Skill, profile and reference IDs remain lowercase-only.
Exact duplicate rule IDs and case-only collisions (for example
`SQL-001` with `sql-001`) within the loaded catalog are rejected with
diagnostics naming the skill and ID. Citations and suggestions must
copy the declared case exactly. Deployed knowledge is not rewritten
automatically; older builds reject uppercase rule IDs, so a downgrade
requires lowercase knowledge.
