import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

from agentos.store import RunLimitExceeded, Store


def workflow(*steps):
    return {"name": "Workflow", "policy": "rules", "steps": list(steps)}


def step(name, *dependencies, retries=0):
    return {"id": name, "kind": "agent", "depends_on": list(dependencies), "retries": retries}


class StoreTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name, "workflow.sqlite3")
        self.store = Store(self.database)
        self.store.init()
        clock = patch("agentos.store.time", return_value=1_000)
        self.clock = clock.start()
        self.addCleanup(clock.stop)

    def test_independent_workers_can_initialize_an_empty_database_concurrently(self):
        path = self.database.with_name("new.sqlite3")
        barrier = Barrier(8)

        def initialize(_):
            barrier.wait(timeout=5)
            Store(path).init()

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(initialize, range(8)))
        self.assertEqual(Store(path).list_runs(), [])

    def test_branches_can_be_claimed_together_and_join_waits_for_both(self):
        definition = workflow(step("left"), step("right"), step("join", "left", "right"))
        run = self.store.create_run(definition, {"text": "test"}, 100, 45)
        definition["steps"][0]["id"] = "mutated after create"
        left = self.store.claim_task("worker-left")
        right = self.store.claim_task("worker-right")
        self.assertEqual((left["task_id"], right["task_id"]), ("left", "right"))
        self.assertEqual(left["input"], {"text": "test"})
        self.assertIsNone(self.store.claim_task("waiting"))
        self.assertTrue(self.store.finish_task(left, "L"))
        self.assertIsNone(self.store.claim_task("waiting"))
        self.assertTrue(self.store.finish_task(right, "R"))
        join = self.store.claim_task("worker-join")
        self.assertEqual(join["dependency_outputs"], {"left": "L", "right": "R"})
        self.assertTrue(self.store.finish_task(join, {"text": "LR"}))

        reopened = Store(self.database)
        result = reopened.get_run(run["run_id"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["result"], {"text": "LR"})
        self.assertEqual(result["workflow"]["steps"][0]["id"], "left")
        self.assertEqual(result["deadline_seconds"], 45)
        self.assertEqual(result["steps"][-1]["attempt_history"][0]["status"], "completed")
        events = reopened.get_events(run["run_id"])
        self.assertEqual(events[0]["type"], "run.queued")
        self.assertEqual(events[-1]["type"], "run.completed")
        self.assertEqual([event["seq"] for event in events], list(range(1, len(events) + 1)))

    def test_budget_reservations_are_atomic_across_store_instances(self):
        run_id = self.store.create_run(workflow(step("a"), step("b")), {}, 10, 45)["run_id"]
        contenders = [self.store.claim_task("worker-a"), self.store.claim_task("worker-b")]
        self.assertEqual([claim["remaining_micros"] for claim in contenders], [10, 10])
        barrier = Barrier(2)

        def reserve(claim):
            shared_store = Store(self.database)
            barrier.wait(timeout=5)
            return shared_store.reserve_model_cost(claim, 7, "mock-small", features=[1.0, 2.0])

        with ThreadPoolExecutor(max_workers=2) as pool:
            successes = list(pool.map(reserve, contenders))
        self.assertCountEqual(successes, [True, False])

        winner = contenders[successes.index(True)]
        loser = contenders[successes.index(False)]
        self.assertFalse(self.store.reserve_model_cost(winner, 0, "other"))
        self.assertEqual(self.store.get_run(run_id)["reserved_micros"], 7)
        self.assertTrue(self.store.finish_task(
            winner, "billed text", cost_micros=2, input_tokens=1, output_tokens=2, reward=0.8,
        ))
        self.assertTrue(self.store.reserve_model_cost(loser, 5, "mock-small"))
        self.assertTrue(self.store.finish_task(loser, "other text", cost_micros=3))
        run = self.store.get_run(run_id)
        self.assertEqual((run["spent_micros"], run["reserved_micros"], run["remaining_micros"]), (5, 0, 5))
        self.assertEqual(len(run["result"]), 2)
        self.assertEqual(self.store.observations(), [
            {"model_id": "mock-small", "features": [1.0, 2.0], "reward": 0.8},
        ])

    def test_expired_call_is_charged_conservatively_and_stale_worker_is_fenced(self):
        run_id = self.store.create_run(workflow(step("model", retries=1)), {}, 100, 45)["run_id"]
        lost = self.store.claim_task("lost", lease_seconds=2)
        self.assertTrue(self.store.reserve_model_cost(lost, 22, "mock-large"))
        self.clock.return_value = 1_001
        self.assertTrue(self.store.heartbeat(lost, lease_seconds=5))
        self.clock.return_value = 1_003
        self.assertIsNone(self.store.claim_task("recovery"))
        self.clock.return_value = 1_006
        recovered = self.store.claim_task("recovery")
        self.assertEqual(recovered["attempt"], 2)
        self.assertEqual(recovered["spent_micros"], 22)
        self.assertEqual(recovered["reserved_micros"], 0)
        self.assertEqual(recovered["tried_models"], ["mock-large"])
        self.assertNotEqual(lost["lease_token"], recovered["lease_token"])
        self.assertFalse(self.store.reserve_model_cost(lost, 1, "mock-small"))
        self.assertFalse(self.store.finish_task(lost, "stale"))
        self.assertFalse(self.store.fail_task(lost, "stale"))
        self.assertFalse(self.store.heartbeat(lost))
        self.assertTrue(self.store.reserve_model_cost(recovered, 10, "mock-small"))
        self.assertTrue(self.store.finish_task(recovered, "recovered", cost_micros=3))
        run = self.store.get_run(run_id)
        model = run["steps"][0]
        self.assertEqual(run["spent_micros"], 25)
        self.assertEqual(run["result"], "recovered")
        self.assertEqual([call["status"] for call in model["model_calls"]], ["uncertain", "completed"])
        self.assertEqual(
            [attempt["status"] for attempt in model["attempt_history"]],
            ["expired", "completed"],
        )

    def test_retry_wait_respects_delay_and_uses_a_new_attempt(self):
        run_id = self.store.create_run(workflow(step("model", retries=2)), {}, 50, 30)["run_id"]
        first = self.store.claim_task("worker")
        self.assertTrue(self.store.reserve_model_cost(first, 8, "mock-large"))
        self.assertTrue(self.store.fail_task(
            first, "Provider rejected request", retryable=True, retry_delay=3, cost_micros=0,
        ))
        run = self.store.get_run(run_id)
        self.assertEqual(run["steps"][0]["status"], "retry_wait")
        self.assertEqual(run["spent_micros"], 0)
        self.clock.return_value = 1_002
        self.assertIsNone(self.store.claim_task("idle"))
        self.clock.return_value = 1_003
        second = self.store.claim_task("worker")
        self.assertEqual(second["attempt"], 2)
        self.assertEqual(second["tried_models"], ["mock-large"])
        self.assertTrue(self.store.fail_task(second, "Non-retryable"))
        self.assertEqual(self.store.get_run(run_id)["status"], "failed")
        self.assertIsNone(self.store.claim_task("idle"))

    def test_deadline_cancels_in_flight_calls_and_past_due_queued_runs(self):
        running_id = self.store.create_run(workflow(step("model"), step("join", "model")), {}, 50, 4)["run_id"]
        claimed = self.store.claim_task("worker", lease_seconds=30)
        self.assertTrue(self.store.reserve_model_cost(claimed, 17, "mock-large"))
        queued_id = self.store.create_run(workflow(step("queued")), {}, 50, 4)["run_id"]
        self.clock.return_value = 1_004
        self.assertFalse(self.store.finish_task(claimed, "Late answer"))
        self.assertIsNone(self.store.claim_task("worker"))

        running = self.store.get_run(running_id)
        self.assertEqual(running["status"], "failed")
        self.assertEqual(running["spent_micros"], 17)
        self.assertEqual([task["status"] for task in running["steps"]], ["cancelled", "cancelled"])
        self.assertEqual(self.store.get_run(queued_id)["error"], "Run deadline exceeded")

    def test_cancel_scope_and_event_pagination(self):
        run_id = self.store.create_run(workflow(step("model")), {}, 10, 30, "customer")["run_id"]
        self.assertEqual(self.store.list_runs("default"), [])
        self.assertEqual(self.store.list_runs("customer")[0]["run_id"], run_id)
        self.assertIsNone(self.store.get_run(run_id, "different"))
        self.assertIsNone(self.store.cancel_run(run_id, "different"))
        self.assertIsNone(self.store.get_events(run_id, "different"))

        claimed = self.store.claim_task("worker")
        self.assertTrue(self.store.reserve_model_cost(claimed, 3, "mock-small"))
        cancelled = self.store.cancel_run(run_id, "customer")
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(cancelled["spent_micros"], 3)
        self.assertFalse(self.store.finish_task(claimed, "Too late"))
        self.assertEqual(self.store.get_events(run_id, "customer", after=1, limit=1)[0]["seq"], 2)
        self.assertEqual(self.store.get_events(run_id, "customer", after=500), [])
        self.assertEqual(self.store.cancel_run(run_id, "customer"), cancelled)

    def test_rejects_invalid_graphs_before_writing_any_runs(self):
        invalid = [
            workflow(),
            workflow(step("same"), step("same")),
            workflow(step("unknown", "absent")),
            workflow(step("left", "right"), step("right", "left")),
            workflow(step("duplicate"), step("next", "duplicate", "duplicate")),
            workflow(step("negative", retries=-1)),
        ]
        for definition in invalid:
            with self.subTest(definition=definition), self.assertRaises(ValueError):
                self.store.create_run(definition, {}, 0, 30)
        self.assertEqual(self.store.list_runs(), [])

    def test_project_limit_serializes_concurrent_submissions(self):
        barrier = Barrier(2)

        def submit():
            store = Store(self.database)
            barrier.wait(timeout=5)
            try:
                return store.create_run(workflow(step("task")), {}, 10, 30, max_active_runs=1)["run_id"]
            except RunLimitExceeded:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            submissions = list(pool.map(lambda _: submit(), range(2)))
        accepted = [run_id for run_id in submissions if run_id is not None]
        self.assertEqual(len(accepted), 1)
        self.assertIsNotNone(self.store.create_run(
            workflow(step("task")), {}, 10, 30, "other-project", max_active_runs=1,
        ))
        self.store.cancel_run(accepted[0])
        self.assertIsNotNone(self.store.create_run(
            workflow(step("task")), {}, 10, 30, max_active_runs=1,
        ))


@unittest.skipUnless(os.getenv("AGENTOS_TEST_POSTGRES_URL"), "PostgreSQL test URL is optional")
class PostgresStoreTests(unittest.TestCase):
    def test_postgres_init_transaction_and_full_lifecycle(self):
        # The test database must be dedicated to AgentOS test runs.
        store = Store(os.environ["AGENTOS_TEST_POSTGRES_URL"])
        store.init()
        project = "postgres-test-" + str(uuid4())
        run_id = store.create_run(workflow(step("single")), {}, 5, 20, project)["run_id"]
        try:
            task = store.claim_task("postgres-test-worker")
            self.assertEqual(task["run_id"], run_id)
            self.assertTrue(store.reserve_model_cost(task, 5, "mock-small"))
            self.assertTrue(store.finish_task(task, "persisted", cost_micros=4))
            run = store.get_run(run_id, project)
            self.assertEqual(run["result"], "persisted")
            self.assertEqual(run["spent_micros"], 4)
        finally:
            with store.transaction(write=True) as db:
                db.execute("DELETE FROM engine_runs WHERE id = ? AND project_id = ?", (run_id, project))


if __name__ == "__main__":
    unittest.main()
