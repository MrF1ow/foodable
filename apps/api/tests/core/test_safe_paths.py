"""core/safe_paths.py: a sign-in returns only to a safe share path (no open redirect)."""

import pytest

from foodable_api.core.safe_paths import safe_return_path, safe_share_path


@pytest.mark.parametrize(
    ("path", "kept"),
    [
        ("/share", "/share"),
        (
            "/share?url=https%3A%2F%2Fx.test&text=a%0Ab",
            "/share?url=https%3A%2F%2Fx.test&text=a%0Ab",
        ),
        ("/share/probe?x=1", "/share/probe?x=1"),
        ("/share#frag", "/share"),
    ],
)
def test_share_paths_are_kept(path: str, kept: str) -> None:
    assert safe_share_path(path) == kept


@pytest.mark.parametrize(
    "path",
    [
        "",
        "share",
        "//evil.example/share",
        "https://evil.example/share",
        "/share/../settings",
        "/share/%2e%2e/x",
        "/sh\\are",
        "/share\n",
        "/settings",
        "/share/other",
        "/" + "a" * (64 * 1024),
    ],
)
def test_anything_else_is_refused(path: str) -> None:
    assert safe_share_path(path) is None


def test_the_return_path_falls_back_to_the_root() -> None:
    assert safe_return_path(None) == "/"
    assert safe_return_path("https://evil.example/") == "/"
    assert safe_return_path(" /share?x=1 ") == "/share?x=1"


# TS runs decodeURIComponent over everything before "?", a fragment included, and
# refuses the path when it throws; the answers come from running TS in bun 1.4.4.
@pytest.mark.parametrize(
    ("path", "ts_answer"),
    [
        ("/share/probe#%zz", None),
        ("/share#%", None),
        ("/share#%4", None),
        ("/share#/share%20|%zz", None),
        ("/share/probe#%?", None),
        ("/share#%C3", None),
        ("/share#%ED%A0%80", None),
        ("/share#%E6%BC%A2", "/share"),
        ("/share?x=%zz", "/share?x=%zz"),
    ],
)
def test_a_malformed_escape_before_the_query_is_refused_as_ts_refuses_it(
    path: str, ts_answer: str | None
) -> None:
    assert safe_share_path(path) == ts_answer
