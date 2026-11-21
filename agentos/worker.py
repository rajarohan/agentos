import argparse
import json
import logging
import signal
from threading import Event, Thread, current_thread
from time import perf_counter, time
from uuid import uuid4

from agentos.config import Settings
from agentos.model_providers import ProviderError, estimate_cost, get_models, invoke
from agentos.routing import choose_model, task_features, task_reward
from agentos.store import Store

log = logging.getLogger(__name__)
LEASE_SECONDS = 15
MAX_MODEL_INPUT_CHARS = 80_000
TOOL_DESCRIPTIONS = {
    "normalize": "Normalize whitespace in text.",
    "word_count": "Count whitespace-separated words.",
    "combine": "Collect dependency outputs by step ID.",
    "json_extract": "Parse a JSON value from text.",
    "validate": "Check text against an expected answer or require nonempty text.",
    "agent": "Call an eligible model with instructions and workflow data.",
}


class StepError(ValueError):
    pass


def _source_text(claim: dict) -> str:
    outputs = claim["dependency_outputs"]
    if not outputs:
        return claim["input"]["text"]
    if len(outputs) == 1:
        value = next(iter(outputs.values()))
        if isinstance(value, str):
            return value
        if isinstance(value, dict):
            for field in ("normalized_text", "text"):
                if isinstance(value.get(field), str):
                    return value[field]
    return json.dumps(outputs, ensure_ascii=False, allow_nan=False)


def run_tool(claim: dict):
    kind = claim["step"]["kind"]
    if kind == "combine":
        return claim["dependency_outputs"] or claim["input"]

    text = _source_text(claim)
    if kind == "normalize":
        return {"normalized_text": " ".join(text.split())}
    if kind == "word_count":
        return {"word_count": len(text.split())}
    if kind == "validate":
        expected = claim["step"].get("expected")
        valid = bool(text.strip()) if expected is None else text.strip() == expected.strip()
        return {"valid": valid, "text": text}
    if kind == "json_extract":
        try:
            parsed = json.loads(text)
            json.dumps(parsed, allow_nan=False)
        except ValueError:
            raise StepError("Input is not a valid JSON value") from None
        return parsed
    raise StepError("Unknown tool kind")


def _model_prompt(claim: dict) -> str:
    step = claim["step"]
    source = json.dumps(
        {"input": claim["input"], "dependency_outputs": claim["dependency_outputs"]},
        ensure_ascii=False,
        allow_nan=False,
    )
    prompt = f"{step['prompt']}\n\nWorkflow data (JSON):\n{source}"
    if len(prompt) > MAX_MODEL_INPUT_CHARS:
        raise StepError("Model input exceeds the workflow input limit")
    return prompt


def _run_model(store: Store, claim: dict) -> None:
    step = claim["step"]
    prompt = _model_prompt(claim)
    models = get_models()
    # Unconfigured steps use local mocks. Real providers require explicit selection.
    model_ids = step.get("models") or ["mock-small", "mock-large"]
    max_tokens = step.get("max_output_tokens", 300)
    remaining_seconds = claim["deadline_at"] - time()
    candidates = [
        model for model_id, model in models.items()
        if model_id in model_ids
        and (model.provider != "openai" or max_tokens >= 16)
        and estimate_cost(model, prompt, max_tokens) <= claim["remaining_micros"]
        and model.latency_ms / 1000 < min(step.get("timeout_seconds", 15), remaining_seconds)
    ]
    if not candidates:
        raise StepError("No configured model fits the remaining budget and time")

    features = task_features(prompt, step.get("complexity", 0.5), step.get("quality", 0.5))
    observations = store.observations(claim["project_id"], limit=300) if claim["policy"] == "adaptive" else []
    tried = set(claim.get("tried_models", []))
    while candidates:
        preferred = [model for model in candidates if model.id not in tried] or candidates
        model = choose_model(preferred, claim["policy"], features, observations)
        if store.reserve_model_cost(claim, estimate_cost(model, prompt, max_tokens), model.id, features=features):
            break
        candidates.remove(model)
    else:
        raise StepError("Could not reserve budget for a model call")

    timeout = min(step.get("timeout_seconds", 15), claim["deadline_at"] - time())
    if timeout <= 0:
        store.fail_task(claim, "Workflow deadline elapsed before model dispatch", cost_micros=0)
        return

    start = perf_counter()
    try:
        result = invoke(model, prompt, max_tokens, timeout)
    except ProviderError as error:
        store.fail_task(
            claim, str(error), retryable=error.retryable,
            retry_delay=min(2 ** (claim["attempt"] - 1) * 0.25, 4),
            uncertain=error.ambiguous,
            cost_micros=error.cost_micros,
            input_tokens=error.input_tokens, output_tokens=error.output_tokens,
        )
        return

    expected = step.get("expected")
    correct = None if expected is None else result.text.strip() == expected.strip()
    reward = None if correct is None else task_reward(
        float(correct), result.cost_micros, (perf_counter() - start) * 1000,
    )
    output = {"text": result.text, "model_id": model.id}
    if correct is not None:
        output["evaluation"] = {"exact_match": correct}
    store.finish_task(
        claim, output, cost_micros=result.cost_micros, input_tokens=result.input_tokens,
        output_tokens=result.output_tokens, reward=reward,
    )


def execute_claim(store: Store, claim: dict) -> None:
    finished = Event()

    def renew():
        while not finished.wait(LEASE_SECONDS / 3):
            try:
                if not store.heartbeat(claim, lease_seconds=LEASE_SECONDS):
                    return
            except Exception:
                log.exception("Could not renew task lease")

    heartbeat = Thread(target=renew, name="agentos-lease", daemon=True)
    heartbeat.start()
    try:
        if claim["step"]["kind"] == "agent":
            _run_model(store, claim)
        else:
            store.finish_task(claim, run_tool(claim))
    except StepError as error:
        store.fail_task(claim, str(error))
    except Exception:
        log.exception("Unexpected task error")
        # If an external call was reserved, its outcome may be unknown.
        store.fail_task(claim, "Unexpected task error", retryable=True, uncertain=True)
    finally:
        finished.set()
        heartbeat.join()


class WorkerGroup:
    def __init__(self, store: Store, concurrency: int):
        self.store = store
        self.stop_event = Event()
        self.threads = [
            Thread(target=self._loop, name=f"agentos-worker-{uuid4().hex[:10]}", daemon=True)
            for _ in range(concurrency)
        ]

    def start(self) -> None:
        for thread in self.threads:
            thread.start()

    def stop(self, timeout: float = 5) -> None:
        self.stop_event.set()
        until = perf_counter() + timeout
        for thread in self.threads:
            thread.join(max(0, until - perf_counter()))

    def _loop(self) -> None:
        worker_id = current_thread().name
        while not self.stop_event.is_set():
            try:
                claim = self.store.claim_task(worker_id, lease_seconds=LEASE_SECONDS)
                if claim is not None:
                    execute_claim(self.store, claim)
                    continue
            except Exception:
                log.exception("Worker could not process the task queue")
                self.stop_event.wait(1)
            self.stop_event.wait(0.05)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run AgentOS workflow workers.")
    parser.add_argument("--concurrency", type=int, choices=range(1, 33), default=2, metavar="1-32")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    store = Store(Settings.from_environment().database)
    store.init()
    workers = WorkerGroup(store, args.concurrency)
    shutdown = Event()
    signal.signal(signal.SIGINT, lambda *_: shutdown.set())
    signal.signal(signal.SIGTERM, lambda *_: shutdown.set())
    workers.start()
    try:
        shutdown.wait()
    finally:
        workers.stop()
        store.close()


if __name__ == "__main__":
    main()
