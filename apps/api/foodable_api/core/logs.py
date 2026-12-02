"""The api's log lines, written as Bun's console writes them.

A tool's argument reaches an error message with its lone surrogates (``JSON.parse``
keeps them), and a strict UTF-8 stream refuses one: Python's logging then prints
"--- Logging error ---" and drops the line. Bun writes each lone surrogate as U+FFFD,
so the formatter does too.
"""

import logging
import sys
from typing import TextIO

from foodable_api.core.js_text import to_usv


class UsvFormatter(logging.Formatter):
    """A formatter whose whole line, traceback included, is well-formed text."""

    def format(self, record: logging.LogRecord) -> str:
        return to_usv(super().format(record))


def usv_handler(stream: TextIO) -> logging.Handler:
    """A handler that writes each record's message, lone surrogates as U+FFFD."""
    handler = logging.StreamHandler(stream)
    handler.setFormatter(UsvFormatter("%(message)s"))
    return handler


def configure_logging(stream: TextIO | None = None) -> None:
    """The process's root logger: INFO and up, one message per line, to stdout."""
    logging.basicConfig(
        level=logging.INFO, handlers=[usv_handler(stream or sys.stdout)]
    )


__all__ = ["UsvFormatter", "configure_logging", "usv_handler"]
