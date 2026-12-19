"""Unit tests for explicit config loading."""

import unittest
from unittest.mock import mock_open, patch

import src.config as config_module
from src.config import (
    DEFAULT_SYSTEM_PROMPT,
    load_config,
    get_system_prompt,
    resolve_env_file_path,
)


class TestConfig(unittest.TestCase):
    def test_user_status_lines_are_read_per_person_and_tidied(self):
        data = (
            '{"1": ["wondering what he broke", "  two\\nlines.  ", ""],'
            ' "2": {"*": "bracing...", "drawing...": ["against my better judgment"], "bad": 5},'
            ' "3": "not a list"}'
        )
        with patch("builtins.open", mock_open(read_data=data)):
            self.assertEqual(config_module.get_user_status_lines(1),
                             {"*": ["wondering what he broke...", "two lines..."]})
            self.assertEqual(config_module.get_user_status_lines(2),
                             {"*": ["bracing..."], "drawing...": ["against my better judgment..."]})
            self.assertEqual(config_module.get_user_status_lines(3), {})
            self.assertEqual(config_module.get_user_status_lines(4), {})
        with patch("builtins.open", side_effect=FileNotFoundError):
            self.assertEqual(config_module.get_user_status_lines(1), {})
            self.assertEqual(config_module.get_owner_notes(), {})

    def test_owner_notes_keep_text_entries_in_a_fixed_order(self):
        data = '{"20": "  second  ", "10": "first", "30": "", "40": ["not text"]}'
        with patch("builtins.open", mock_open(read_data=data)):
            notes = config_module.get_owner_notes()
        self.assertEqual(list(notes.items()), [("10", "first"), ("20", "second")])

    def test_load_config_uses_explicit_mapping(self):
        config = load_config(
            env={
                "DEFAULT_MODEL": "gpt-test",
                "REPLY_TO_MENTIONS": "false",
                "INCLUDE_NUM_CHATLINES": "42",
            },
            load_env_file=False,
        )

        self.assertEqual(config.default_model, "gpt-test")
        self.assertFalse(config.reply_to_mentions)
        self.assertEqual(config.include_num_chatlines, 42)

    @patch("src.config.load_resolved_env_file")
    def test_load_config_can_control_dotenv_loading(self, mock_load_resolved_env_file):
        load_config(env={}, load_env_file=True)
        mock_load_resolved_env_file.assert_called_once_with({})

    @patch("src.config.find_dotenv")
    def test_resolve_env_file_path_prefers_explicit_env_file(self, mock_find_dotenv):
        result = resolve_env_file_path({"CMWGPT_ENV_FILE": ".env.production"})

        self.assertEqual(result, ".env.production")
        mock_find_dotenv.assert_not_called()

    @patch("src.config.find_dotenv")
    def test_resolve_env_file_path_prefers_dotenv_production_over_dotenv(self, mock_find_dotenv):
        mock_find_dotenv.side_effect = ["/tmp/.env.production", "/tmp/.env"]

        result = resolve_env_file_path({})

        self.assertEqual(result, "/tmp/.env.production")
        mock_find_dotenv.assert_called_once_with(".env.production", usecwd=True)

    @patch("src.config.find_dotenv")
    def test_resolve_env_file_path_falls_back_to_dotenv(self, mock_find_dotenv):
        mock_find_dotenv.side_effect = ["", "/tmp/.env"]

        result = resolve_env_file_path({})

        self.assertEqual(result, "/tmp/.env")

    def test_get_config_loads_once_and_caches(self):
        config_module._cached_config = None
        try:
            with patch.object(
                config_module, "load_config", wraps=config_module.load_config
            ) as mock_load:
                first = config_module.get_config()
                second = config_module.get_config()

            self.assertIs(first, second)
            mock_load.assert_called_once()
        finally:
            config_module._cached_config = None

    def test_get_system_prompt_replaces_timestamp(self):
        with patch(
            "builtins.open",
            mock_open(read_data="Today is [[CURRENT_DATE_AND_TIME]]"),
        ):
            result = get_system_prompt()

        self.assertNotIn("[[CURRENT_DATE_AND_TIME]]", result)
        # The date only, so the cached system prompt stays the same all day.
        self.assertRegex(result, r"^Today is \d{4}-\d{2}-\d{2} \(\w+day\)$")

    def test_get_system_prompt_falls_back_when_file_missing(self):
        with patch("builtins.open", side_effect=FileNotFoundError):
            result = get_system_prompt()

        self.assertEqual(result, DEFAULT_SYSTEM_PROMPT)

    def test_get_system_prompt_warns_once_per_missing_file(self):
        import src.config as config_module

        config_module._missing_prompt_files_warned.discard("missing_prompt.txt")
        try:
            with patch("builtins.open", side_effect=FileNotFoundError), patch.object(
                config_module.logger, "warning"
            ) as mock_warning:
                first = get_system_prompt("missing_prompt.txt")
                second = get_system_prompt("missing_prompt.txt")

            self.assertEqual(first, DEFAULT_SYSTEM_PROMPT)
            self.assertEqual(second, DEFAULT_SYSTEM_PROMPT)
            mock_warning.assert_called_once()
            message, *args = mock_warning.call_args.args
            self.assertIn("missing_prompt.txt", message % tuple(args))
        finally:
            config_module._missing_prompt_files_warned.discard("missing_prompt.txt")


if __name__ == "__main__":
    unittest.main()


def test_logs_channel_comes_from_discord_channel_id():
    from src.config import load_config

    assert load_config({"DISCORD_CHANNEL_ID": " 1234 "}, load_env_file=False).logs_channel_id == 1234
    assert load_config({"DISCORD_CHANNEL_ID": ""}, load_env_file=False).logs_channel_id is None
    assert load_config({}, load_env_file=False).logs_channel_id is None


def test_allowed_bot_ids_take_commas_spaces_and_mentions():
    from src.config import load_config

    config = load_config({"ALLOWED_BOT_IDS": "1580516108182495236, <@42> 7,junk"}, load_env_file=False)
    assert config.allowed_bot_ids == frozenset({1580516108182495236, 42, 7})
    assert load_config({}, load_env_file=False).allowed_bot_ids == frozenset()
