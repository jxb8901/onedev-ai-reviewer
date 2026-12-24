"""OneDev AI Reviewer (OAR).

V0.2.0 development package. Builds on the 0.2.0.dev2 tool controller
(#54), the 0.2.0.dev3 skill registry (#48), the 0.2.0.dev4 trusted
project profiles (#37), the 0.2.0.dev5 LLM observability/debug CLI
(#56), and the 0.2.0.dev6 read-only skill retrieval tools (#55), and
adds stable operator-defined rule IDs with validated finding
references (#52). Default review stays single-shot with protocol none.
Explicit json/native protocols may retrieve optional skills by catalog
ID. Finding citations are checked against content actually supplied,
including delivered retrieval. Live json/native still requires
verified per-alias #30 evidence. Live gateway contracts remain
unverified until human probes.
"""

__version__ = "0.2.0.dev7"

__all__ = ["__version__"]
