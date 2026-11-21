import os
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep

from agentos.store import Store


class WorkerProcessTests(unittest.TestCase):
    def test_separate_worker_recovers_a_crashed_reserved_attempt(self):
        temp = Path(self.enterContext(TemporaryDirectory()))
        database = temp / "runtime.sqlite3"
        store = Store(database)
        store.init()
        run = store.create_run(
            {"steps": [{
                "id": "extract", "kind": "agent", "prompt": "Extract from the supplied text",
                "models": ["mock-small"], "retries": 1,
            }]},
            {"text": "Recovery fixture"},
            50_000,
            15,
        )
        run_id = run["run_id"]
        env = os.environ | {
            "AGENTOS_DATABASE_URL": str(database),
            "AGENTOS_OPENAI_MODEL": "",
            "AGENTOS_GEMINI_MODEL": "",
        }
        child = """
import os
from agentos.store import Store
store = Store(os.environ["AGENTOS_DATABASE_URL"])
claim = store.claim_task("crashing-worker", lease_seconds=0.4)
if claim is None or not store.reserve_model_cost(claim, 300, "mock-small"):
    raise RuntimeError("could not set up the interrupted model attempt")
os._exit(73)
"""
        crashed = subprocess.run([sys.executable, "-c", child], env=env, timeout=5)
        self.assertEqual(crashed.returncode, 73)
        with (temp / "worker.log").open("w") as log:
            worker = subprocess.Popen(
                [sys.executable, "-m", "agentos.worker", "--concurrency", "1"],
                env=env, stdout=log, stderr=subprocess.STDOUT,
            )
            try:
                end = monotonic() + 8
                while monotonic() < end:
                    recovered = store.get_run(run_id)
                    if recovered["status"] in {"completed", "failed", "cancelled"}:
                        break
                    self.assertIsNone(worker.poll(), (temp / "worker.log").read_text())
                    sleep(0.03)
                else:
                    self.fail(f"Replacement worker did not finish: {(temp / 'worker.log').read_text()}")
            finally:
                worker.terminate()
                try:
                    worker.wait(timeout=6)
                except subprocess.TimeoutExpired:
                    worker.kill()
                    worker.wait(timeout=2)

        self.assertEqual(recovered["status"], "completed", recovered)
        step = recovered["steps"][0]
        self.assertEqual([entry["status"] for entry in step["attempt_history"]], ["expired", "completed"])
        self.assertEqual([entry["status"] for entry in step["model_calls"]], ["uncertain", "completed"])
        self.assertEqual(step["model_calls"][0]["billed_micros"], 300)
        self.assertGreater(recovered["spent_micros"], 300)
