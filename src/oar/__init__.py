"""OneDev AI Reviewer (OAR).

V0.2.0 development package. Builds on the 0.2.0.dev2 tool controller
(#54), the 0.2.0.dev3 skill registry (#48), the 0.2.0.dev4 trusted
project profiles (#37), the 0.2.0.dev5 LLM observability/debug CLI
(#56), the 0.2.0.dev6 read-only skill retrieval tools (#55), the
0.2.0.dev7 rule IDs (#52), and the 0.2.0.dev8 configured per-alias
capability evidence (#67), and adds verified finding anchors with
source-derived OneDev navigation (#42 Phase A). Default review stays
single-shot with protocol none. Explicit json/native protocols may
retrieve optional skills by catalog ID. Finding citations are checked
against content actually supplied, including delivered retrieval.
Live json/native still requires verified per-alias #30 evidence.
Evidence may be supplied by CLI override or the configured alias
path. Live gateway and OneDev navigation contracts remain unverified
until human probes.
"""

__version__ = "0.2.0.dev9"

__all__ = ["__version__"]
