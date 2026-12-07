"""How a parity check compares what a tool answers with what the TS server recorded.

Most of a recorded tool error is compared byte for byte: ``Error: <message>`` for a
thrown domain error and any text a handler returns itself. One form cannot be: the text
of an argument refusal, ``Input validation error: Invalid arguments for tool <name>:
<path>: <message>``. The message after the path is zod's wording on the TypeScript
server (``Too small: expected string to have >=1 characters``) and pydantic's on this one
(``String should have at least 1 character``). The library words them, so core keeps
pydantic's and the comparison drops them: two refusals match when they name the same
tool and the same argument paths in the same order. ``validation_shape`` is that rule;
the replay of the recorded goldens calls it and nothing else for these texts.
"""

import json
import re

from tests.support.sample_tools import GOLDENS

_VALIDATION = re.compile(
    r"Input validation error: Invalid arguments for tool (\w+): (.*)", re.DOTALL
)
# An issue is ``<dotted path>: <message>``, issues are joined by ", ". A path never
# holds a space, so a message that holds ", " is not read as another issue unless it
# then looks like ``word: ``.
_ISSUE_PATH = re.compile(r"(?:^|, )([A-Za-z_][\w.\-]*): ")

type Shape = tuple[str, tuple[str, ...]]


def validation_shape(text: str) -> Shape | None:
    """``(tool, issue paths)`` of an argument refusal, or ``None`` for any other text."""
    found = _VALIDATION.fullmatch(text)
    if found is None:
        return None
    return found.group(1), tuple(_ISSUE_PATH.findall(found.group(2)))


def recorded_tool_errors() -> list[tuple[str, str, dict[str, object]]]:
    """Every ``isError`` result the TS server recorded: ``(tool, call id, result)``."""
    errors: list[tuple[str, str, dict[str, object]]] = []
    for path in sorted(GOLDENS.glob("*.json")):
        golden = json.loads(path.read_text(encoding="utf-8"))
        for call in golden["calls"]:
            result = call["outcome"].get("result")
            if result is not None and result.get("isError"):
                errors.append((path.stem, call["id"], result))
    return errors


def recorded_call(tool: str, call_id: str) -> dict[str, object]:
    """One recorded call of ``tool``, by its id (``create_share_link#2``)."""
    path = GOLDENS / f"{tool}.json"
    for call in json.loads(path.read_text(encoding="utf-8"))["calls"]:
        if call["id"] == call_id:
            return call
    raise AssertionError(f"{tool}: no recorded call {call_id}")
