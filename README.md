# OneDev AI Reviewer (OAR)
Lightweight, memory-aware and knowledge-aware AI code reviewer for self-hosted OneDev.

**Status:** V0.3.0 development delta 6 (`0.3.0.dev6`, issue #89 integrated regression and versioned offline delivery preparation, stacked on #88/`0.3.0.dev5` source-aware review after #86/`0.3.0.dev1`, #80/`0.3.0.dev2`, #87/`0.3.0.dev3` bounded source tools and #81/`0.3.0.dev4` authorized feedback collection; human acceptance pending). This integrated-regression delivery allocates the next unused immutable dev version and is **not** RC1: RC1 is allocated only after this delta merges, all development gates pass on the delivered clean commit, and the cumulative matrix in the dev6 guide is reconciled; #90 human acceptance remains separate and RC preparation does not authorize GA. No normal CI artifact is an operator package, and no real API/gateway acceptance is claimed. Trusted `review.source_tools` / profile `source_tools` (enabled by default in V0.3; set `enabled: false` to preserve V0.2 behaviour) exposes the #87 read-only source tools through the existing #54/#55 controller alongside skill tools under json/native with verified live capability; `tool_protocol` defaults to the selected model capability evidence `selected_protocol` when a profile omits it, explicit profile selection wins, default-on with no capability protocol stays single-shot with a diagnostic, and explicitly enabled with `none` fails closed. The complete verified diff and mandatory instructions/skills are supplied first; related classes, callers, tests and config may be inspected at the fixed old merge-base / new source commits without claiming full-repository review. Only actually delivered evidence enters the source manifest (commit/path/range/digest, no raw source), finding `source_refs` must match it exactly, and related unchanged source supports rationale only, never the finding location or inline anchor. Trusted `feedback` config (enabled by default in V0.3, SQLite store defaulting to `feedback.sqlite3` beside the config file; set `enabled: false` to opt out) enables a local owner-only SQLite store persisting review_runs/findings/feedback/missed_findings with publication identity/outcome, checkpoints and audit; published runs register automatically with failure independent of the review outcome, while a dry-run does not open, create or migrate the store; the default/relative store path is normalized to an absolute path beside the config file (including a relative or cwd `--config`), so review and `oar feedback` share one store. Explicit `oar feedback sync` collects `/oar-feedback` comments only from a project-scoped numeric user-ID allowlist and fails closed until an operator-verified OneDev comment contract for the exact server/version is recorded (live 16.5.8 collection not yet claimed); attested `oar feedback import` is the provenance-recorded fallback, with counts-only `stats` and explicit retention `prune`. Edits, deletions, revocations and conflicts stay append-only/auditable, never silent last-writer-wins; no LLM calls and no knowledge edits. The V0.2.0 line remains release candidate 2 (`0.2.0-rc2`, issues #74/#75/#76/#77/#79/#51; human acceptance pending). RC2 fixes the RC1 acceptance blocker where live review failed at Git `ls-remote` on TLS while REST used the configured policy: Git HTTPS now uses the same trusted `tls.onedev` verify/CA/security-level settings, scoped per subprocess to the exact OneDev origin, with classified sanitized diagnostics and an opt-in `doctor --check git` probe. It also clarifies coverage semantics (missing external context alone is not incomplete; structured coverage reason/limitations; validated partial findings stay local-only), resolves finding anchors deterministically from verbatim evidence with verified file-only fallback, accepts uppercase Rule IDs such as `SQL-001` with exact case-sensitive identity, and adds bounded review recovery (#79: trusted `review.recovery`, enabled by default with one shared retry for eligible malformed/incomplete/output-length/transient-HTTP failures, cumulative budgets, at most one publication). RC1 remains immutable. Integrates the #54 tool controller, #48 skill registry, #37 trusted profiles, #56 LLM observability, #55 skill retrieval, #52 rule IDs with validated finding references, #67 optional per-alias configured capability evidence, #42 Phase A verified finding anchors with source-derived code navigation, #49 human-only knowledge suggestions, and optional #43 native inline comments behind `publication.inline_comments`. Live CLI review (`oar review --project … --pr-number … --repo …`) resolves identity via OneDev+Git, uses the OpenAI-compatible adapter and adaptive budget, and publishes the advisory summary only with explicit `--publish` (dry-run default). Inline writes stay off unless enabled in trusted config with an operator-verified contract for the actual server and version; otherwise publication stays summary-only. Synthetic mock review remains separate and never publishes to OneDev. Recovery makes no extra LLM call unless an eligible failure consumes the bounded allowance. Enterprise OneDev/gateway contracts are unverified until human probes; no live Git TLS success is claimed from synthetic tests.

Python CLI for native Linux, initially targeting OneDev 16.5.8 Community and configurable enterprise LLM gateways. No Docker, database or agent framework. Advisory review only; humans merge.

V1 goals: external knowledge, shared PR memory, bounded read-only source expansion, requirement review, model aliases (including qwen and deepseek), model attribution, chunked reviews and offline installation.

- [Architecture baseline](docs/architecture.md)
- [Architecture decisions](docs/adr/README.md)
- [Roadmap](docs/roadmap.md)
- [OneDev API probe notes](docs/onedev-api.md) (provisional; unverified internally)
- [Git repository access](docs/git-access.md)
- [LLM gateway adapter](docs/llm-gateway.md)
- [Configuration & model aliases](docs/configuration.md) (sample: `config.example.json`, fictional endpoint)
- [Structured diagnostics](docs/diagnostics.md) (#56 review telemetry on stderr)
- [Review result validation](docs/review-result.md)
- [Knowledge loader & context budget](docs/knowledge.md) (samples: `samples/knowledge/`)
- [Skill registry, catalog and manifest](docs/skills.md) (samples: `samples/skills/`)
- [Knowledge suggestions](docs/suggestions.md) (#49; human edits only)
- [Human feedback identity & protocol](docs/feedback-evolution.md) (#80 stable run/finding IDs, `/oar-feedback`; collection is #81)
- [Trusted profiles and review instructions](docs/profiles.md) (samples: `samples/profiles/`)
- [Review engine](docs/review-engine.md) (live project+PR or synthetic mock; dry-run default)
- [Bounded tool controller](docs/tools.md) (tool protocol defaults to model capability evidence; json/native may retrieve skills/source)
- Skill retrieval uses catalog IDs only (`get_skill` / `get_reference`, #55)
- [PR summary publisher](docs/publisher.md) (advisory Markdown; live CLI `--publish` wired)
- [Offline installation](docs/install.md)
- [Acceptance (mock vs real)](docs/acceptance.md)
- [Troubleshooting](docs/troubleshooting.md)
- [Development epic](https://github.com/jxb8901/onedev-ai-reviewer/issues/1)
- [Contributor instructions](AGENTS.md)

Public repository: synthetic examples only. Never commit internal code, knowledge, credentials, gateway addresses, actual API payloads or review history. Runtime does not depend on GitHub or public internet. Apache-2.0.

## Development

Python 3.6.8+ (approved RHEL 8.10 baseline; see #29), standard library only; no runtime dependencies.

Run from a checkout without installing:

```sh
PYTHONPATH=src python3 -m oar --help
PYTHONPATH=src python3 -m oar --version
PYTHONPATH=src python3 -m oar onedev-probe --help
PYTHONPATH=src python3 -m oar git-diff --help
PYTHONPATH=src python3 -m oar doctor --help
PYTHONPATH=src python3 -m oar diagnostics-demo --help
PYTHONPATH=src python3 -m oar validate-result --help
PYTHONPATH=src python3 -m oar knowledge-load --help
PYTHONPATH=src python3 -m oar skill-catalog --help
PYTHONPATH=src python3 -m oar skill-load --help
PYTHONPATH=src python3 -m oar review --help
```

Live OneDev probing (internal host only; never commit credentials or real
payloads) is documented in [docs/onedev-api.md](docs/onedev-api.md).

Preferred offline path for operators: build/install the Linux tar.gz
(see [docs/install.md](docs/install.md)):

```sh
SOURCE_COMMIT="$(git rev-parse HEAD)" python3 packaging/build_offline_tarball.py
# extract dist/oar-*-linux.tar.gz, then:
./install.sh
oar doctor
```

From a checkout you can also install the `oar` console script. That path
requires pre-provisioned build tooling (pip, setuptools>=61 and a
compatible wheel backend). With those already present and no network
access:

```sh
python3 -m pip install --no-build-isolation --no-deps --no-index .
oar --help
oar --version
```

`--no-index` forbids contacting a package index; `--no-build-isolation`
uses the pre-provisioned setuptools instead of downloading build
dependencies, and `--no-deps` skips dependency resolution (there are no
runtime dependencies).

Run the offline test suite:

```sh
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

Host doctor (prerequisites, config, LLM; OneDev skipped without
credentials). LLM probe defaults to **live** (fails closed /
`mode=unverified` until #13). Offline/CI must pass `--llm mock`:

```sh
PYTHONPATH=src python3 -m oar doctor --llm mock
PYTHONPATH=src python3 -m oar doctor --llm mock \
  --config config.example.json --model qwen
# Opt-in live capability probe (#30); consumes tokens; not a V0.1 gate.
# PYTHONPATH=src python3 -m oar doctor --model qwen --probe-capabilities \
#   --config "$OAR_CONFIG"
PYTHONPATH=src python3 -m oar diagnostics-demo --scenario failed
PYTHONPATH=src python3 -m oar validate-result --fixture empty-completed
PYTHONPATH=src python3 -m oar knowledge-load \
  --root samples/knowledge --mandatory always.md --optional style.md
```

Run one synthetic mock review (`--mode mock`; dry-run; nothing is published):

```sh
PYTHONPATH=src python3 -m oar review --mode mock \
  --project group/name --pr-number 7 \
  --source-sha <40-hex> --target-sha <40-hex> --merge-base-sha <40-hex> \
  --diff-file samples/acceptance/synthetic.patch \
  --changed-path app.py --diff-complete
```

(`--diff-complete` is caller-supplied synthetic evidence, explicitly
unverified; without it the review is INCOMPLETE. Synthetic `--publish`
is refused. Review mode defaults to **live**.)

Live review shape (trusted clone or `repository.root` + OneDev/gateway
credentials; dry-run default; enterprise contracts unverified until #13).
Authoritative tips use `git ls-remote` on PR `sourceBranch` /
`targetBranch`. Optional `--fetch` / `repository.allow_fetch` enables
automatic bare clone and controlled fetch of required objects:

```sh
PYTHONPATH=src python3 -m oar review \
  --project group/name --pr-number 128 \
  --repo /path/to/trusted/clone \
  --config /etc/oar/config.json --model deepseek
# Explicit OneDev comment (after SHA recheck):
PYTHONPATH=src python3 -m oar review \
  --project group/name --pr-number 128 \
  --repo /path/to/trusted/clone \
  --config /etc/oar/config.json --model deepseek --publish
```
