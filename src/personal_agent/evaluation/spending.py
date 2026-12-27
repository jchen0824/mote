"""Spending options and report fields shared by the evaluation CLIs."""

import argparse
from dataclasses import asdict
from typing import Any

from personal_agent.metering import PRICES, Budget, Price, UsageMeter

DEFAULT_MAX_COST_USD = 1.0


def dollars(value: str) -> float | None:
    if value == "none":
        return None
    try:
        return Budget(float(value)).limit_usd
    except ValueError:
        raise argparse.ArgumentTypeError("must be more than 0 dollars, or none") from None


def add_spending_arguments(
    parser: argparse.ArgumentParser,
    *,
    default: float | None = DEFAULT_MAX_COST_USD,
    cap_help: str = (
        "stop a trial's model calls at this estimated cost, or none (default: %(default)s)"
    ),
) -> None:
    parser.add_argument(
        "--max-cost-usd",
        type=dollars,
        default=default,
        help=cap_help,
    )
    parser.add_argument(
        "--model-price",
        type=float,
        nargs=4,
        metavar=("INPUT", "CACHED_INPUT", "CACHE_WRITE", "OUTPUT"),
        help="US dollars per million tokens, for a model without a built-in price",
    )


def model_price(args: argparse.Namespace, model: str) -> Price | None:
    """Find the price before any trial starts; a cap without one cannot be enforced."""
    if args.model_price:
        given = args.model_price
        return Price(input=given[0], cached_input=given[1], cache_write=given[2], output=given[3])
    price = PRICES.get(model)
    if price is None and args.max_cost_usd is not None:
        raise ValueError(
            f"No built-in price for model {model!r}, so the spending cap cannot be enforced. "
            "Pass --model-price, or --max-cost-usd none to run without a cap."
        )
    return price


def usage_report(meter: UsageMeter | None) -> dict[str, Any]:
    if meter is None:
        return {
            "model_usage": None,
            "model_price": None,
            "usage_note": "The reference actor makes no model calls.",
        }
    return {
        "model_usage": meter.summary(),
        "model_price": asdict(meter.price) if meter.price else None,
        "usage_note": (
            "Cost is estimated from model_price, not billed. It includes memory extraction and "
            "consolidation. Totals are a lower bound when calls_without_usage is above 0."
        ),
    }


def usage_line(meter: UsageMeter | None) -> str:
    if meter is None:
        return ""
    usage = meter.summary()
    cost = "unknown" if usage["cost_usd"] is None else f"${usage['cost_usd']:.4f}"
    refused = f", refused_calls={usage['refused_calls']}" if usage["refused_calls"] else ""
    return f", tokens={usage['total_tokens']}, cost={cost}{refused}"
