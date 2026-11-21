"""Deterministic model-routing policies and a regularized LinUCB router."""

from collections.abc import Iterable, Sequence
from math import isfinite, log1p, sqrt

from .model_providers import Model


POLICIES = ("cheapest", "strongest", "rules", "adaptive")


def task_features(prompt: str, complexity: float = 0.5, quality: float = 0.5) -> list[float]:
    """Return bias, normalized prompt size, complexity, and required quality."""
    return [
        1.0,
        min(len(prompt.encode("utf-8")) / 4096, 1.0),
        min(max(float(complexity), 0.0), 1.0),
        min(max(float(quality), 0.0), 1.0),
    ]


def task_reward(quality: float, cost_micros: int, latency_ms: float, failed: bool = False) -> float:
    return (
        quality
        - 0.14 * log1p(cost_micros / 100)
        - 0.08 * log1p(latency_ms / 500)
        - (0.25 if failed else 0.0)
    )


def _price(model: Model) -> int:
    return model.input_micros_per_million + model.output_micros_per_million


def _best_value(model: Model) -> tuple:
    return _price(model), model.latency_ms, -model.strength, model.id


def _dot(left: Sequence[float], right: Sequence[float]) -> float:
    return sum(a * b for a, b in zip(left, right))


class _Arm:
    """Maintain the inverse of I + sum(x*x') using rank-one updates."""

    def __init__(self, dimensions: int):
        self.inverse = [
            [float(row == col) for col in range(dimensions)]
            for row in range(dimensions)
        ]
        self.rewards = [0.0] * dimensions

    def observe(self, features: Sequence[float], reward: float) -> None:
        projection = [_dot(row, features) for row in self.inverse]
        scale = 1 + _dot(features, projection)
        for row, inverse_row in enumerate(self.inverse):
            self.rewards[row] += reward * features[row]
            for col, value in enumerate(inverse_row):
                inverse_row[col] = value - projection[row] * projection[col] / scale

    def score(self, features: Sequence[float]) -> float:
        projection = [_dot(row, features) for row in self.inverse]
        mean = _dot(projection, self.rewards)
        uncertainty = sqrt(max(0.0, _dot(projection, features)))
        return mean + 0.35 * uncertainty


def _read_features(features, dimensions: int) -> list[float]:
    try:
        vector = [float(value) for value in features]
    except (TypeError, ValueError, OverflowError):
        raise ValueError("Invalid routing features") from None
    if len(vector) != dimensions or any(not isfinite(value) or abs(value) > 10 for value in vector):
        raise ValueError("Invalid routing features")
    return vector


def _adaptive(models: Sequence[Model], features: Sequence[float], observations: Iterable[dict]) -> Model:
    dimensions = len(features)
    arms = {model.id: _Arm(dimensions) for model in models}
    for observation in observations:
        try:
            arm = arms[observation["model_id"]]
            context = _read_features(observation["features"], dimensions)
            reward = float(observation["reward"])
        except (TypeError, KeyError, ValueError, OverflowError):
            continue
        if isfinite(reward):
            arm.observe(context, max(-10.0, min(reward, 10.0)))
    return min(models, key=lambda model: (-arms[model.id].score(features), _best_value(model)))


def choose_model(
    models: Sequence[Model],
    policy: str,
    features: Sequence[float],
    observations: Iterable[dict],
) -> Model:
    """Select from models that the caller has already admitted under its limits."""
    if not models:
        raise ValueError("No eligible models")
    if policy not in POLICIES:
        raise ValueError(f"Unknown routing policy: {policy}")
    if policy == "cheapest":
        return min(models, key=_best_value)
    if policy == "strongest":
        return min(models, key=lambda model: (-model.strength, _best_value(model)))
    if not 0 < len(features) <= 16:
        raise ValueError("Routing requires between 1 and 16 numeric features")
    context = _read_features(features, len(features))
    if policy == "rules":
        complexity = context[2] if len(context) > 2 else 0.5
        quality = context[3] if len(context) > 3 else 0.5
        required_strength = 0.80 if max(complexity, quality) >= 0.7 else 0.0
        capable = [model for model in models if model.strength >= required_strength]
        if capable:
            return min(capable, key=_best_value)
        return min(models, key=lambda model: (-model.strength, _best_value(model)))
    return _adaptive(models, context, observations)
