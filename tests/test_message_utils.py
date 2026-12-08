"""Tests for stateless message formatting helpers."""

import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

from src.utils import message_utils


class TestMessageUtils(unittest.TestCase):
    def test_format_attachment_message_handles_single_and_list(self):
        attachment = SimpleNamespace(url="https://cdn.example/one.png")
        second = SimpleNamespace(url="https://cdn.example/two.png")

        self.assertEqual(
            message_utils.format_attachment_message(attachment, "hello"),
            "> https://cdn.example/one.png\n> hello",
        )
        self.assertEqual(
            message_utils.format_attachment_message([attachment, None, second], "hello"),
            "> https://cdn.example/one.png\n> https://cdn.example/two.png\n> hello",
        )

    def test_format_prompt_message_prefixes_prompt(self):
        self.assertEqual(message_utils.format_prompt_message("hello"), "> hello")

    def test_format_discord_timestamp_uses_tz_env(self):
        created_at = datetime(2024, 1, 1, 12, 0, 0, tzinfo=timezone.utc)

        with patch.dict("os.environ", {"TZ": "America/Denver"}, clear=False):
            formatted = message_utils.format_discord_timestamp(created_at)

        self.assertEqual(formatted, "2024-01-01 05:00:00")

    def test_clean_reply_handles_quotes_prefixes_mentions_and_escapes(self):
        raw = '"[2024-01-01 12:00:00] [123456] <@999>: assistant: Hello\\nworld"'

        cleaned = message_utils.clean_reply(raw, bot_id=999)

        self.assertEqual(cleaned, "Hello\nworld")

    def test_clean_reply_fixes_broken_mentions_and_keeps_nonempty_original(self):
        raw = '<@1234: hi there'

        cleaned = message_utils.clean_reply(raw)

        self.assertEqual(cleaned, 'hi there')

    def test_clean_reply_returns_original_when_stripping_would_empty_it(self):
        raw = 'assistant: '

        cleaned = message_utils.clean_reply(raw)

        self.assertEqual(cleaned, 'assistant:')


class TestRestoreAnsiEscapes(unittest.TestCase):
    ESC = "\x1b"

    def test_bare_codes_in_an_ansi_block_get_their_esc(self):
        # What Sonnet sent on 2026-12-08: the codes with no ESC in front.
        raw = "Here's a demo:\n\n```ansi\n[1;31m▄▄▄[0m\n[1;33m█ AMAZON █[0m\n```\n\nNeat."
        cleaned = message_utils.clean_reply(raw)
        self.assertIn(f"```ansi\n{self.ESC}[1;31m▄▄▄{self.ESC}[0m\n{self.ESC}[1;33m█ AMAZON █{self.ESC}[0m\n```", cleaned)
        self.assertTrue(cleaned.endswith("Neat."))

    def test_spelled_out_and_real_escapes_become_one_esc(self):
        raw = "```ansi\n\\u001b[32mgreen \\033[0m \x1b[34mblue ␛[0m\n```"
        self.assertEqual(
            message_utils.restore_ansi_escapes(raw),
            f"```ansi\n{self.ESC}[32mgreen {self.ESC}[0m {self.ESC}[34mblue {self.ESC}[0m\n```",
        )

    def test_text_outside_ansi_blocks_is_left_alone(self):
        raw = "Arrays look like [0m here.\n```python\nx = a[0m]\n```\n```ansi\n[31mred\n```"
        cleaned = message_utils.restore_ansi_escapes(raw)
        self.assertIn("Arrays look like [0m here.", cleaned)
        self.assertIn("x = a[0m]", cleaned)
        self.assertIn(f"{self.ESC}[31mred", cleaned)

    def test_an_unclosed_block_mid_stream_is_handled(self):
        self.assertEqual(message_utils.restore_ansi_escapes("```ansi\n[1;31m▄▄"), f"```ansi\n{self.ESC}[1;31m▄▄")
