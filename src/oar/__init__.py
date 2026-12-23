"""OneDev AI Reviewer (OAR).

V0.2.0 development package. Builds on the 0.2.0.dev2 tool controller
(#54) and the 0.2.0.dev3 skill registry (#48). This package adds
trusted project profiles and bounded review instructions (#37).
Profiles select skill roots and IDs through the #48 registry.
Live review stays single-shot; native mode is not enabled.
Custom Markdown templates remain deferred. Live gateway contracts
remain unverified until human probes.
"""

__version__ = "0.2.0.dev4"

__all__ = ["__version__"]
