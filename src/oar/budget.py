"""Adaptive per-request context budget (OAR-29 / ADR-012).

Chooses the smallest integer context C >= base (context_length) such that
P + O + ceil(C * r) <= C, bounded by max_context_length. No tiered
expansion, extra LLM calls, retries, persistent state, config mutation or
model switching. Local context limits are never sent to the gateway.
"""

from __future__ import print_function

import math
from typing import Any, Dict, Optional, Tuple

from oar.compat import dataclass


class BudgetConfigError(ValueError):
    """Invalid adaptive budget configuration."""


@dataclass(frozen=True)
class AdaptiveBudgetResult(object):
    """Diagnostics for one adaptive budget decision."""

    context_length: int
    max_context_length: int
    server_context_limit: Optional[int]
    safety_margin_ratio: float
    output_reserve_tokens: int
    estimated_input_tokens: int
    effective_context: int
    expanded: bool
    fits: bool
    pruned_optional: bool
    mandatory_overflow: bool

    def public_dict(self):
        # type: () -> Dict[str, Any]
        return {
            "context_length": self.context_length,
            "max_context_length": self.max_context_length,
            "server_context_limit": self.server_context_limit,
            "safety_margin_ratio": self.safety_margin_ratio,
            "output_reserve_tokens": self.output_reserve_tokens,
            "estimated_input_tokens": self.estimated_input_tokens,
            "effective_context": self.effective_context,
            "expanded": self.expanded,
            "fits": self.fits,
            "pruned_optional": self.pruned_optional,
            "mandatory_overflow": self.mandatory_overflow,
        }


def validate_budget_limits(
    context_length,  # type: int
    max_context_length=None,  # type: Optional[int]
    server_context_limit=None,  # type: Optional[int]
    safety_margin_ratio=0.15,  # type: float
    output_reserve_tokens=1,  # type: int
):
    # type: (...) -> Tuple[int, int, Optional[int], float, int]
    """Validate and normalize adaptive budget configuration."""
    if (
        isinstance(context_length, bool)
        or not isinstance(context_length, int)
        or context_length <= 0
    ):
        raise BudgetConfigError("context_length must be a positive integer")
    if max_context_length is None:
        max_context_length = context_length
    if (
        isinstance(max_context_length, bool)
        or not isinstance(max_context_length, int)
        or max_context_length <= 0
    ):
        raise BudgetConfigError("max_context_length must be a positive integer")
    if max_context_length < context_length:
        raise BudgetConfigError(
            "max_context_length must be >= context_length"
        )
    if server_context_limit is not None:
        if (
            isinstance(server_context_limit, bool)
            or not isinstance(server_context_limit, int)
            or server_context_limit <= 0
        ):
            raise BudgetConfigError(
                "server_context_limit must be a positive integer or null"
            )
        if max_context_length > server_context_limit:
            raise BudgetConfigError(
                "max_context_length must be <= server_context_limit"
            )
    if (
        isinstance(safety_margin_ratio, bool)
        or not isinstance(safety_margin_ratio, (int, float))
        or not math.isfinite(float(safety_margin_ratio))
        or not 0.0 <= float(safety_margin_ratio) < 1.0
    ):
        raise BudgetConfigError(
            "safety_margin_ratio must be a finite number in [0, 1)"
        )
    if (
        isinstance(output_reserve_tokens, bool)
        or not isinstance(output_reserve_tokens, int)
        or output_reserve_tokens <= 0
    ):
        raise BudgetConfigError(
            "output_reserve_tokens must be a positive integer"
        )
    # Base input budget must remain positive after reserves at the floor.
    floor_margin = int(math.ceil(context_length * float(safety_margin_ratio)))
    if context_length - output_reserve_tokens - floor_margin <= 0:
        raise BudgetConfigError(
            "context_length leaves no positive base input budget after "
            "output reserve and safety margin"
        )
    return (
        context_length,
        max_context_length,
        server_context_limit,
        float(safety_margin_ratio),
        output_reserve_tokens,
    )


def _ceil_div(numer, denom):
    # type: (int, float) -> int
    """Exact ceiling for positive numer / denom using integer arithmetic."""
    if denom <= 0:
        raise BudgetConfigError("denominator must be positive")
    # Use Decimal-free exact approach: ceil(a/b) for float b via math.ceil.
    return int(math.ceil(float(numer) / float(denom)))


def choose_effective_context(estimated_input, output_reserve, ratio, base, cap):
    # type: (int, int, float, int, int) -> Tuple[int, bool, bool]
    """Return (C, expanded, fits_within_cap).

    C = max(base, ceil((P+O)/(1-r))) when r < 1, then capped. Verify
    P + O + ceil(C*r) <= C when fits.
    """
    if (
        isinstance(estimated_input, bool)
        or not isinstance(estimated_input, int)
        or estimated_input < 0
    ):
        raise BudgetConfigError("estimated_input must be a non-negative int")
    p_plus_o = estimated_input + output_reserve
    if ratio == 0:
        needed = max(base, p_plus_o)
    else:
        needed = max(base, _ceil_div(p_plus_o, 1.0 - ratio))
    expanded = needed > base
    if needed > cap:
        # Still report the capped value for diagnostics; caller decides.
        return cap, expanded, False
    # Exact boundary verification.
    margin = int(math.ceil(needed * ratio))
    if p_plus_o + margin > needed:
        # Rare float edge: bump by one within cap.
        needed += 1
        if needed > cap:
            return cap, True, False
        expanded = needed > base
        margin = int(math.ceil(needed * ratio))
        if p_plus_o + margin > needed:
            return cap, expanded, False
    return needed, expanded, True


def plan_adaptive_budget(
    estimated_input_tokens,  # type: int
    context_length,  # type: int
    max_context_length=None,  # type: Optional[int]
    server_context_limit=None,  # type: Optional[int]
    safety_margin_ratio=0.15,  # type: float
    output_reserve_tokens=16000,  # type: int
    pruned_optional=False,  # type: bool
):
    # type: (...) -> AdaptiveBudgetResult
    """Compute one adaptive budget plan for an already-planned LLM call."""
    base, cap, server, ratio, output_reserve = validate_budget_limits(
        context_length,
        max_context_length=max_context_length,
        server_context_limit=server_context_limit,
        safety_margin_ratio=safety_margin_ratio,
        output_reserve_tokens=output_reserve_tokens,
    )
    effective, expanded, fits = choose_effective_context(
        estimated_input_tokens, output_reserve, ratio, base, cap
    )
    mandatory_overflow = (not fits) and pruned_optional
    if not fits and not pruned_optional:
        # Caller should prune optional and retry; mark as not fitting yet.
        mandatory_overflow = False
    return AdaptiveBudgetResult(
        context_length=base,
        max_context_length=cap,
        server_context_limit=server,
        safety_margin_ratio=ratio,
        output_reserve_tokens=output_reserve,
        estimated_input_tokens=estimated_input_tokens,
        effective_context=effective,
        expanded=expanded,
        fits=fits,
        pruned_optional=pruned_optional,
        mandatory_overflow=mandatory_overflow and not fits,
    )


def unified_output_reserve(max_output_tokens, reasoning_reserve_tokens):
    # type: (int, int) -> int
    """Single output+reasoning reserve used by knowledge and the engine."""
    if (
        isinstance(max_output_tokens, bool)
        or not isinstance(max_output_tokens, int)
        or max_output_tokens <= 0
    ):
        raise BudgetConfigError("max_output_tokens must be a positive integer")
    if (
        isinstance(reasoning_reserve_tokens, bool)
        or not isinstance(reasoning_reserve_tokens, int)
        or reasoning_reserve_tokens < 0
    ):
        raise BudgetConfigError(
            "reasoning_reserve_tokens must be a non-negative integer"
        )
    total = max_output_tokens + reasoning_reserve_tokens
    if total <= 0:
        raise BudgetConfigError("combined output reserve must be positive")
    return total
