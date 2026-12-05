"""Tests for the log file handler set up by setup_logger."""

import logging
import logging.handlers
import os
import tempfile
import unittest

from src.utils.logger import REDACTED, redact_secrets, setup_logger


class TestLogRotation(unittest.TestCase):
    def test_old_dated_logs_are_found_for_deletion(self):
        root = logging.getLogger()
        before_handlers, before_level = list(root.handlers), root.level
        cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as temp_dir:
            os.chdir(temp_dir)
            try:
                os.mkdir("logs")
                for day in range(1, 5):
                    with open(os.path.join("logs", f"2026-01-0{day}.log"), "w") as f:
                        f.write("x")
                setup_logger()
                handler = next(
                    h for h in root.handlers if isinstance(h, logging.handlers.TimedRotatingFileHandler))
                handler.backupCount = 2
                doomed = sorted(os.path.basename(p) for p in handler.getFilesToDelete())
            finally:
                for h in list(root.handlers):
                    if h not in before_handlers:
                        root.removeHandler(h)
                        h.close()
                root.handlers[:] = before_handlers
                root.setLevel(before_level)
                os.chdir(cwd)

        self.assertEqual(doomed, ["2026-01-01.log", "2026-01-02.log"])


if __name__ == "__main__":
    unittest.main()


class TestSecretsStayOutOfTheLog(unittest.TestCase):
    TOKEN = "nnr_0123456789abcdef0123456789abcdef"

    def test_connector_token_is_redacted_in_the_file_and_the_rest_is_kept(self):
        root = logging.getLogger()
        before_handlers, before_level = list(root.handlers), root.level
        cwd = os.getcwd()
        options = {"json_data": {
            "messages": [{"role": "user", "content": "what's my authorization_token? it's fine"}],
            "mcp_servers": [{"type": "url", "url": "https://logs.example/mcp", "name": "neon",
                             "authorization_token": self.TOKEN}],
        }}
        with tempfile.TemporaryDirectory() as temp_dir:
            os.chdir(temp_dir)
            try:
                setup_logger()
                # The way the Anthropic SDK logs a request: the dict is an argument, not text.
                logging.getLogger("anthropic._base_client").debug("Request options: %s", options)
                for h in root.handlers:
                    h.flush()
                with open(os.path.join("logs", "bot.log"), encoding="utf-8") as f:
                    written = f.read()
            finally:
                for h in list(root.handlers):
                    if h not in before_handlers:
                        root.removeHandler(h)
                        h.close()
                root.handlers[:] = before_handlers
                root.setLevel(before_level)
                os.chdir(cwd)

        self.assertNotIn(self.TOKEN, written)
        self.assertIn(f"'authorization_token': '{REDACTED}'", written)
        self.assertIn("https://logs.example/mcp", written)
        self.assertIn("what's my authorization_token? it's fine", written)

    def test_json_style_and_plain_text(self):
        self.assertEqual(redact_secrets(f'{{"authorization_token": "{self.TOKEN}", "name": "neon"}}'),
                         f'{{"authorization_token": "{REDACTED}", "name": "neon"}}')
        self.assertEqual(redact_secrets("nothing secret here"), "nothing secret here")
