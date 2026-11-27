from __future__ import annotations

import unittest

from backend.architectos.chat_memory import (
    evaluate_chat_turn,
    extract_durable_facts,
    is_chitchat_user_message,
)


class ChatMemoryGateTests(unittest.TestCase):
    def test_chitchat_detected(self) -> None:
        for text in ("привет", "как дела?", "hello!", "thanks", "ok"):
            self.assertTrue(is_chitchat_user_message(text), text)

    def test_strict_keeps_architecture_decision(self) -> None:
        verdict = evaluate_chat_turn(
            "Architecture decision: use Redis for session cache with 15m TTL.",
            "Agreed. We will use Redis with 15 minute TTL.",
            mode="strict",
        )
        self.assertTrue(verdict.keep)
        self.assertTrue(verdict.facts)
        self.assertIn("Redis", verdict.facts[0]["text"])

    def test_strict_skips_long_polite_reply_to_greeting(self) -> None:
        assistant = "Hello! I'm doing well, thanks for asking. " * 20
        verdict = evaluate_chat_turn("как дела?", assistant, mode="strict")
        self.assertFalse(verdict.keep)
        self.assertEqual(verdict.reason, "chitchat")

    def test_off_mode(self) -> None:
        verdict = evaluate_chat_turn(
            "Architecture decision: never store secrets in git.",
            "Understood.",
            mode="off",
        )
        self.assertFalse(verdict.keep)

    def test_extract_facts_prefers_user_statement(self) -> None:
        facts = extract_durable_facts(
            "Constraint: never commit API keys to the repository.",
            "Okay, I will remember that rule.",
        )
        self.assertTrue(facts)
        self.assertIn("API keys", facts[0]["text"])

    def test_a_list_of_rules_yields_statements_without_the_list_markers(self) -> None:
        verdict = evaluate_chat_turn(
            "1. Never commit directly to main.\n- Always run pytest before pushing.\n• Never store secrets in git.\n2) Always tag releases.",
            "",
            mode="strict",
        )
        self.assertEqual(
            [fact["text"] for fact in verdict.facts],
            ["Never commit directly to main.", "Always run pytest before pushing.", "Never store secrets in git.", "Always tag releases."],
        )
        single = extract_durable_facts("- Constraint: the nightly export never runs on weekends.", "")
        self.assertEqual([fact["text"] for fact in single], ["Constraint: the nightly export never runs on weekends."])
        # Too short for the extractor: the strict fallback keeps the whole line, still without its marker.
        fallback = evaluate_chat_turn("- Never use tabs.", "", mode="strict")
        self.assertEqual([fact["text"] for fact in fallback.facts], ["Never use tabs."])

    def test_a_leading_symbol_that_is_content_stays_in_the_statement(self) -> None:
        for statement in (
            "> 100 ms responses are always logged as slow by the gateway",
            "* is never allowed in CORS origins of the gateway",
            "# of retries must never exceed 3 for the billing export",
            "* * * * * is the cron that must always run the billing sync",
            "- 5 is the maximum number of retries, never more",
        ):
            with self.subTest(statement=statement):
                self.assertEqual([fact["text"] for fact in extract_durable_facts(statement, "")], [statement])
        fallback = evaluate_chat_turn("* is never set.", "", mode="strict")
        self.assertEqual([fact["text"] for fact in fallback.facts], ["* is never set."])

    def test_facts_from_memory_blob_splits_durable_lines(self) -> None:
        from backend.architectos.chat_memory import facts_from_memory_blob

        facts = facts_from_memory_blob(
            "Never commit directly to main.\nRemember: the team prefers pytest for unit tests."
        )
        self.assertGreaterEqual(len(facts), 2)

    def test_facts_from_memory_blob_keeps_single_paragraph(self) -> None:
        from backend.architectos.chat_memory import facts_from_memory_blob

        self.assertEqual(
            facts_from_memory_blob("Never commit API keys to the git repository."),
            [],
        )


if __name__ == "__main__":
    unittest.main()
