"""Paths safe to print in a log line: a bearer secret in a path never reaches it."""

import re
from urllib.parse import unquote

# Paths whose next segment is a bearer secret or a sign-in handle: everything after
# the prefix is dropped from a log line. The first two are the web's own (``net.ts``);
# a share view carries the share link's token, the whole credential for its page,
# and a login session's id is the handle of a pending sign-in.
SECRET_PATH_PREFIXES: tuple[tuple[str, ...], ...] = (
    ("exports",),
    ("s",),
    ("api", "v1", "recipes", "share-views"),
    ("auth", "login-sessions"),
)


def redact_path_for_access_log(path: str) -> str:
    """A path safe to print: whatever follows a ``SECRET_PATH_PREFIXES`` prefix
    (``/s/<token>``, ``/api/v1/recipes/share-views/<token>``, …) goes.

    The match runs on the path the router sees (one percent-decode, ``%25`` kept
    encoded) with repeated slashes collapsed and case ignored, so no spelling of the
    prefix logs a token.
    """
    decoded = unquote(path.replace("%25", "%2525")) if "%" in path else path
    parts = re.sub(r"/{2,}", "/", decoded).split("/")[1:]
    lowered = [p.lower() for p in parts]
    for prefix in SECRET_PATH_PREFIXES:
        size = len(prefix)
        if tuple(lowered[:size]) == prefix and "/".join(parts[size:]):
            return "/" + "/".join(prefix) + "/[redacted]"
    return path
