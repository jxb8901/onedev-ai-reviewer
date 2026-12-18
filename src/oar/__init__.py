"""OneDev AI Reviewer (OAR).

V0.1.0 foundation package. This release adds the CLI entry point, OneDev
REST client/probe (OAR-02), LLM gateway interface/mock plus OpenAI-
compatible adapter (OAR-03 / OAR-29), local Git merge-base diff access
(OAR-04), trusted configuration/model aliases (OAR-05), structured
diagnostics (OAR-06), review engine (OAR-07), structured review result
validation (OAR-08), PR summary publisher (OAR-09), basic knowledge
loader/context budget (OAR-10), offline packaging plus expanded host
doctor / automated acceptance (OAR-11), live CLI PR review wiring
(#33) with dry-run default and explicit publish, diagnostics/version
fixes (#32/#35), fixed Traditional Chinese + English review (#36/#39),
and uniquely versioned operator acceptance packages (#40).
"""

__version__ = "0.1.0.dev1"

__all__ = ["__version__"]
