"""Metered model adapters. Local mock models need no network or credentials."""

from dataclasses import dataclass
import json
import os
import re
from time import monotonic

import httpx


@dataclass(frozen=True)
class Model:
    id: str
    provider: str
    input_micros_per_million: int
    output_micros_per_million: int
    latency_ms: int
    strength: float
    api_model: str | None = None
    additional_output_tokens: int = 0


@dataclass(frozen=True)
class ModelResult:
    text: str
    cost_micros: int
    input_tokens: int
    output_tokens: int


MOCK_MODELS = (
    Model("mock-small", "mock", 200_000, 600_000, 45, 0.45),
    Model("mock-large", "mock", 1_000_000, 3_000_000, 140, 0.90),
)


class ProviderError(RuntimeError):
    """Report retry advice and billing uncertainty with redacted text."""

    def __init__(
        self,
        message: str,
        *,
        ambiguous: bool = False,
        retryable: bool = False,
        result: ModelResult | None = None,
    ):
        super().__init__(message)
        self.ambiguous = ambiguous
        self.retryable = retryable
        self.cost_micros = result.cost_micros if result else (None if ambiguous else 0)
        self.input_tokens = result.input_tokens if result else None
        self.output_tokens = result.output_tokens if result else None


def _configured_model(provider: str, latency: int, strength: float) -> Model | None:
    prefix = f"AGENTOS_{provider.upper()}"
    model_name = os.environ.get(f"{prefix}_MODEL", "").strip()
    if not model_name:
        return None
    if not os.environ.get(f"{provider.upper()}_API_KEY"):
        raise ValueError(f"{provider.upper()}_API_KEY is required for {prefix}_MODEL")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,119}", model_name):
        raise ValueError(f"{prefix}_MODEL must be a model name")
    try:
        input_rate = int(os.environ[f"{prefix}_INPUT_MICROS_PER_MILLION"])
        output_rate = int(os.environ[f"{prefix}_OUTPUT_MICROS_PER_MILLION"])
        reasoning_reserve = (
            int(os.environ.get("AGENTOS_GEMINI_THINKING_RESERVE", "32768"))
            if provider == "gemini"
            else 0
        )
    except (KeyError, ValueError):
        raise ValueError(f"Configure integer token prices and reserve for {prefix}") from None
    if input_rate <= 0 or output_rate <= 0 or reasoning_reserve < 0:
        raise ValueError(f"{prefix} prices must be positive and token reserve nonnegative")
    return Model(provider, provider, input_rate, output_rate, latency, strength, model_name, reasoning_reserve)


def get_models() -> dict[str, Model]:
    models = {model.id: model for model in MOCK_MODELS}
    for provider, latency, strength in (("openai", 1100, 1.0), ("gemini", 850, 0.95)):
        model = _configured_model(provider, latency, strength)
        if model is not None:
            models[model.id] = model
    return models


def _cost(model: Model, input_tokens: int, output_tokens: int) -> int:
    # Round upward only after summing both counters in integer arithmetic.
    amount = (
        input_tokens * model.input_micros_per_million
        + output_tokens * model.output_micros_per_million
    )
    return (amount + 999_999) // 1_000_000


def estimate_cost(model: Model, prompt: str, max_output_tokens: int) -> int:
    """Reserve prompt bytes, text framing, and the configured output allowance."""
    if max_output_tokens <= 0:
        raise ValueError("max_output_tokens must be positive")
    input_bound = len(prompt.encode("utf-8")) + (0 if model.provider == "mock" else 256)
    return _cost(model, input_bound, max_output_tokens + model.additional_output_tokens)


def _mock_text(model: Model, prompt: str) -> str:
    # The benchmark uses a generated, machine-readable task format. Other
    # requests receive a small, deterministic extract suitable for local demos.
    line = prompt.strip()
    if line.startswith("AGENTOS_BENCHMARK_EXTRACT\n"):
        try:
            record = json.loads(line.partition("\n")[2])
            amounts = record["amounts"]
            layout = record["layout"]
        except (KeyError, TypeError, ValueError):
            raise ProviderError("Invalid mock benchmark input") from None
        if not isinstance(amounts, list) or any(type(value) is not int for value in amounts):
            raise ProviderError("Invalid mock benchmark amounts")
        if model.id == "mock-small" and layout == "mixed":
            amounts = amounts[:3]
        return json.dumps(amounts, separators=(",", ":"))
    limit = 12 if model.id == "mock-small" else 32
    return " ".join(line.split()[:limit]) or "No text provided"


def _mock(model: Model, prompt: str, max_output_tokens: int, timeout_seconds: float) -> ModelResult:
    if timeout_seconds < model.latency_ms / 1000:
        raise ProviderError("Mock model timed out", retryable=True)
    text = _mock_text(model, prompt)
    # One mock token is up to four UTF-8 bytes. A prefix ending in the middle
    # of a character is simply shortened to the previous complete character.
    text = text.encode("utf-8")[: max_output_tokens * 4].decode("utf-8", errors="ignore")
    input_tokens = (len(prompt.encode("utf-8")) + 3) // 4
    output_tokens = (len(text.encode("utf-8")) + 3) // 4
    return ModelResult(text, _cost(model, input_tokens, output_tokens), input_tokens, output_tokens)


def _post(kind: str, url: str, headers: dict, payload: dict, timeout: float) -> dict:
    deadline = monotonic() + timeout
    try:
        with httpx.Client(timeout=timeout, trust_env=False, follow_redirects=False) as client:
            # Stream and cap the response body. The requested output itself is
            # already bounded by the token limit included in each request.
            with client.stream("POST", url, headers=headers, json=payload) as response:
                status = response.status_code
                if not 200 <= status < 300:
                    raise ProviderError(
                        f"{kind} returned HTTP {status}",
                        ambiguous=status == 408 or status >= 500,
                        retryable=status in (408, 429) or status >= 500,
                    )
                body = bytearray()
                for data in response.iter_bytes():
                    if monotonic() >= deadline:
                        raise ProviderError(f"{kind} deadline elapsed", ambiguous=True, retryable=True)
                    body.extend(data)
                    if len(body) > 2_000_000:
                        raise ProviderError(f"{kind} response exceeded the byte limit", ambiguous=True)
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
        raise ProviderError(f"{kind} connection failed", retryable=True) from None
    except httpx.RequestError:
        raise ProviderError(f"{kind} request interrupted", ambiguous=True, retryable=True) from None
    try:
        decoded = json.loads(body)
        if isinstance(decoded, dict):
            return decoded
    except (UnicodeError, ValueError):
        pass
    raise ProviderError(f"{kind} returned an invalid response", ambiguous=True)


def _counter(value: object) -> int:
    if type(value) is not int or value < 0:
        raise ValueError("Invalid usage counter")
    return value


def _openai(model: Model, prompt: str, max_output_tokens: int, timeout: float) -> ModelResult:
    credential = os.environ.get("OPENAI_API_KEY")
    if not credential or not model.api_model:
        raise ProviderError("OpenAI is not configured")
    if max_output_tokens < 16:
        raise ProviderError("OpenAI requires max_output_tokens of at least 16")
    data = _post(
        "OpenAI",
        "https://api.openai.com/v1/responses",
        {"Authorization": f"Bearer {credential}"},
        {
            "model": model.api_model,
            "input": prompt,
            "max_output_tokens": max_output_tokens,
            "store": False,
        },
        timeout,
    )
    try:
        usage = data["usage"]
        input_tokens = _counter(usage["input_tokens"])
        output_tokens = _counter(usage["output_tokens"])
    except (TypeError, KeyError, ValueError):
        raise ProviderError("OpenAI usage was unavailable", ambiguous=True) from None
    return _text_result(model, data, input_tokens, output_tokens, _openai_text)


def _openai_text(data: dict) -> str:
    if data["status"] != "completed":
        return ""
    return "\n".join(
        part["text"]
        for item in data["output"]
        if item["type"] == "message"
        for part in item["content"]
        if part["type"] == "output_text"
    ).strip()


def _gemini(model: Model, prompt: str, max_output_tokens: int, timeout: float) -> ModelResult:
    credential = os.environ.get("GEMINI_API_KEY")
    if not credential or not model.api_model:
        raise ProviderError("Gemini is not configured")
    data = _post(
        "Gemini",
        f"https://generativelanguage.googleapis.com/v1beta/models/{model.api_model}:generateContent",
        {"x-goog-api-key": credential},
        {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"maxOutputTokens": max_output_tokens, "candidateCount": 1},
        },
        timeout,
    )
    try:
        usage = data["usageMetadata"]
        input_tokens = _counter(usage["promptTokenCount"])
        output_tokens = _counter(usage["totalTokenCount"]) - input_tokens
        _counter(output_tokens)
    except (TypeError, KeyError, ValueError):
        raise ProviderError("Gemini usage was unavailable", ambiguous=True) from None
    return _text_result(model, data, input_tokens, output_tokens, _gemini_text)


def _gemini_text(data: dict) -> str:
    candidate = data["candidates"][0]
    if candidate.get("finishReason") != "STOP":
        return ""
    return "\n".join(
        part["text"]
        for part in candidate["content"]["parts"]
        if isinstance(part.get("text"), str) and not part.get("thought", False)
    ).strip()


def _text_result(model: Model, data: dict, input_tokens: int, output_tokens: int, read_text) -> ModelResult:
    try:
        text = read_text(data)
    except (TypeError, KeyError, IndexError, AttributeError):
        text = ""
    result = ModelResult(text, _cost(model, input_tokens, output_tokens), input_tokens, output_tokens)
    if not text:
        raise ProviderError(f"{model.id} returned no complete text", result=result)
    return result


def invoke(model: Model, prompt: str, max_output_tokens: int, timeout_seconds: float) -> ModelResult:
    if max_output_tokens <= 0:
        raise ValueError("max_output_tokens must be positive")
    if timeout_seconds <= 0:
        raise ProviderError("Model deadline elapsed before dispatch")
    adapter = {"mock": _mock, "openai": _openai, "gemini": _gemini}.get(model.provider)
    if adapter is None:
        raise ProviderError("Unknown model provider")
    return adapter(model, prompt, max_output_tokens, timeout_seconds)
