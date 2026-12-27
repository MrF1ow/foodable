"""The api answers every recorded call as the TypeScript server did.

One test per recorded call and era, named ``<domain>-<tool>-<call id>-<era>``, so one
domain runs its own with ``-k``, and one per viewer and era for the whole recorded
``tools/list`` (every entry of it, keyed by tool, so a failure names the tools):

    uv run pytest tests/parity/test_parity.py -k "water or weight"

The calls of each era run in ``calls.ts`` order against one seeded database, as the
recording did (``tests/support/parity_replay.py``). A tool not in ``PORTED``
(``tests/support/parity_ported.py``) is skipped, not failed: its golden waits for
the change that ports it. The list is declared, not read off the registry, and must
equal what the registry registers, so a tool that drops out of registration fails
here.
"""

import hashlib
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from typing import Any, cast

import pytest
from fastmcp import FastMCP

from foodable_api import version as package_version
from foodable_api.core.js_text import json_stringify
from foodable_api.registry import DOMAINS
from tests.support.mcp import ERAS, schema_text
from tests.support.parity import validation_shape
from tests.support.parity_normalize import (
    MintedIds,
    js_json,
    make_normalizer,
    normalize_call,
    sort_keys,
)
from tests.support.parity_ported import (
    API_ONLY_TOOLS,
    EXPECTED_FAIL,
    MISSING,
    PARTLY_UNREPLAYED,
    PORTED,
    DeliberateChange,
    Edit,
    Unreplayed,
    apply_edits,
)
from tests.support.parity_ported import (
    DELIBERATE_CHANGES as PORTED_DELIBERATE_CHANGES,
)
from tests.support.parity_replay import (
    ABSENT,
    INSTANT,
    VIEWERS,
    Call,
    EraReplays,
    as_running,
    build_template,
    calls_ts_order,
    drop_database,
    find_bun,
    for_era,
    load_envelope,
    load_goldens,
    load_lists,
    load_token_use,
    ordered_calls,
    server_info_problem,
)
from tests.support.pg import TempPostgres, running_in_ci
from tests.support.widgets_dist import built_widgets

# A quick log's numbers are one serving's, so the food it makes holds no weight per
# piece (the recording is of a server that stored 100 g, which every reader then took
# for a weight). The three recorded quick logs differ from it in that one field.
QUICK_LOG_WITHOUT_A_WEIGHT = DeliberateChange(
    "the food a quick log makes holds the numbers of one serving and no weight per "
    "piece: its grams_per_each is null where the recording has 100",
    (Edit(("rows", "foods", "inserted", 0, "grams_per_each"), 100, None),),
)

DELIBERATE_CHANGES: dict[str, DeliberateChange] = {
    **PORTED_DELIBERATE_CHANGES,
    "log_meal#1": QUICK_LOG_WITHOUT_A_WEIGHT,
    "log_meal#10": QUICK_LOG_WITHOUT_A_WEIGHT,
    "log_meal#11": QUICK_LOG_WITHOUT_A_WEIGHT,
}

GOLDENS = load_goldens()
ENVELOPE = load_envelope()
LISTS, LIST_ENVELOPES = load_lists()

# The text resources, each with the tool whose port brings it: its read is
# checked once that tool is in PORTED. The widgets' ``ui://`` resources are always
# checked: the recording holds each one's sha256 and length, not its text.
TEXT_RESOURCES = {
    "nutrition://weekly-summary": "get_trends",
    "household://weekly-digest": "get_household_digest",
}
RESOURCES = [r["uri"] for r in LISTS["household"]["resources"]]


# Era first: one era's database is open at a time (the api's pools are process-wide),
# so all of one era's tests run before the other's.
def _call_params() -> list[Any]:
    params: list[Any] = []
    for era in ERAS:
        for tool, golden in GOLDENS.items():
            for call in golden["calls"]:
                params.append(
                    pytest.param(
                        tool,
                        call["id"],
                        era,
                        id=f"{golden['domain']}-{tool}-{call['id']}-{era}",
                    )
                )
    return params


async def _registered() -> frozenset[str]:
    """Every tool a registry domain registers, whatever the viewer."""
    mcp = FastMCP("parity")
    for domain in DOMAINS:
        if domain.register_tools is not None:
            domain.register_tools(mcp)
    return frozenset(t.name for t in await mcp.list_tools(run_middleware=False))


@pytest.fixture(scope="module")
def ported() -> frozenset[str]:
    """The declared list: a tool in it whose registration is gone runs its goldens,
    and they fail, instead of skipping."""
    return PORTED


async def test_the_ported_tools_are_exactly_the_registered_ones() -> None:
    registered = await _registered()
    assert sorted(PORTED - registered) == [], "declared ported but not registered"
    assert sorted(registered - PORTED - API_ONLY_TOOLS) == [], (
        "registered but not declared in PORTED or API_ONLY_TOOLS"
    )


def test_every_ported_tool_has_goldens() -> None:
    assert sorted(PORTED - GOLDENS.keys()) == []


@pytest.fixture(scope="module")
def calls() -> list[Call]:
    if find_bun() is None:
        reason = "bun not found: the replay reads its call order from calls.ts"
        if running_in_ci():
            pytest.fail(reason, pytrace=False)
        pytest.skip(reason)
    return ordered_calls(calls_ts_order(), GOLDENS)


@pytest.fixture(scope="module")
def minted(calls: list[Call]) -> MintedIds:
    """Which call minted an id, by the calls' stable ids in ``calls.ts`` order."""
    return MintedIds([c.id for c in calls])


@pytest.fixture(scope="module")
async def parity_template(pg: TempPostgres) -> AsyncIterator[str]:
    name = await build_template(pg)
    yield name
    drop_database(pg, name)


@pytest.fixture(scope="module")
async def replays(
    pg: TempPostgres,
    parity_template: str,
    ported: frozenset[str],
    calls: list[Call],
) -> AsyncIterator[EraReplays]:
    """The replay of the era a test asks for; one is open at a time."""
    held = EraReplays(pg, parity_template, DOMAINS, ported, calls)
    try:
        yield held
    finally:
        await held.close()


def _skip_unported(tool: str, ported: frozenset[str]) -> None:
    if tool not in ported:
        pytest.skip(f"{tool} is not ported yet")


def test_every_expected_failure_names_a_recorded_call_of_a_ported_tool() -> None:
    recorded = {
        call["id"]: tool for tool, golden in GOLDENS.items() for call in golden["calls"]
    }
    named = [*EXPECTED_FAIL, *PARTLY_UNREPLAYED, *DELIBERATE_CHANGES]
    assert sorted(k for k in named if recorded.get(k) not in PORTED) == []
    assert set(EXPECTED_FAIL).isdisjoint(PARTLY_UNREPLAYED)
    assert set(DELIBERATE_CHANGES).isdisjoint({*EXPECTED_FAIL, *PARTLY_UNREPLAYED})


async def held_to_expectation(
    call_id: str,
    check: Callable[[], Awaitable[None]],
    expected: Mapping[str, str] = EXPECTED_FAIL,
    listed_in: str = "EXPECTED_FAIL",
) -> None:
    """Runs ``check``; a call in ``expected`` must still fail it (a strict expected
    failure), and fails the test once it answers as recorded, so the entry goes."""
    reason = expected.get(call_id)
    if reason is None:
        await check()
        return
    try:
        await check()
    except AssertionError as error:
        pytest.xfail(f"{reason}: {str(error).splitlines()[0]}")
    pytest.fail(
        f"{call_id} now answers as recorded: remove it from {listed_in} in "
        f"tests/support/parity_ported.py ({reason})",
        pytrace=False,
    )


async def test_an_expected_failure_fails_the_run_once_it_answers_as_recorded() -> None:
    async def matches() -> None:
        return None

    async def differs() -> None:
        raise AssertionError("rows")

    expected = {"tool#2": "checked later"}
    with pytest.raises(pytest.fail.Exception, match="remove it from EXPECTED_FAIL"):
        await held_to_expectation("tool#2", matches, expected)
    with pytest.raises(pytest.xfail.Exception, match="checked later: rows"):
        await held_to_expectation("tool#2", differs, expected)
    await held_to_expectation("tool#1", matches, expected)
    with pytest.raises(AssertionError, match="rows"):
        await held_to_expectation("tool#1", differs, expected)


def _unmasked(outcome: Any) -> Any:
    return outcome


type MaskedCheck = Callable[..., Awaitable[None]]


async def held_partly(call_id: str, check: MaskedCheck, partly: Unreplayed) -> None:
    """A call in ``PARTLY_UNREPLAYED``: everything its mask keeps must answer as
    recorded (a plain failure otherwise), and the whole answer is a strict expected
    failure, so the entry goes once the skipped calls run."""
    await check(partly.mask)
    await held_to_expectation(
        call_id, check, {call_id: partly.reason}, "PARTLY_UNREPLAYED"
    )


async def test_a_partly_unreplayed_call_is_held_outside_its_mask() -> None:
    recorded = {"text": "Meal logged: 400", "totals": 2037}

    def checking(got: dict[str, Any]) -> MaskedCheck:
        async def check(mask: Callable[[Any], Any] = _unmasked) -> None:
            assert mask(got) == mask(recorded), "outcome"

        return check

    partly = Unreplayed("checked later", lambda o: {**o, "totals": "masked"})

    async def verdict(got: dict[str, Any]) -> str:
        # XFailed is a Failed: catch it first. Neither is an AssertionError, so a
        # check that let one through where another is due fails this test.
        try:
            await held_partly("tool#9", checking(got), partly)
        except pytest.xfail.Exception:
            return "expected failure"
        except pytest.fail.Exception as failed:
            return f"failed: {failed.msg}"
        except AssertionError as error:
            return f"assertion: {error}".splitlines()[0]
        return "passed"

    # Only the masked part differs: an expected failure.
    assert await verdict({**recorded, "totals": 1313}) == "expected failure"
    # A change outside the mask fails the run.
    assert await verdict({"text": "Meal logged! 400", "totals": 1313}) == (
        "assertion: outcome"
    )
    # Answering as recorded in full fails too: the entry must go.
    assert "remove it from PARTLY_UNREPLAYED" in await verdict(dict(recorded))


def _canonical(value: Any) -> str:
    return json.dumps(sort_keys(value), indent=1, ensure_ascii=False)


def _text_of(outcome: Any) -> str | None:
    found = cast(dict[str, Any], outcome).get("result")
    if not isinstance(found, dict):
        return None
    result = cast(dict[str, Any], found)
    if not result.get("isError"):
        return None
    content = cast(list[dict[str, Any]], result.get("content") or [])
    return content[0].get("text") if len(content) == 1 else None


def _same_outcome(got: Any, want: Any) -> bool:
    """Equal, or both argument refusals of the same tool and paths (``parity.py``)."""
    if js_json(sort_keys(got)) == js_json(sort_keys(want)):
        return True
    got_text, want_text = _text_of(got), _text_of(want)
    if got_text is None or want_text is None:
        return False
    shape = validation_shape(want_text)
    return shape is not None and shape == validation_shape(got_text)


def held_to_the_recording(
    call_id: str,
    got: Mapping[str, Any],
    recorded: Mapping[str, Any],
    mask: Callable[[Any], Any] = _unmasked,
    changes: Mapping[str, DeliberateChange] = DELIBERATE_CHANGES,
) -> None:
    """``got`` (``{"outcome": ..., "rows": ...}``) must be the recording, strictly,
    once the call's deliberate change (``DELIBERATE_CHANGES``) is applied to the
    recording in memory: any figure other than the declared one is a failure."""
    want = apply_edits(call_id, recorded, changes)
    outcome, want_outcome = mask(got["outcome"]), mask(want["outcome"])
    if not _same_outcome(outcome, want_outcome):
        assert _canonical(outcome) == _canonical(want_outcome), "outcome"
    assert _canonical(got["rows"]) == _canonical(want["rows"]), "rows"


def test_a_deliberate_change_edits_the_recording_and_nothing_else() -> None:
    recorded: dict[str, Any] = {
        "outcome": {"text": "Carbs: 315.2 / 250g (126%, 65.2g over)", "carbs_g": 30},
        "rows": {"foods": {"updated": []}},
    }
    changes: dict[str, DeliberateChange] = {
        "tool#1": DeliberateChange(
            "moved on purpose",
            (
                Edit(
                    ("outcome", "text"),
                    "315.2 / 250g (126%, 65.2g",
                    "315.1 / 250g (126%, 65.1g",
                ),
                Edit(("outcome", "carbs_g"), 30, 29.9),
                Edit(("rows", "meals"), MISSING, {"updated": [{"key": "m"}]}),
            ),
        )
    }

    edited = apply_edits("tool#1", recorded, changes)

    assert edited == {
        "outcome": {"text": "Carbs: 315.1 / 250g (126%, 65.1g over)", "carbs_g": 29.9},
        "rows": {"foods": {"updated": []}, "meals": {"updated": [{"key": "m"}]}},
    }
    assert recorded["outcome"]["carbs_g"] == 30  # the recording itself is not touched
    assert apply_edits("tool#2", recorded, changes) == recorded  # no change declared


def test_an_edit_that_names_a_wrong_old_value_is_red() -> None:
    recorded: dict[str, Any] = {
        "outcome": {"text": "315.2 of 315.2", "carbs_g": 30, "list": [1, 2]},
        "rows": {"meals": {"updated": []}},
    }

    def red(*edits: Edit) -> str:
        with pytest.raises(AssertionError) as raised:
            apply_edits("tool#1", recorded, {"tool#1": DeliberateChange("why", edits)})
        return str(raised.value)

    assert "holds 30 at ('outcome', 'carbs_g'), not 31" in red(
        Edit(("outcome", "carbs_g"), 31, 29.9)
    )
    assert "holds 30 at" in red(Edit(("outcome", "carbs_g"), 30.0, 29.9))  # a type too
    assert "does not hold '316' exactly once" in red(  # not there at all
        Edit(("outcome", "text"), "316", "315")
    )
    assert "does not hold '315.2' exactly once" in red(  # twice is not exactly once
        Edit(("outcome", "text"), "315.2", "315.1")
    )
    assert "nothing at ('outcome', 'list', 5)" in red(
        Edit(("outcome", "list", 5), 1, 2)
    )
    assert "nothing at ('outcome', 'gone')" in red(Edit(("outcome", "gone"), 1, 2))
    assert "already has a value at ('rows', 'meals')" in red(
        Edit(("rows", "meals"), MISSING, {})
    )


def test_a_figure_other_than_the_declared_one_is_red() -> None:
    recorded: dict[str, Any] = {
        "outcome": {"text": "Carbs: 315.2", "carbs_g": 315.2},
        "rows": {"meals": {"inserted": []}},
    }
    changes: dict[str, DeliberateChange] = {
        "tool#1": DeliberateChange(
            "moved on purpose",
            (
                Edit(("outcome", "text"), "315.2", "315.1"),
                Edit(("outcome", "carbs_g"), 315.2, 315.1),
            ),
        )
    }
    declared: dict[str, Any] = {
        "outcome": {"text": "Carbs: 315.1", "carbs_g": 315.1},
        "rows": {"meals": {"inserted": []}},
    }

    held_to_the_recording("tool#1", declared, recorded, changes=changes)
    # Another figure than the declared one, in the text, in the number or in rows.
    other_text: dict[str, Any] = {
        **declared,
        "outcome": {**declared["outcome"], "text": "Carbs: 315.0"},
    }
    other_figure: dict[str, Any] = {
        **declared,
        "outcome": {**declared["outcome"], "carbs_g": 315.0},
    }
    other_rows: dict[str, Any] = {
        **declared,
        "rows": {"meals": {"inserted": [{"key": "x"}]}},
    }
    for got, where in (
        (other_text, "outcome"),
        (other_figure, "outcome"),
        (other_rows, "rows"),
        (recorded, "outcome"),  # the api answering as recorded: the entry must go
    ):
        with pytest.raises(AssertionError, match=where):
            held_to_the_recording("tool#1", got, recorded, changes=changes)


@pytest.mark.parametrize(("tool", "call_id", "era"), _call_params())
async def test_a_recorded_call_answers_as_recorded(
    tool: str,
    call_id: str,
    era: str,
    ported: frozenset[str],
    calls: list[Call],
    minted: MintedIds,
    replays: EraReplays,
) -> None:
    _skip_unported(tool, ported)
    call = next(c for c in calls if c.id == call_id)

    async def check(mask: Callable[[Any], Any] = _unmasked) -> None:
        got = await (await replays.of(era)).outcome_of(call)
        args, outcome, rows = normalize_call(
            INSTANT, got.args, got.outcome, got.rows, minted=minted, index=call.index
        )
        golden = call.golden
        assert _canonical(args) == _canonical(for_era(golden["args"], era)), "args"
        held_to_the_recording(
            call_id,
            {"outcome": outcome, "rows": rows},
            {
                "outcome": for_era(golden["outcome"], era),
                "rows": for_era(golden.get("rows") or {}, era),
            },
            mask,
        )
        want_envelope = for_era(golden.get("envelope"), era)
        if want_envelope is not None or got.envelope:
            assert (got.envelope or {}) == (want_envelope or {}), "envelope"
        if "result" in got.outcome:
            problem = server_info_problem(got.server_info, era, ENVELOPE)
            assert problem is None, problem

    partly = PARTLY_UNREPLAYED.get(call_id)
    if partly is None:
        await held_to_expectation(call_id, check)
    else:
        await held_partly(call_id, check, partly)


@pytest.mark.parametrize("era", ERAS)
async def test_every_token_ends_the_run_as_recorded(
    era: str, calls: list[Call], replays: EraReplays
) -> None:
    """The bearer check stamps a token's ``last_used_at`` as its session opens, outside
    any one call's rows: the end state is where a port that never stamps shows."""
    got = await replays.tokens_at_the_end(era)
    if got is None:
        pytest.skip(f"the {era} calls were closed before every call ran (a -k run)")
    normalized = make_normalizer(INSTANT).value(got)

    def by_token(rows: Any) -> list[Any]:
        return sorted(rows, key=lambda r: str(r["token"]))

    assert by_token(normalized) == by_token(load_token_use())


def test_the_server_info_check_holds_each_era_to_its_recording() -> None:
    """The 2026-07-28 era's results carry the recorded identity, title and icons
    included, the 2025-11-25 era's carry none (``protocol/envelope.json``)."""
    modern, legacy = "2026-07-28", "2025-11-25"
    recorded = ENVELOPE[modern]
    assert recorded
    assert ENVELOPE[legacy] is None
    whole = as_running(recorded[0])
    assert server_info_problem(whole, modern, ENVELOPE) is None
    assert server_info_problem(ABSENT, legacy, ENVELOPE) is None
    assert server_info_problem(ABSENT, modern, ENVELOPE)
    assert server_info_problem(whole, legacy, ENVELOPE)
    assert server_info_problem({**whole, "version": "0.0.0-other"}, modern, ENVELOPE)
    assert server_info_problem({**whole, "name": "Other"}, modern, ENVELOPE)
    bare = {k: v for k, v in whole.items() if k not in {"title", "icons"}}
    assert server_info_problem(bare, modern, ENVELOPE)
    assert server_info_problem({**whole, "icons": whole["icons"][:1]}, modern, ENVELOPE)


def test_a_release_bump_keeps_the_server_info_the_recorded_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``bun run release`` bumps the root package.json, which TS's ``version()`` and
    the api's both read: the recorded serverInfo is held with the running version
    and every other field as recorded."""
    modern = "2026-07-28"
    recorded = ENVELOPE[modern]
    assert recorded
    whole: dict[str, Any] = recorded[0]
    monkeypatch.setattr(package_version, "version", lambda: "0.2.1")
    assert server_info_problem({**whole, "version": "0.2.1"}, modern, ENVELOPE) is None
    assert server_info_problem(whole, modern, ENVELOPE)
    assert server_info_problem(
        {**whole, "version": "0.2.1", "title": "Other"}, modern, ENVELOPE
    )


def _resource_params() -> list[Any]:
    return [
        pytest.param(uri, viewer, era, id=f"resource-{uri}-{viewer}-{era}")
        for era in ERAS
        for uri in RESOURCES
        for viewer in VIEWERS
    ]


def _viewer_params() -> list[Any]:
    return [
        pytest.param(viewer, era, id=f"{viewer}-{era}")
        for era in ERAS
        for viewer in VIEWERS
    ]


def _js_length(text: str) -> int:
    """``String.length``: UTF-16 code units."""
    return len(text.encode("utf-16-le")) // 2


def _as_recorded(read: Any) -> Any:
    """A ``ui://`` read as the recorder keeps it: each content's text as its sha256
    and its length (``apps/server/tests/parity/recorder.ts``)."""
    if "contents" not in read:
        return read
    contents: list[dict[str, Any]] = []
    for content in read["contents"]:
        text = content.get("text", content.get("blob", ""))
        kept = {k: v for k, v in content.items() if k not in {"text", "blob"}}
        kept["sha256"] = hashlib.sha256(text.encode("utf-8")).hexdigest()
        kept["chars"] = _js_length(text)
        contents.append(kept)
    return {**read, "contents": contents}


@pytest.mark.parametrize(("viewer", "era"), _viewer_params())
async def test_a_viewer_s_lists_are_the_recorded_ones(
    viewer: str, era: str, ported: frozenset[str], replays: EraReplays
) -> None:
    """The whole ``tools/list``: the recorded names in the recorded order, no
    longer than the recording (``JSON.stringify(tools).length``), and each ported
    tool's entry and the exact text of its schemas as recorded (or absent where the
    viewer did not see it); and the whole ``resources/list``, in its order."""
    recorded = LISTS[viewer]
    replay = await replays.of(era, "list")
    tools = [t for t in await replay.listed(viewer) if t["name"] not in API_ONLY_TOOLS]
    assert [t["name"] for t in tools] == recorded["tool_names"]
    assert _js_length(json_stringify(tools)) <= recorded["tools_list_chars"]
    listed = {t["name"]: t for t in tools}
    wanted = {
        tool: for_era(golden["list"][viewer], era)
        for tool, golden in GOLDENS.items()
        if tool in ported
    }
    # One dict each, keyed by tool, so a failure names the tools that differ.
    got = {tool: listed.get(tool) for tool in wanted}
    assert {t: _canonical(e) for t, e in got.items()} == {
        t: _canonical(e) for t, e in wanted.items()
    }
    assert {t: schema_text(e) for t, e in got.items() if e is not None} == {
        t: schema_text(e) for t, e in wanted.items() if e is not None
    }
    resources = await replay.listed_resources(viewer)
    assert [_canonical(r) for r in resources] == [
        _canonical(r) for r in recorded["resources"]
    ]


@pytest.mark.parametrize(("uri", "viewer", "era"), _resource_params())
async def test_a_text_resource_lists_and_reads_as_recorded(
    uri: str,
    viewer: str,
    era: str,
    ported: frozenset[str],
    replays: EraReplays,
) -> None:
    """Its ``resources/list`` entry, its read (the text, a widget's sha256 and
    length, or the error) and the read's envelope, as the recorder saw them on the
    seed."""
    if uri in TEXT_RESOURCES:
        _skip_unported(TEXT_RESOURCES[uri], ported)
    else:
        built_widgets()
    recorded = LISTS[viewer]
    replay = await replays.of(era, "list")
    listed = await replay.listed_resources(viewer)
    got_entry = next((r for r in listed if r["uri"] == uri), None)
    want_entry = next(r for r in recorded["resources"] if r["uri"] == uri)
    # Compared as ``tools/list`` entries are: the SDK writes its own key order.
    assert _canonical(got_entry) == _canonical(want_entry), "resources/list entry"

    want = next(r for r in recorded["reads"] if r["uri"] == uri)
    got = await replay.read_resource(viewer, uri)
    outcome = got.outcome if uri in TEXT_RESOURCES else _as_recorded(got.outcome)
    assert _canonical(make_normalizer(INSTANT).value(outcome)) == _canonical(want), (
        "read"
    )
    if "error" not in want:
        assert got.envelope == LIST_ENVELOPES[era]["resources/read"][viewer], "envelope"
        problem = server_info_problem(got.server_info, era, ENVELOPE)
        assert problem is None, problem
