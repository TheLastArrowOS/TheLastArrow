import unittest
from pathlib import Path

from pydantic import ValidationError

from thelastarrow.agents import (
    AgentEscalation,
    MockLLM,
    TypedAgentRunner,
    load_prompt,
    run_mock_topic,
)
from thelastarrow.config import ModelConfig
from thelastarrow.enums import GuardianStatus, RunStatus, StepStatus


class AgentTests(unittest.TestCase):
    def test_model_config_rejects_floating_alias(self):
        config = ModelConfig(
            research="mock/research-v1",
            production="mock/production-v1",
            growth="mock/growth-v1",
            guardian="mock/guardian-v1",
        )
        self.assertEqual(config.for_step("GUARDIAN"), "mock/guardian-v1")
        floating = ModelConfig(
            research="latest",
            production="mock/production-v1",
            growth="mock/growth-v1",
            guardian="mock/guardian-v1",
        )
        with self.assertRaises(ValueError):
            floating.for_step("RESEARCH")

    def test_prompt_files_include_preamble_and_charter(self):
        for agent in ("research", "production", "growth", "guardian"):
            prompt = load_prompt(agent)
            self.assertIn("## Charter", prompt)
            self.assertIn("## Standard preamble", prompt)
            self.assertIn("Accuracy outranks engagement", prompt)

    def test_invalid_output_retries_two_then_escalates(self):
        attempts = {"count": 0}

        def invalid_adapter(prompt, payload):
            attempts["count"] += 1
            return {"invented_field": "not allowed"}

        runner = TypedAgentRunner(invalid_adapter)
        with self.assertRaises(AgentEscalation):
            runner.run(
                RunStatus.DEEP_RESEARCH,
                "test prompt",
                {},
                "mock/research-v1",
                "v1",
            )
        self.assertEqual(attempts["count"], 3)

    def test_mock_topic_end_to_end_trace(self):
        result = run_mock_topic()
        self.assertEqual(len(result.claims), 5)
        self.assertEqual(
            {claim.claim_id for claim in result.claims},
            {"C001", "C002", "C003", "C004", "C005"},
        )
        self.assertEqual(result.production.referenced_claim_ids(), {"C001"})
        self.assertIn("C001", result.growth.referenced_claim_ids())
        self.assertEqual(result.guardian_report.status, GuardianStatus.PASS)
        self.assertEqual(
            {trace.status for trace in result.traces},
            {StepStatus.SUCCEEDED},
        )
        self.assertEqual(len(result.fetch_log._by_url), 1)

    def test_mock_adapter_is_validated(self):
        runner = TypedAgentRunner(MockLLM())
        parsed, traces = runner.run(
            RunStatus.GROWTH,
            load_prompt("growth"),
            {},
            "mock/growth-v1",
            "v1",
        )
        self.assertEqual(len(parsed.titles), 10)
        self.assertEqual(traces[0].status, StepStatus.SUCCEEDED)


if __name__ == "__main__":
    unittest.main()
