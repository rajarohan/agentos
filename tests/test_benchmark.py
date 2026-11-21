import unittest

from agentos.benchmark import run_benchmark


class BenchmarkTests(unittest.TestCase):
    def test_identical_seed_and_limits_produce_identical_results(self):
        result = run_benchmark(seed=7, train_cases=30, test_cases=40)
        self.assertEqual(result, run_benchmark(seed=7, train_cases=30, test_cases=40))
        self.assertTrue(result["synthetic"])
        self.assertEqual(result["datasets"], {"train_cases": 30, "test_cases": 40})
        by_policy = {metrics["policy"]: metrics for metrics in result["policies"]}
        self.assertEqual(set(by_policy), {"cheapest", "strongest", "rules", "adaptive"})
        self.assertEqual(by_policy["strongest"]["quality"], 1.0)
        self.assertLess(by_policy["cheapest"]["quality"], 1.0)
        self.assertLess(by_policy["cheapest"]["total_cost_micros"], by_policy["strongest"]["total_cost_micros"])
        for policy in by_policy.values():
            self.assertEqual(sum(policy["model_counts"].values()), 40)

    def test_policies_obey_common_admission_limits(self):
        result = run_benchmark(train_cases=10, test_cases=15, deadline_ms=50)
        for policy in result["policies"]:
            self.assertEqual(policy["model_counts"], {"mock-small": 15})
            self.assertLessEqual(policy["p95_latency_ms"], 50)
        no_budget = run_benchmark(train_cases=10, test_cases=15, budget_micros=0)
        for policy in no_budget["policies"]:
            self.assertEqual(policy["limit_rejections"], 15)
            self.assertEqual(policy["failures"], 15)
            self.assertEqual(policy["total_cost_micros"], 0)
            self.assertIsNone(policy["p95_latency_ms"])
