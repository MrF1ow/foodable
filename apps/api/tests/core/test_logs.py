"""core/logs.py: a log line with a lone surrogate is written, as Bun writes it."""

import io
import logging

from foodable_api.core.logs import usv_handler


def _strict_utf8() -> tuple[io.BytesIO, io.TextIOWrapper]:
    raw = io.BytesIO()
    return raw, io.TextIOWrapper(raw, encoding="utf-8", errors="strict")


def test_a_line_with_a_lone_surrogate_is_written_with_u_fffd() -> None:
    raw, stream = _strict_utf8()
    logger = logging.getLogger("tests.core.test_logs.surrogate")
    logger.propagate = False
    logger.addHandler(usv_handler(stream))
    try:
        try:
            raise ValueError("date is invalid (someday\ud800)")
        except ValueError as err:
            logger.warning(
                "[analytics] get_water error=validation 1ms user=u: %s",
                err,
                exc_info=True,
            )
    finally:
        logger.handlers.clear()
    stream.flush()
    written = raw.getvalue().decode("utf-8")
    assert written.startswith(
        "[analytics] get_water error=validation 1ms user=u: "
        "date is invalid (someday�)\n"
    )
    assert "ValueError: date is invalid (someday�)" in written
