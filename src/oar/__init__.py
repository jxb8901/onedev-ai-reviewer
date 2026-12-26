"""OneDev AI Reviewer (OAR).

V0.3.0 development package (0.3.0.dev6, #89 integrated
regression and versioned offline delivery preparation, stacked
on 0.3.0.dev5/#88 source-aware review after 0.3.0.dev1/#86,
0.3.0.dev2/#80, 0.3.0.dev3/#87 bounded source tools and
0.3.0.dev4/#81 authorized feedback collection; not RC1). Builds on the V0.2.0 line and the 0.2.0.dev2 tool controller
(#54), the 0.2.0.dev3 skill registry (#48), the 0.2.0.dev4 trusted
project profiles (#37), the 0.2.0.dev5 LLM observability/debug CLI
(#56), the 0.2.0.dev6 read-only skill retrieval tools (#55), the
0.2.0.dev7 rule IDs (#52), the 0.2.0.dev8 configured per-alias
capability evidence (#67), the 0.2.0.dev9 verified finding anchors
(#42 Phase A), and the 0.2.0.dev10 human-only knowledge suggestions
(#49), and adds optional native inline code-comment publication
(#43 Phase B) behind trusted ``publication.inline_comments``
settings. Source tools and feedback/SQLite are enabled by
default in V0.3 (explicit ``enabled: false`` opts out); the tool
protocol defaults to model capability evidence, default-on with
no capability protocol degrades to single-shot with a diagnostic,
and explicitly enabled source tools with protocol ``none`` fail
closed.
Suggestions target skill IDs and approved reference IDs and never
write knowledge. Inline writes stay disabled unless the operator
enables them and records an operator-verified contract for the
actual server and version. Live
json/native still requires verified per-alias #30 evidence. Live
gateway, navigation, suggestion and Code Comment contracts remain
unverified until human probes. RC2 (#74) aligns Git HTTPS subprocess
TLS with the trusted OneDev policy, scoped to the exact origin, and
adds classified sanitized Git diagnostics plus an opt-in doctor Git
remote/ref check.
"""

__version__ = "0.3.0.dev6"

__all__ = ["__version__"]
