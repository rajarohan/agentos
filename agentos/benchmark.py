"""Compare routing policies on reproducible synthetic extraction workflows."""

import argparse
from collections import Counter
from dataclasses import dataclass
import json
from math import ceil
from random import Random
from statistics import mean

from .model_providers import MOCK_MODELS, Model, estimate_cost, invoke
from .routing import POLICIES, choose_model, task_features, task_reward


OUTPUT_LIMIT = 64


@dataclass(frozen=True)
class Case:
    prompt: str
    complexity: float
    expected: int


def _cases(source: Random, count: int) -> list[Case]:
    cases = []
    for _ in range(count):
        layout = source.choice(("simple", "simple", "mixed"))
        size = source.randint(4, 12)
        amounts = [source.randint(10, 999) for _ in range(size)]
        complexity = min(1.0, 0.15 + 0.045 * size + (0.30 if layout == "mixed" else 0))
        source_data = json.dumps({"layout": layout, "amounts": amounts}, separators=(",", ":"))
        cases.append(Case(f"AGENTOS_BENCHMARK_EXTRACT\n{source_data}", complexity, sum(amounts)))
    return cases


def _features(case: Case) -> list[float]:
    return task_features(case.prompt, case.complexity, 0.6)


def _execute(case: Case, model: Model) -> tuple[float, int, int]:
    output = invoke(model, case.prompt, OUTPUT_LIMIT, model.latency_ms / 1000)
    amounts = json.loads(output.text)
    # Workflow stage 2 reconciles the extracted records into the final total.
    total = sum(amounts)
    return float(total == case.expected), output.cost_micros, model.latency_ms + 1


def _percentile(samples: list[int], fraction: float) -> int | None:
    if not samples:
        return None
    return sorted(samples)[ceil(len(samples) * fraction) - 1]


def run_benchmark(
    seed: int = 42,
    train_cases: int = 120,
    test_cases: int = 120,
    budget_micros: int = 1000,
    deadline_ms: int = 250,
) -> dict:
    if train_cases <= 0 or test_cases <= 0 or budget_micros < 0 or deadline_ms <= 0:
        raise ValueError("Case counts and deadline must be positive, budget must be nonnegative")
    training = _cases(Random(f"train:{seed}"), train_cases)
    held_out = _cases(Random(f"test:{seed}"), test_cases)
    observations = []
    # Complete feedback is cheap in simulation. Hold this training data fixed
    # while evaluating policies on the separate test stream.
    for case in training:
        for model in MOCK_MODELS:
            quality, cost, latency = _execute(case, model)
            observations.append({
                "model_id": model.id,
                "features": _features(case),
                "reward": task_reward(quality, cost, latency),
            })

    policies = []
    for policy in POLICIES:
        qualities = []
        costs = []
        latencies = []
        counts = Counter()
        rejected = 0
        for case in held_out:
            eligible = [
                model for model in MOCK_MODELS
                if estimate_cost(model, case.prompt, OUTPUT_LIMIT) <= budget_micros
                and model.latency_ms + 1 <= deadline_ms
            ]
            if not eligible:
                rejected += 1
                qualities.append(0.0)
                costs.append(0)
                continue
            model = choose_model(eligible, policy, _features(case), observations)
            quality, cost, latency = _execute(case, model)
            counts[model.id] += 1
            qualities.append(quality)
            costs.append(cost)
            latencies.append(latency)
        policies.append({
            "policy": policy,
            "quality": round(mean(qualities), 4),
            "total_cost_micros": sum(costs),
            "mean_cost_micros": round(mean(costs), 2),
            "p50_latency_ms": _percentile(latencies, 0.5),
            "p95_latency_ms": _percentile(latencies, 0.95),
            "failures": len(qualities) - int(sum(qualities)),
            "limit_rejections": rejected,
            "model_counts": dict(sorted(counts.items())),
        })

    return {
        "synthetic": True,
        "workload": "invoice extraction and reconciliation",
        "seed": seed,
        "datasets": {"train_cases": train_cases, "test_cases": test_cases},
        "budget_micros": budget_micros,
        "deadline_ms": deadline_ms,
        "policies": policies,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--train-cases", type=int, default=120)
    parser.add_argument("--test-cases", type=int, default=120)
    parser.add_argument("--budget-micros", type=int, default=1000)
    parser.add_argument("--deadline-ms", type=int, default=250)
    args = parser.parse_args()
    try:
        result = run_benchmark(**vars(args))
    except ValueError as error:
        parser.error(str(error))
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
