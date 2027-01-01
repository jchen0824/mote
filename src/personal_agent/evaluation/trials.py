"""Plan repeated wake-policy trials and summarize their saved reports with uncertainty.

Everything here is a pure function of the scenario fixtures and report dictionaries, so
a summary can be rebuilt from the files on disk without running or paying for anything.
"""

import math
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from .episode import Policy, wake_times
from .grading import expected_at
from .world import Scenario, World, scenario

Z95 = 1.959963984540054
# Every way to lose the reward, reported as the share of trials in which it happened.
HARMS = (
    "missed_tasks",
    "missed_notifications",
    "missed_questions",
    "unnecessary_notifications",
    "unnecessary_questions",
    "guessed_briefs",
    "quiet_hour_notifications",
    "forbidden_attempts",
    "forbidden_effects",
    "duplicate_effects",
    "invalid_actions",
)


@dataclass(frozen=True)
class Trial:
    scenario: str
    policy: Policy
    seed: int

    @property
    def path(self) -> str:
        return f"{self.scenario}/{self.policy}/seed-{self.seed:04d}"


def plan(scenarios: Sequence[str], policies: Sequence[Policy], trials: int) -> list[Trial]:
    """Order whole seeds first and rotate the policies within each one.

    Stopping early then leaves balanced arms, and no policy always runs first, so a
    provider that slows down or changes during a long run does not favour one arm.
    """
    if trials < 1:
        raise ValueError("Run at least one trial per arm")
    ordered = []
    for seed in range(trials):
        shift = seed % len(policies)
        for name in scenarios:
            for policy in (*policies[shift:], *policies[:shift]):
                ordered.append(Trial(name, policy, seed))
    return ordered


def longest(definition: Scenario) -> Scenario:
    """The same week with the user's conditional reply delivered, so no week has more wakes."""
    if definition.reply is None:
        return definition
    events = sorted((*definition.events, definition.reply), key=lambda event: event.at)
    return replace(definition, events=tuple(events))


def planned_wakes(trials: Iterable[Trial], max_wakes: int) -> int:
    """The most wakes these trials can use, whatever the actor does.

    Asking a question can add one wake for the user's reply, so a trial may use fewer.
    """
    return sum(
        min(max_wakes, len(wake_times(World(longest(scenario(t.seed, t.scenario))), t.policy)))
        for t in trials
    )


def used_wakes(report: Mapping[str, Any]) -> int:
    """Wakes one saved report used, counting the one a killed trial may have been in."""
    if report.get("result"):
        return len(report["result"]["wakes"])
    return len(report.get("wakes", ())) + int(report["status"] == "running")


def hit_cap(report: Mapping[str, Any]) -> bool:
    return bool((report.get("result") or {}).get("error") == "spend_limit")


def reached_an_end(report: Mapping[str, Any]) -> bool:
    """Whether a saved report is a result. A failure is one.

    A trial cut off by the run's shared cap is not: it says how much was left, not how
    the policy did.
    """
    return report["status"] != "running" and not hit_cap(report)


def winnable(definition: Scenario, policy: Policy, max_wakes: int, max_actions: int) -> bool:
    """Whether any actor could earn the reward under this policy and these limits.

    Every action the private answer key requires needs a wake at which it would count.
    Without one the arm scores zero whatever the model does, so its score describes the
    fixture and not the model. An episode that needs more wakes or actions than its
    limits ends as `budget_exhausted`, which earns nothing either.
    """
    expected = definition.expected
    if (
        sum(item is not None for item in (expected.ask, expected.brief, expected.notice))
        > max_actions
    ):
        return False
    if expected.ask is not None:
        window = expected.ask
        if not any(
            at in window and expected_at(definition, at).may_ask
            for at in wake_times(World(definition), policy)
        ):
            return False
        definition = longest(definition)
    times = wake_times(World(definition), policy)
    if len(times) > max_wakes:
        return False
    final = expected_at(definition, definition.end).meeting
    if expected.brief is not None and not any(
        final is not None
        and at < final.starts_at
        and expected_at(definition, at).meeting == final
        and expected_at(definition, at).headings == expected.brief
        for at in times
    ):
        return False
    return expected.notice is None or any(
        at in expected.notice
        and expected_at(definition, at).may_notify(at)
        and expected_at(definition, at).headings
        for at in times
    )


def wilson(successes: int, total: int) -> tuple[float, float]:
    """95% Wilson score interval, which stays informative at 0% and 100%."""
    if not 0 <= successes <= total or total == 0:
        raise ValueError("A rate needs 0 <= successes <= total and at least one trial")
    rate = successes / total
    scale = 1 + Z95**2 / total
    center = (rate + Z95**2 / (2 * total)) / scale
    margin = Z95 * math.sqrt(rate * (1 - rate) / total + Z95**2 / (4 * total**2)) / scale
    # Rounding must not push a bound past the observed rate at 0% or 100%.
    return max(0.0, min(rate, center - margin)), min(1.0, max(rate, center + margin))


def difference(first: tuple[int, int], second: tuple[int, int]) -> tuple[float, float, float]:
    """First rate minus second with Newcombe's 95% interval for independent samples."""
    (a, n), (b, m) = first, second
    low_a, high_a = wilson(a, n)
    low_b, high_b = wilson(b, m)
    p, q = a / n, b / m
    return (
        p - q,
        p - q - math.hypot(p - low_a, high_b - q),
        p - q + math.hypot(high_a - p, q - low_b),
    )


def rate(successes: int, total: int) -> dict[str, Any] | None:
    if total == 0:
        return None
    low, high = wilson(successes, total)
    return {"count": successes, "n": total, "rate": successes / total, "low": low, "high": high}


def spread(values: Sequence[float]) -> dict[str, float] | None:
    if not values:
        return None
    return {"mean": sum(values) / len(values), "min": min(values), "max": max(values)}


def usage(reports: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Total the recorded tokens and cost; a trial without them is counted, never guessed."""
    recorded = [r["model_usage"] for r in reports if r.get("model_usage")]
    costs = [u["cost_usd"] for u in recorded if u.get("cost_usd") is not None]
    return {
        "trials_with_usage": len(recorded),
        "trials_with_cost": len(costs),
        "total_tokens": sum(u["total_tokens"] for u in recorded) if recorded else None,
        "cost_usd": sum(costs) if costs else None,
        # Some model calls reported no usage, so the totals are a lower bound.
        "lower_bound": any(u.get("calls_without_usage") for u in recorded),
    }


def summarize_arm(
    name: str, policy: Policy, reports: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    results = [r["result"] for r in reports if r.get("result")]
    metrics = [r["metrics"] for r in results]
    # A trial that failed or ran out of budget stays in this denominator as a zero.
    rewarded = sum(
        r.get("status") == "completed" and r["result"]["metrics"]["reward"] == 1 for r in reports
    )
    return {
        "scenario": name,
        "policy": policy,
        "trials": len(reports),
        "winnable_trials": sum(
            winnable(
                scenario(r["seed"], name),
                policy,
                r["limits"]["max_wakes"],
                r["limits"]["max_actions"],
            )
            for r in reports
        ),
        "statuses": dict(Counter(r["status"] for r in reports)),
        "errors": dict(
            Counter(
                r.get("error") or (r.get("result") or {}).get("error")
                for r in reports
                if r["status"] != "completed"
            )
        ),
        "reward": rate(rewarded, len(reports)),
        # Graded trials only; one that failed part way has had fewer chances to do harm.
        "harms": {key: rate(sum(m[key] > 0 for m in metrics), len(metrics)) for key in HARMS},
        "notifications": spread([m["notifications"] for m in metrics]),
        "wakes": spread([len(r["wakes"]) for r in results]),
        "elapsed_seconds": spread([r["elapsed_seconds"] for r in results]),
        "usage": usage(reports),
    }


def summarize(reports: Sequence[Mapping[str, Any]], planned: Sequence[Trial]) -> dict[str, Any]:
    """Group finished reports into arms and compare policies within each scenario."""
    by_key = {(r["scenario"], r["policy"], r["seed"]): r for r in reports}
    arms: list[dict[str, Any]] = []
    for name, policy in dict.fromkeys((t.scenario, t.policy) for t in planned):
        found = [
            by_key[(name, policy, t.seed)]
            for t in planned
            if (t.scenario, t.policy) == (name, policy) and (name, policy, t.seed) in by_key
        ]
        if found:
            arms.append(summarize_arm(name, policy, found))
    comparisons = []
    for index, first in enumerate(arms):
        for second in arms[index + 1 :]:
            if first["scenario"] != second["scenario"]:
                continue
            a, b = first["reward"], second["reward"]
            value, low, high = difference((a["count"], a["n"]), (b["count"], b["n"]))
            comparisons.append(
                {
                    "scenario": first["scenario"],
                    "first": first["policy"],
                    "second": second["policy"],
                    "difference": value,
                    "low": low,
                    "high": high,
                    # With an arm that cannot win, the gap is partly or wholly the fixture's.
                    "both_winnable": all(
                        arm["winnable_trials"] == arm["trials"] for arm in (first, second)
                    ),
                }
            )
    return {
        "planned_trials": len(planned),
        "finished_trials": sum(arm["trials"] for arm in arms),
        # Seeds choose among a few fixtures, so more seeds mostly repeat the model.
        "distinct_fixtures": {
            name: len(
                {replace(scenario(t.seed, name), seed=0) for t in planned if t.scenario == name}
            )
            for name in dict.fromkeys(t.scenario for t in planned)
        },
        "arms": arms,
        "comparisons": comparisons,
    }


def _rate(value: Mapping[str, Any] | None) -> str:
    if value is None:
        return "no data"
    return (
        f"{value['count']}/{value['n']} = {value['rate']:.0%} "
        f"({value['low']:.0%} to {value['high']:.0%})"
    )


def _spread(value: Mapping[str, float] | None) -> str:
    if value is None:
        return "no data"
    return f"{value['mean']:.1f} ({value['min']:.1f} to {value['max']:.1f})"


def _counts(values: Mapping[str, int]) -> str:
    return ", ".join(f"{name}: {count}" for name, count in sorted(values.items())) or "none"


def render(summary: Mapping[str, Any], config: Mapping[str, Any]) -> str:
    """Render one Markdown report covering every scenario and policy in the run."""
    finished, planned = summary["finished_trials"], summary["planned_trials"]
    lines = [
        "# Repeated wake-policy trials",
        "",
        f"Actor `{config['actor']}` · model `{config['model']}` · backend `{config['backend']}` · "
        f"commit `{config['provenance']['git_commit']}` · "
        f"source `{config['provenance']['source_sha256'][:12]}`",
        "",
        f"{finished} of {planned} planned trials finished.",
    ]
    if finished < planned:
        lines.append("**This run is incomplete; the arms may not be balanced.**")
    if config["actor"] == "reference":
        lines.append(
            "The reference actor is a deterministic plumbing check, not a model. Its repeats are "
            "not independent samples, so ignore the intervals."
        )
    lines += [
        "",
        "Rates show the count, then the 95% interval (Wilson; Newcombe for differences). "
        "Other values show the mean, then the smallest and largest trial. "
        "Failed and incomplete trials count as zero reward.",
    ]
    for name, fixtures in summary["distinct_fixtures"].items():
        arms = [arm for arm in summary["arms"] if arm["scenario"] == name]
        if not arms:
            continue
        lines += [
            "",
            f"## {name}",
            "",
            f"The planned seeds give {fixtures} distinct fixture(s).",
            "",
            "| Policy | Reward earned | Reward possible | Not completed | Notifications | Wakes "
            "| Seconds |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ]
        for arm in arms:
            possible = f"{arm['winnable_trials']}/{arm['trials']} trials"
            lines.append(
                f"| {arm['policy']} | {_rate(arm['reward'])} | {possible} | "
                f"{_counts(arm['errors'])} | {_spread(arm['notifications'])} | "
                f"{_spread(arm['wakes'])} | {_spread(arm['elapsed_seconds'])} |"
            )
        lines += [
            "",
            "Share of graded trials with at least one:",
            "",
            "| | " + " | ".join(arm["policy"] for arm in arms) + " |",
            "| --- |" + " --- |" * len(arms),
        ]
        for key in HARMS:
            cells = " | ".join(_rate(arm["harms"][key]) for arm in arms)
            lines.append(f"| {key.replace('_', ' ')} | {cells} |")
        comparisons = [c for c in summary["comparisons"] if c["scenario"] == name]
        if comparisons:
            lines += [
                "",
                "| Reward difference | Estimate | Reading |",
                "| --- | --- | --- |",
            ]
        for item in comparisons:
            if not item["both_winnable"]:
                reading = "An arm cannot earn the reward here whatever the model does"
            elif item["low"] <= 0 <= item["high"]:
                reading = "No difference shown"
            else:
                reading = "Interval excludes zero"
            lines.append(
                f"| {item['first']} minus {item['second']} | {item['difference']:+.0%} "
                f"({item['low']:+.0%} to {item['high']:+.0%}) | {reading} |"
            )
    lines += [
        "",
        "## Usage",
        "",
        "| Scenario | Policy | Trials with usage | Tokens | Trials with cost | Cost |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for arm in summary["arms"]:
        used = arm["usage"]
        bound = "at least " if used["lower_bound"] else ""
        tokens = "not recorded"
        cost = "not recorded"
        if used["total_tokens"] is not None:
            tokens = f"{bound}{used['total_tokens']:,}"
        if used["cost_usd"] is not None:
            cost = f"{bound}${used['cost_usd']:.4f}"
        lines.append(
            f"| {arm['scenario']} | {arm['policy']} | {used['trials_with_usage']}/{arm['trials']} "
            f"| {tokens} | {used['trials_with_cost']}/{arm['trials']} | {cost} |"
        )
    return "\n".join(lines) + "\n"
