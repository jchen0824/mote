"""Token usage, estimated cost and a spending cap for model calls.

Plain accounting with no model SDK import: `runtime.py` feeds it one call at a time.
Costs are estimates from the published rates below, not the provider's invoice.
"""

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

Phase = Literal["task", "memory_extraction", "memory_consolidation"]
PHASES: tuple[Phase, ...] = ("task", "memory_extraction", "memory_consolidation")
PRICE_SOURCE = "https://developers.openai.com/api/docs/pricing (standard tier, read 2026-12-24)"


class SpendingCapReached(RuntimeError):
    """The budget is spent, so the host refused to start another model call."""


@dataclass(frozen=True, kw_only=True)
class Tokens:
    """One call's counts. Cached and cache-write tokens are part of `input`."""

    input: int
    cached_input: int = 0
    cache_write: int = 0
    output: int
    reasoning: int = 0


@dataclass(frozen=True, kw_only=True)
class Price:
    """US dollars per million tokens. Reasoning tokens are billed as output."""

    input: float
    cached_input: float
    cache_write: float
    output: float
    # Above this many input tokens the whole request costs 2x for input and 1.5x for output.
    long_context_above: int | None = None
    source: str = "operator"

    def __post_init__(self) -> None:
        rates = (self.input, self.cached_input, self.cache_write, self.output)
        if any(not math.isfinite(rate) or rate < 0 for rate in rates):
            raise ValueError("Model prices must be finite and not negative")

    def cost(self, tokens: Tokens) -> float:
        fresh = max(tokens.input - tokens.cached_input - tokens.cache_write, 0)
        prompt = (
            fresh * self.input
            + tokens.cached_input * self.cached_input
            + tokens.cache_write * self.cache_write
        )
        completion = tokens.output * self.output
        if self.long_context_above is not None and tokens.input > self.long_context_above:
            prompt, completion = prompt * 2, completion * 1.5
        return (prompt + completion) / 1_000_000


def _openai(input: float, cached_input: float, cache_write: float, output: float) -> Price:
    return Price(
        input=input,
        cached_input=cached_input,
        cache_write=cache_write,
        output=output,
        long_context_above=272_000,
        source=PRICE_SOURCE,
    )


# Cache writes use the 30-minute rate. Regional and fast-tier surcharges are not included.
PRICES = {
    "gpt-6-luna": _openai(0.10, 0.01, 0.125, 0.50),
    "gpt-6.1-terra": _openai(1.00, 0.05, 1.25, 5.00),
    "gpt-6.2-sol": _openai(2.00, 0.10, 2.50, 10.00),
    "gpt-6.3-astra": _openai(8.00, 0.40, 10.00, 40.00),
}


@dataclass
class Budget:
    """Running spend against one limit. Meters that share a budget share its cap."""

    limit_usd: float | None
    spent_usd: float = field(default=0.0, init=False)

    def __post_init__(self) -> None:
        if self.limit_usd is not None and not (
            math.isfinite(self.limit_usd) and self.limit_usd > 0
        ):
            raise ValueError("The spending cap must be a positive number of dollars")

    @property
    def exhausted(self) -> bool:
        return self.limit_usd is not None and self.spent_usd >= self.limit_usd

    def spend(self, usd: float) -> None:
        """Add one call's cost. A subclass can also save the total."""
        self.spent_usd += usd


@dataclass(frozen=True)
class Call:
    phase: Phase
    outcome: Literal["metered", "without_usage", "refused"]
    tokens: Tokens = Tokens(input=0, output=0)
    cost_usd: float | None = 0.0


class UsageMeter:
    """Record one trial's model calls and stop them once its budget is spent.

    The cap is checked before a call, when its cost is still unknown, so the call that
    crosses the cap finishes and can overshoot it; every later call is refused.
    """

    def __init__(self, price: Price | None, budget: Budget):
        if price is None and budget.limit_usd is not None:
            raise ValueError("A spending cap needs a price for the model")
        self.price = price
        self.budget = budget
        self.calls: list[Call] = []

    def authorize(self, phase: Phase) -> None:
        if self.budget.exhausted:
            self.calls.append(Call(phase, "refused"))
            raise SpendingCapReached(f"Spending cap of ${self.budget.limit_usd} reached")

    def record(self, phase: Phase, tokens: Tokens | None) -> None:
        """Add one started call; `tokens` is None when no usage came back for it."""
        if tokens is None:
            self.calls.append(Call(phase, "without_usage"))
            return
        cost = self.price.cost(tokens) if self.price else None
        self.budget.spend(cost or 0.0)
        self.calls.append(Call(phase, "metered", tokens, cost))

    def summary(self, since: int = 0) -> dict[str, Any]:
        """Totals for the calls from index `since` on, with a breakdown by phase."""
        calls = self.calls[since:]
        return {
            **_totals(calls),
            "by_phase": {
                phase: _totals([call for call in calls if call.phase == phase]) for phase in PHASES
            },
        }


def _totals(calls: Sequence[Call]) -> dict[str, Any]:
    costs = [call.cost_usd for call in calls]
    known = [cost for cost in costs if cost is not None]
    input_tokens = sum(call.tokens.input for call in calls)
    output_tokens = sum(call.tokens.output for call in calls)
    return {
        "model_calls": sum(call.outcome != "refused" for call in calls),
        "calls_without_usage": sum(call.outcome == "without_usage" for call in calls),
        "refused_calls": sum(call.outcome == "refused" for call in calls),
        "input_tokens": input_tokens,
        "cached_input_tokens": sum(call.tokens.cached_input for call in calls),
        "cache_write_tokens": sum(call.tokens.cache_write for call in calls),
        "output_tokens": output_tokens,
        "reasoning_tokens": sum(call.tokens.reasoning for call in calls),
        "total_tokens": input_tokens + output_tokens,
        "cost_usd": round(sum(known), 8) if len(known) == len(costs) else None,
    }
