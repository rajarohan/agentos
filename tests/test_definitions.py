import unittest

from pydantic import ValidationError

from agentos.definitions import RunSpec, StepSpec, WorkflowSpec, demo_workflow, topological_order


class WorkflowDefinitionTests(unittest.TestCase):
    def test_demo_starts_with_two_independent_steps(self):
        self.assertEqual(topological_order(demo_workflow().steps), ["clean", "count", "report"])

    def test_forward_dependency_is_valid(self):
        steps = [
            StepSpec(id="report", kind="combine", depends_on=["extract"]),
            StepSpec(id="extract", kind="normalize"),
        ]
        self.assertEqual(topological_order(steps), ["extract", "report"])

    def test_invalid_graphs_are_rejected(self):
        cases = [
            ([("a", []), ("a", [])], "unique"),
            ([("a", ["unknown"])], "unknown"),
            ([("a", ["a"])], "cycle"),
            ([("a", ["b"]), ("b", ["a"])], "cycle"),
            ([("a", []), ("b", ["a", "a"])], "repeats"),
        ]
        for definitions, error in cases:
            with self.subTest(definitions=definitions):
                with self.assertRaisesRegex(ValidationError, error):
                    WorkflowSpec(
                        name="Bad graph",
                        steps=[
                            StepSpec(id=step_id, kind="combine", depends_on=dependencies)
                            for step_id, dependencies in definitions
                        ],
                    )

    def test_agent_step_requires_instructions(self):
        with self.assertRaisesRegex(ValidationError, "require a prompt or agent_id"):
            StepSpec(id="model", kind="agent")

    def test_run_requires_valid_policy_budget_and_deadline(self):
        request = {"workflow_id": "demo", "input": {"text": "Hello"}}
        for changes in ({"policy": "custom"}, {"budget_micros": -1}, {"deadline_seconds": 0}):
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                RunSpec(**(request | changes))
