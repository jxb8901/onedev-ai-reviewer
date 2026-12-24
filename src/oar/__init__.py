"""OneDev AI Reviewer (OAR).

V0.2.0 development package. Builds on the 0.2.0.dev2 tool controller
(#54), the 0.2.0.dev3 skill registry (#48), the 0.2.0.dev4 trusted
project profiles (#37), the 0.2.0.dev5 LLM observability/debug CLI
(#56), the 0.2.0.dev6 read-only skill retrieval tools (#55), the
0.2.0.dev7 rule IDs (#52), the 0.2.0.dev8 configured per-alias
capability evidence (#67), and the 0.2.0.dev9 verified finding
anchors (#42 Phase A), and adds human-only knowledge suggestions
(#49). Default review stays single-shot with protocol none.
Suggestions target skill IDs and approved reference IDs and never
write knowledge. Live json/native still requires verified per-alias
#30 evidence. Live gateway and OneDev navigation contracts remain
unverified until human probes.
"""

__version__ = "0.2.0.dev10"

__all__ = ["__version__"]
