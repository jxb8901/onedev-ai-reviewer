# OneDev AI Reviewer (OAR)
Lightweight, memory-aware and knowledge-aware AI code reviewer for self-hosted OneDev.

**Status:** V0.1.0 development. CLI bootstrap, OneDev REST client/probe (`onedev-probe`), local Git merge-base diff (`git-diff`), LLM gateway interface/mock with `doctor` probe, trusted configuration/model aliases, structured diagnostics (`diagnostics-demo`), structured review result validation (`validate-result`), basic knowledge loader/context budget (`knowledge-load`), a minimal dry-run review engine (`review`, mock LLM), and an advisory PR summary publisher with model attribution (library; mock transport only, not yet wired into the CLI); not yet a working live reviewer. Live gateway protocol is unverified.

Python CLI for native Linux, initially targeting OneDev 16.5.8 Community and configurable enterprise LLM gateways. No Docker, database or agent framework. Advisory review only; humans merge.

V1 goals: external knowledge, shared PR memory, bounded read-only source expansion, requirement review, model aliases (including qwen and deepseek), model attribution, chunked reviews and offline installation.

- [Architecture baseline](docs/architecture.md)
- [Architecture decisions](docs/adr/README.md)
- [Roadmap](docs/roadmap.md)
- [OneDev API probe notes](docs/onedev-api.md) (provisional; unverified internally)
- [Git repository access](docs/git-access.md)
- [LLM gateway adapter](docs/llm-gateway.md)
- [Configuration & model aliases](docs/configuration.md) (sample: `config.example.json`, fictional endpoint)
- [Structured diagnostics](docs/diagnostics.md)
- [Review result validation](docs/review-result.md)
- [Knowledge loader & context budget](docs/knowledge.md) (samples: `samples/knowledge/`)
- [Review engine](docs/review-engine.md) (dry-run default; mock evidence only)
- [PR summary publisher](docs/publisher.md) (advisory Markdown, dry-run default; mock transport only)
- [Development epic](https://github.com/jxb8901/onedev-ai-reviewer/issues/1)
- [Contributor instructions](AGENTS.md)

Public repository: synthetic examples only. Never commit internal code, knowledge, credentials, gateway addresses, actual API payloads or review history. Runtime does not depend on GitHub or public internet. Apache-2.0.

## Development

Python 3.10+ (provisional, pending deployment checks), standard library only; no runtime dependencies.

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
PYTHONPATH=src python3 -m oar review --help
```

Live OneDev probing (internal host only; never commit credentials or real
payloads) is documented in [docs/onedev-api.md](docs/onedev-api.md).

Or install the `oar` console script. Offline installation requires
pre-provisioned build tooling in the environment: pip, setuptools>=61 and a
compatible wheel build backend/tooling as required by the installed
setuptools. With those already present and no network access:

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

Probe the LLM adapter (mock/simulated only; there is no live transport
until the gateway protocol is verified, and `--llm live` fails closed):

```sh
PYTHONPATH=src python3 -m oar doctor
PYTHONPATH=src python3 -m oar doctor --config config.example.json --model qwen
PYTHONPATH=src python3 -m oar diagnostics-demo --scenario failed
PYTHONPATH=src python3 -m oar validate-result --fixture empty-completed
PYTHONPATH=src python3 -m oar knowledge-load \
  --root samples/knowledge --mandatory always.md --optional style.md
```

Run one synthetic mock review (dry-run; nothing is published):

```sh
PYTHONPATH=src python3 -m oar review --project group/name --pr-number 7 \
  --source-sha <40-hex> --target-sha <40-hex> --merge-base-sha <40-hex> \
  --diff-file synthetic.patch --changed-path app.py --diff-complete
```

(`--diff-complete` is caller-supplied synthetic evidence, explicitly
unverified; without it the review is INCOMPLETE.)
