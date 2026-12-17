# OneDev AI Reviewer (OAR)
Lightweight, memory-aware and knowledge-aware AI code reviewer for self-hosted OneDev.

**Status:** planning / V0.1.0 development. Not yet a working reviewer.

Python CLI for native Linux, initially targeting OneDev 16.5.8 Community and configurable enterprise LLM gateways. No Docker, database or agent framework. Advisory review only; humans merge.

V1 goals: external knowledge, shared PR memory, bounded read-only source expansion, requirement review, model aliases (including qwen and deepseek), model attribution, chunked reviews and offline installation.

- [Architecture baseline](docs/architecture.md)
- [Architecture decisions](docs/adr/README.md)
- [Roadmap](docs/roadmap.md)
- [Development epic](https://github.com/jxb8901/onedev-ai-reviewer/issues/1)
- [Contributor instructions](AGENTS.md)

Public repository: synthetic examples only. Never commit internal code, knowledge, credentials, gateway addresses, actual API payloads or review history. Runtime does not depend on GitHub or public internet. Apache-2.0.
