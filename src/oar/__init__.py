"""OneDev AI Reviewer (OAR).

V0.3.0 development package (0.3.0.dev3, issue #87, on the v0.3.0
integration branch after 0.3.0.dev1/#86 and 0.3.0.dev2/#80 stable
finding identity and human feedback protocol): adds bounded
read-only source tools
(get_file_content/list_files/search_code) on the shared tool registry
over the immutable source context, with truthful truncation/
continuation, explicit binary/omitted/denied reporting and serialized
output framing bounds.  Library-level only; live-review wiring is
#88.  Builds on the V0.2.0 line and the 0.2.0.dev2 tool controller
(#54), the 0.2.0.dev3 skill registry (#48), the 0.2.0.dev4 trusted
project profiles (#37), the 0.2.0.dev5 LLM observability/debug CLI
(#56), the 0.2.0.dev6 read-only skill retrieval tools (#55), the
0.2.0.dev7 rule IDs (#52), the 0.2.0.dev8 configured per-alias
capability evidence (#67), the 0.2.0.dev9 verified finding anchors
(#42 Phase A), and the 0.2.0.dev10 human-only knowledge suggestions
(#49), and adds optional native inline code-comment publication
(#43 Phase B) behind trusted ``publication.inline_comments``
settings. Default review stays single-shot with protocol none.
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

__version__ = "0.3.0.dev3"

__all__ = ["__version__"]
