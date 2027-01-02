"""The notification tools: thin adapters over ``service`` (``mcp/tools/notices.ts``).

A dismiss or a snooze for everyone changes what other people see, so it goes through
the agent-action guard: recorded, refused when the owner's switch is off, undoable for
24 hours. Everything else is a plain write the domain refuses as it must.
"""

from typing import Any

from fastmcp import FastMCP
from fastmcp.tools.base import ToolResult
from mcp_types import TextContent

from foodable_api.core import clock, js_date
from foodable_api.core.actor import Actor
from foodable_api.core.db import error_message, run
from foodable_api.core.guard import (
    AGENT_UNDO_HINT,
    DestructiveWrite,
    Refused,
    SnapshotRecorder,
    agent_may_run,
    run_destructive,
    with_undo,
)
from foodable_api.core.mcp import text_resource
from foodable_api.core.notify import NOTIFICATION_KINDS
from foodable_api.core.permissions import can
from foodable_api.core.tool_context import CallerActor, current_context
from foodable_api.domains.household import service as household
from foodable_api.domains.notices import service
from foodable_api.domains.notices.schemas import (
    DISMISS_NOTICE_SPEC,
    GET_HOUSEHOLD_DIGEST_SPEC,
    LIST_NOTICES_SPEC,
    MARK_NOTICES_READ_SPEC,
    SNOOZE_NOTICE_SPEC,
    DismissNoticeArgs,
    GetHouseholdDigestArgs,
    ListNoticesArgs,
    MarkNoticesReadArgs,
    SnoozeNoticeArgs,
    widget_meta,
)
from foodable_api.domains.notices.service import NotificationActionError, Person
from foodable_api.domains.nutrition import service as nutrition

BOTH_GIVEN = (
    "Pass either notification_id or a data-quality mark's code, subject_kind and "
    "subject_id, not both."
)
SCOPE_ON_MARK = (
    "scope applies to notification_id. A data-quality mark is dismissed for the "
    "whole household."
)
MARK_FIELDS = (
    "Pass notification_id (from list_notices), or a data-quality mark's code, "
    "subject_kind and subject_id."
)


def refused_outcome(result: object) -> tuple[bool, str | None]:
    """A refused dismiss or snooze is a failure in the analytics, not a success."""
    if isinstance(result, ToolResult) and getattr(result, "is_error", False):
        return False, "refused"
    return True, None


def _text(text: str, structured: dict[str, object]) -> ToolResult:
    return ToolResult(content=[TextContent(text=text)], structured_content=structured)


def _dismiss_failed(message: str) -> ToolResult:
    return ToolResult(
        content=[TextContent(text=message)],
        structured_content={"dismissed": False},
        is_error=True,
    )


def _undo_unless_changed(undo: str) -> str:
    """The guard's undo sentence with this tool's one condition: undo puts every
    copy back or none."""
    if undo == AGENT_UNDO_HINT:
        return f"{AGENT_UNDO_HINT[:-1]}, unless someone has changed their copy since."
    return undo


def _person(caller: CallerActor) -> Person:
    return Person(caller.user_id, caller.role)


async def list_notices(args: ListNoticesArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        caller = await ctx.caller_actor()
        hh, user_id = caller.household_id, caller.user_id
        # An agent may read with no page load before it: bring the stored rows up
        # to what is true now.
        await service.try_sync_household(ctx.actor, hh)
        now = clock.now()
        at = await service.household_clock(ctx.actor, hh, now)
        inbox = await service.load_inbox(
            ctx.actor, hh, user_id, now=now, timezone=at.timezone
        )
        members = await household.list_members(ctx.actor, hh)
        bucket = args.bucket or "all"
        shown = [
            row
            for row in [
                *inbox.today,
                *inbox.earlier,
                *(inbox.snoozed if args.include_snoozed else []),
            ]
            if bucket == "all" or row.bucket == bucket
        ]
        names = service.member_names(members)
        may_dismiss = await agent_may_run(ctx.actor, "dismiss_notice")
        wire = [service.to_wire(row, names, may_dismiss, now) for row in shown]
        count = inbox.unread
        waiting = {row.id for row in inbox.snoozed}
        snoozed_shown = sum(1 for n in wire if n["id"] in waiting)
        if not wire:
            text = (
                "Nothing needs attention."
                if count == 0
                else f"{count} unread, none in this list."
            )
        else:
            text = (
                f"{count} unread"
                f"{f' ({snoozed_shown} snoozed)' if snoozed_shown > 0 else ''}.\n"
                + "\n".join(service.wire_line(n, n["id"] in waiting) for n in wire)
            )
        return _text(text, {"count": count, "notifications": wire})

    return await ctx.analytics("list_notices", handle)


async def _sentence_of(actor: Actor, hh: str, row: service.NotificationRow) -> str:
    names = await service.household_member_names(actor, hh)
    return service.notification_sentence(row, service.actor_name_of(row, names))


async def _dismiss_row(
    caller: CallerActor, args: DismissNoticeArgs, notification_id: str
) -> ToolResult:
    ctx = current_context()
    hh, person = caller.household_id, _person(caller)
    scope = args.scope or "me"
    now = clock.now()
    try:
        if scope == "me":
            async with run(ctx.actor) as tx:
                changed = await service.dismiss(
                    tx, hh, person, notification_id, scope, now
                )
            return _text(
                "Dismissed for you." if changed else "Already dismissed.",
                {"dismissed": True},
            )
        async with run(ctx.actor) as tx:
            row = await service.get_row(tx, hh, notification_id)
        if row is None:
            raise NotificationActionError("not_found", "No such notification.")
        sentence = await _sentence_of(ctx.actor, hh, row)
        row_id = row.id

        async def write(
            rec: SnapshotRecorder, household_id: str, _notify: object
        ) -> DestructiveWrite[bool]:
            recording = service.Recording(rec)
            changed = await service.dismiss(
                rec.tx, household_id, person, row_id, scope, now, recording
            )
            did = recording.wrote_dismissal or len(changed) > 0
            return DestructiveWrite(did, f"Dismissed for everyone: {sentence}", did)

        done = await run_destructive(
            ctx.caller, "dismiss_notice", write, target=row.recipient_user_id
        )
        if isinstance(done, Refused):
            result = done.result
            return ToolResult(
                content=result.content,
                structured_content={"dismissed": False},
                is_error=True,
            )
        return _text(
            with_undo("Dismissed for everyone.", _undo_unless_changed(done.undo))
            if done.value
            else "Already dismissed for everyone.",
            {"dismissed": True},
        )
    except NotificationActionError as err:
        return _dismiss_failed(err.reason)


async def _dismiss_mark(caller: CallerActor, args: DismissNoticeArgs) -> ToolResult:
    """A data-quality mark: dismissed for the household, through the guard like a
    dismiss for everyone (owner or admin, undoable for 24 hours)."""
    ctx = current_context()
    if args.scope is not None:
        return _dismiss_failed(SCOPE_ON_MARK)
    if not args.code or not args.subject_kind or not args.subject_id:
        return _dismiss_failed(MARK_FIELDS)
    if service.kind_for_code(args.code) is not None:
        return _dismiss_failed(service.CODE_IN_INBOX)
    code, subject_kind, subject_id = args.code, args.subject_kind, args.subject_id

    async def write(
        rec: SnapshotRecorder, household_id: str, _notify: object
    ) -> DestructiveWrite[bool]:
        recording = service.Recording(rec)
        await service.dismiss_mark(
            ctx.actor,
            household_id,
            caller.user_id,
            code=code,
            subject_kind=subject_kind,
            subject_id=subject_id,
            related_id=args.related_id,
            recording=recording,
        )
        did = recording.wrote_dismissal
        return DestructiveWrite(did, f"Dismissed a notice for everyone: {code}", did)

    try:
        done = await run_destructive(ctx.caller, "dismiss_notice", write)
    except service.NoticeDismissError as err:
        return _dismiss_failed(str(err))
    except Exception as err:
        return _dismiss_failed(error_message(err))
    if isinstance(done, Refused):
        return ToolResult(
            content=done.result.content,
            structured_content={"dismissed": False},
            is_error=True,
        )
    return _text(with_undo("Notice dismissed.", done.undo), {"dismissed": True})


async def dismiss_notice(args: DismissNoticeArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        caller = await ctx.caller_actor()
        if args.notification_id is not None:
            if args.code or args.subject_kind or args.subject_id or args.related_id:
                return _dismiss_failed(BOTH_GIVEN)
            return await _dismiss_row(caller, args, args.notification_id)
        return await _dismiss_mark(caller, args)

    return await ctx.analytics("dismiss_notice", handle, outcome=refused_outcome)


def _snoozed(text: str, until_ms: float, for_everyone: bool) -> ToolResult:
    return _text(
        text,
        {
            "snoozed": True,
            "snoozed_until": js_date.iso_string(until_ms),
            "for_everyone": for_everyone,
        },
    )


async def snooze_notice(args: SnoozeNoticeArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        caller = await ctx.caller_actor()
        hh, person = caller.household_id, _person(caller)
        now = clock.now()
        at = await service.household_clock(ctx.actor, hh, now)
        until_ms = service.resolve_snooze_until(args.until, now, at.timezone)
        until = js_date.iso_string(until_ms)
        async with run(ctx.actor) as tx:
            row = await service.get_row(tx, hh, args.notification_id)
        for_everyone = (
            row is not None
            and row.recipient_user_id == person.user_id
            and row.resolved_at is None
            and row.bucket == "household"
            and NOTIFICATION_KINDS[row.kind].can_disable
            and can(person.user_id, person.role, "notification.snooze_everyone").ok
        )
        if row is not None and for_everyone:
            sentence = await _sentence_of(ctx.actor, hh, row)
            row_id = row.id

            async def write(
                rec: SnapshotRecorder, household_id: str, _notify: object
            ) -> DestructiveWrite[None]:
                changed = await service.snooze(
                    rec.tx,
                    household_id,
                    person,
                    row_id,
                    until_ms,
                    now,
                    service.Recording(rec),
                )
                return DestructiveWrite(
                    None,
                    f"Snoozed for everyone until {until}: {sentence}",
                    len(changed) > 0,
                )

            done = await run_destructive(
                ctx.caller, "snooze_notice", write, target=row.recipient_user_id
            )
            if isinstance(done, Refused):
                return done.result
            return _snoozed(
                with_undo(
                    f"Snoozed until {until}, for every member.",
                    _undo_unless_changed(done.undo),
                ),
                until_ms,
                True,
            )
        async with run(ctx.actor) as tx:
            await service.snooze(tx, hh, person, args.notification_id, until_ms, now)
        return _snoozed(f"Snoozed until {until}.", until_ms, False)

    return await ctx.analytics("snooze_notice", handle, outcome=refused_outcome)


async def mark_notices_read(args: MarkNoticesReadArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        caller = await ctx.caller_actor()
        hh = caller.household_id
        if args.notification_ids == "all":
            # "all" is every row the inbox shows, so bring it up to date first.
            await service.try_sync_household(ctx.actor, hh)
        changed = await service.mark_read(
            ctx.actor, hh, _person(caller), args.notification_ids, clock.now()
        )
        return _text(
            "Nothing was unread." if not changed else f"Marked {len(changed)} read.",
            {"marked_read": len(changed)},
        )

    return await ctx.analytics("mark_notices_read", handle)


async def get_household_digest(args: GetHouseholdDigestArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        if args.week_of is not None and args.week_of != "":
            service.parse_week_end(args.week_of, "UTC")
        found = await _household_digest(args.week_of)
        return _text(service.digest_text(found), found)

    return await ctx.analytics("get_household_digest", handle)


async def _household_digest(week_of: str | None) -> dict[str, Any]:
    """``digestForCaller``: a person's token must name its person; the digest is
    the household's, read with the token owner's alcohol display."""
    ctx = current_context()
    if not ctx.is_household:
        await ctx.actor_user_id(None, "read")
    household_id = await ctx.caller_household_id()
    display = await nutrition.display_for(ctx.actor)
    return await service.household_digest(
        ctx.actor, household_id, week_of, display.alcohol
    )


async def weekly_digest() -> str:
    return service.digest_text(await _household_digest(None))


def register(mcp: FastMCP) -> None:
    mcp.add_tool(
        LIST_NOTICES_SPEC.tool(
            ListNoticesArgs, list_notices, widget_meta=widget_meta("attention")
        )
    )
    mcp.add_tool(DISMISS_NOTICE_SPEC.tool(DismissNoticeArgs, dismiss_notice))
    mcp.add_tool(SNOOZE_NOTICE_SPEC.tool(SnoozeNoticeArgs, snooze_notice))
    mcp.add_tool(MARK_NOTICES_READ_SPEC.tool(MarkNoticesReadArgs, mark_notices_read))
    mcp.add_tool(
        GET_HOUSEHOLD_DIGEST_SPEC.tool(GetHouseholdDigestArgs, get_household_digest)
    )
    text_resource(
        mcp,
        "household://weekly-digest",
        name="weekly-household-digest",
        title="Weekly Household Digest",
        description=(
            "Rolling household digest: expiring fridge stock, ran-out items, "
            "nutrition by member, and grocery suggestions. Good to pull at the start "
            "of a weekly check-in."
        ),
        read=weekly_digest,
    )
