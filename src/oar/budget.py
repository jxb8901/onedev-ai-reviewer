"""Adaptive per-request context budget (OAR-29 / ADR-012).

Chooses the smallest integer context C >= base (context_length) such that
P + O + ceil(C * r) <= C, bounded by max_context_length. Ceiling and
margin use Decimal-derived integer arithmetic (no binary-float paths).
No tiered expansion, extra LLM calls, retries, persistent state, config
mutation or model switching. Local context limits are never sent to the
gateway.
"""

from __future__ import print_function

import math
from decimal import ROUND_CEILING, Decimal
from typing import Any, Dict, Optional, Tuple, Union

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
    margin_tokens: int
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
            "margin_tokens": self.margin_tokens,
            "expanded": self.expanded,
            "fits": self.fits,
            "pruned_optional": self.pruned_optional,
            "mandatory_overflow": self.mandatory_overflow,
        }


def _ratio_decimal(ratio):
    # type: (Union[int, float, Decimal]) -> Decimal
    """Normalize ratio via Decimal(str(...)) to avoid binary float noise."""
    if isinstance(ratio, Decimal):
        return ratio
    return Decimal(str(ratio))


def margin_tokens(context_tokens, safety_margin_ratio):
    # type: (int, Union[int, float, Decimal]) -> int
    """ceil(C * r) with Decimal ROUND_CEILING."""
    if (
        isinstance(context_tokens, bool)
        or not isinstance(context_tokens, int)
        or context_tokens < 0
    ):
        raise BudgetConfigError("context_tokens must be a non-negative integer")
    ratio = _ratio_decimal(safety_margin_ratio)
    if ratio < 0 or ratio >= 1:
        raise BudgetConfigError(
            "safety_margin_ratio must be a finite number in [0, 1)"
        )
    return int(
        (Decimal(context_tokens) * ratio).to_integral_value(
            rounding=ROUND_CEILING
        )
    )


def ceil_div_exact(numer, denom):
    # type: (int, Decimal) -> int
    """ceil(numer / denom) for positive numer and positive Decimal denom."""
    if (
        isinstance(numer, bool)
        or not isinstance(numer, int)
        or numer < 0
    ):
        raise BudgetConfigError("numerator must be a non-negative integer")
    if not isinstance(denom, Decimal) or denom <= 0:
        raise BudgetConfigError("denominator must be a positive Decimal")
    return int(
        (Decimal(numer) / denom).to_integral_value(rounding=ROUND_CEILING)
    )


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
        or not isinstance(safety_margin_ratio, (int, float, Decimal))
        or (
            isinstance(safety_margin_ratio, float)
            and not math.isfinite(safety_margin_ratio)
        )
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
    floor_margin = margin_tokens(context_length, safety_margin_ratio)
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


def choose_effective_context(estimated_input, output_reserve, ratio, base, cap):
    # type: (int, int, Union[int, float, Decimal], int, int) -> Tuple[int, bool, bool, int]
    """Return (C, expanded, fits_within_cap, margin).

    C = max(base, ceil((P+O)/(1-r))) when r < 1, then capped. Verify
    P + O + ceil(C*r) <= C with Decimal ceilings when fits.
    """
    if (
        isinstance(estimated_input, bool)
        or not isinstance(estimated_input, int)
        or estimated_input < 0
    ):
        raise BudgetConfigError("estimated_input must be a non-negative int")
    ratio_d = _ratio_decimal(ratio)
    p_plus_o = estimated_input + output_reserve
    if ratio_d == 0:
        needed = max(base, p_plus_o)
    else:
        needed = max(base, ceil_div_exact(p_plus_o, Decimal(1) - ratio_d))
    expanded = needed > base
    if needed > cap:
        margin = margin_tokens(cap, ratio_d)
        return cap, expanded, False, margin
    # Exact boundary verification with the same Decimal margin.
    margin = margin_tokens(needed, ratio_d)
    if p_plus_o + margin > needed:
        # Should be rare with Decimal; bump within cap until exact.
        while needed < cap:
            needed += 1
            expanded = needed > base
            margin = margin_tokens(needed, ratio_d)
            if p_plus_o + margin <= needed:
                return needed, expanded, True, margin
        margin = margin_tokens(cap, ratio_d)
        return cap, True, False, margin
    return needed, expanded, True, margin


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
    effective, expanded, fits, margin = choose_effective_context(
        estimated_input_tokens, output_reserve, ratio, base, cap
    )
    mandatory_overflow = (not fits) and pruned_optional
    return AdaptiveBudgetResult(
        context_length=base,
        max_context_length=cap,
        server_context_limit=server,
        safety_margin_ratio=ratio,
        output_reserve_tokens=output_reserve,
        estimated_input_tokens=estimated_input_tokens,
        effective_context=effective,
        margin_tokens=margin,
        expanded=expanded,
        fits=fits,
        pruned_optional=pruned_optional,
        mandatory_overflow=mandatory_overflow,
    )


def capacity_at_cap(
    context_length,  # type: int
    max_context_length=None,  # type: Optional[int]
    server_context_limit=None,  # type: Optional[int]
    safety_margin_ratio=0.15,  # type: float
    output_reserve_tokens=1,  # type: int
    already_used=0,  # type: int
):
    # type: (...) -> int
    """Standalone selection room at the operator cap (not the floor base).

    Effective context is chosen after selection; premature planning against
    ``already_used`` alone must not shrink the selectable pool below the
    cap capacity.
    """
    base, cap, _server, ratio, output_reserve = validate_budget_limits(
        context_length,
        max_context_length=max_context_length,
        server_context_limit=server_context_limit,
        safety_margin_ratio=safety_margin_ratio,
        output_reserve_tokens=output_reserve_tokens,
    )
    _ = base
    if (
        isinstance(already_used, bool)
        or not isinstance(already_used, int)
        or already_used < 0
    ):
        raise BudgetConfigError("already_used must be a non-negative integer")
    margin = margin_tokens(cap, ratio)
    return max(0, cap - output_reserve - margin - already_used)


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
