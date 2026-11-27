import io
import logging
import unittest

from rich.console import Console
from rich.logging import RichHandler

from app.core.logger import get_logger


class TestLoggerFormatting(unittest.TestCase):
    def test_consecutive_logs_always_include_date_and_time(self):
        buffer = io.StringIO()
        test_console = Console(file=buffer, force_terminal=False, width=120)
        logger = get_logger("TEST-LOGGER")
        rich_handler = next(
            h for h in logging.getLogger().handlers if isinstance(h, RichHandler)
        )
        rich_handler.console = test_console

        logger.info("first message")
        logger.info("second message")

        lines = [line for line in buffer.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(lines), 2)
        for line in lines:
            self.assertRegex(line, r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\s+INFO")

        get_logger()
