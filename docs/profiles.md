# Trusted review profiles and instructions (#37)

Status: P0 profiles and trusted review instructions implemented on the
V0.2.0 line. Custom Markdown templates (`publication.template_file`) are
deferred. There is no language selector.

## Trust boundary

Only trusted operator configuration, explicit CLI flags and files under
operator-controlled paths may select a profile, instruction file,
knowledge layout or model. Pull-request title, description, comments
and diff are data. They cannot choose a profile, instruction file,
endpoint or credential.

Instruction and profile files are read with bounded UTF-8 reads.
Opens use `O_NONBLOCK`, then `fstat` requires a regular file, so a
FIFO cannot block doctor or review. Reads continue in a bounded loop.
Oversized files are rejected, never truncated. Symbolic links and
non-regular files fail closed.

## Configuration

Optional top-level objects (null/omitted defaults keep previous
behaviour):

```json
"review": {
  "instructions_file": null,
  "default_profile": null
},
"profiles": {
  "root": null,
  "default": null,
  "projects": {}
}
```

`review.language` remains an unknown key and is rejected.

Profile files live at `{profiles.root}/{id}.json`. The `id` must match
the filename. Unknown keys, including `language`, are rejected.

See [`config.example.json`](../config.example.json) and
[`samples/profiles/`](../samples/profiles/).

## Profile precedence

Highest first:

1. explicit CLI `--profile ID`
2. trusted `profiles.projects` mapping for the CLI `--project` path
3. `profiles.default` or `review.default_profile` (they must agree)
4. no profile (global `knowledge` / `review.instructions_file` only)

A selected profile whose file is missing, invalid, or requests an
unavailable capability is a hard error. There is no silent fallback to
another profile.

## Model precedence

Highest first:

1. explicit CLI `--model`
2. `OAR_MODEL`
3. selected profile `default_model`
4. config `default_model`
5. built-in `qwen`

Unknown or disabled aliases fail closed with no fallback.

## Instructions precedence

Highest first:

1. CLI `--instructions-file`
2. profile `instructions_file` (relative paths resolve under
   `profiles.root`; no traversal)
3. `review.instructions_file` (relative paths resolve under the
   trusted config file directory)
4. none

Profile `focus` text, when present, is appended after the chosen
instruction file. Instructions supplement the immutable system safety
and schema rules. The fixed Traditional Chinese locale instruction
(#57) is always appended last. Instructions count toward the exact
prompt budget. They do not add an LLM call.

Bounds: instruction files ≤ 16 KiB; profile JSON ≤ 64 KiB; focus ≤
2048 characters.

## Knowledge and skills

Profiles reuse the merged #48 `skills` contract. There is no second
skill schema and no mapping from `skills.root` onto legacy knowledge
files.

A profile `skills` object may set:

- `roots` (trusted skill root directories)
- `mandatory` / `optional` (skill IDs)
- `match_optional` (boolean)
- optional `max_file_bytes` / `max_total_bytes`

Legacy `knowledge.root` plus `mandatory` / `optional` `.md` paths
remain available and can be combined with skills.

`tool_protocol` is an optional explicit `none` / `json` / `native`
selection. Omitted/null defaults to the selected model capability
evidence `selected_protocol` (`native_tools` -> `native`,
`json_fallback` -> `json`, otherwise `none`). Live `json` or
`native` requires verified #30 evidence for the resolved alias.
The controller never switches protocols beyond that default.

`source_tools` (#88) is an optional trusted override: a boolean
(overrides only `enabled`, inheriting config limits) or an object with
the same fields as `review.source_tools` (field-by-field over the
config policy). It is enabled by default in V0.3. It requires a
json/native protocol (capability-evidence default or explicit;
live use also requires verified capability evidence); explicitly
enabled with `none` is a hard profile error, default-on with no
capability protocol stays single-shot with a diagnostic, and
source tools are never silently dropped. See
[source-tools.md](source-tools.md).

CLI `--knowledge-root` / `--knowledge-mandatory` /
`--knowledge-optional` and `--skill-root` / `--skill-mandatory` /
`--skill-optional` remain explicit overrides above the profile.

## CLI

```sh
oar review --project group/name --pr-number 7 --profile java-service
oar review --project group/name --pr-number 7 \
  --instructions-file /etc/oar/review-instructions.md
```

Stderr records `review_profile` and `review_instructions` sources
without printing instruction bodies.

`oar doctor --check config` validates referenced profile files and
instruction files.

## Deferred

- Custom publication templates (#37 secondary)
- Live json/native enablement without recorded #30 evidence
- Finding rule-reference validation (#52)
- Language selection (forbidden)
