"""``/api/v1/notices``: the signed-in person's notification inbox and what they do to
a row, and the household-wide dismissal of a data-quality mark
(``web/routes/notifications.ts``, ``web/routes/notices.ts``).

The inbox read brings the stored rows up to date first, as the page load does. The
web's own actions are the person's, not an agent's: a dismiss or snooze for everyone
here is not recorded for undo (the guard is for agents).
"""

from fastapi import APIRouter, Depends

from foodable_api.core import clock
from foodable_api.core.auth.viewer import Viewer, member_viewer
from foodable_api.core.db import run
from foodable_api.core.dismissals import key_string, list_for_household
from foodable_api.core.errors import ApiError, Code, problem_responses
from foodable_api.core.permissions import Denied, can
from foodable_api.domains.notices import service
from foodable_api.domains.notices.schemas import (
    Changed,
    DismissalKeys,
    DismissRequest,
    Inbox,
    InboxQuery,
    KeepSeparateRequest,
    MarkDismissed,
    MarkDismissRequest,
    MarkReadRequest,
    NoticeActed,
    NoticeActRequest,
    Notification,
    SnoozeRequest,
)

router = APIRouter(prefix="/api/v1/notices", tags=["notices"])

_ERRORS = (Code.unauthenticated, Code.no_household)
_ACTION_ERRORS = (*_ERRORS, Code.forbidden, Code.not_found, Code.invalid_input)
IN_INBOX = "Dismiss that one from Notifications."


def _household(found: Viewer) -> str:
    if found.household_id is None:  # member_viewer lets no such viewer through
        raise ApiError(Code.no_household)
    return found.household_id


def _person(found: Viewer) -> service.Person:
    return service.Person(found.user_id, found.role or "member")


@router.get(
    "/notifications",
    operation_id="notices_list_notifications",
    summary="The signed-in person's notification inbox",
    responses=problem_responses(*_ERRORS, Code.invalid_input),
)
async def list_notifications(
    query: InboxQuery = Depends(),  # noqa: B008
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> Inbox:
    hh = _household(found)
    await service.try_sync_household(found.actor, hh)
    now = clock.now()
    at = await service.household_clock(found.actor, hh, now)
    inbox = await service.load_inbox(
        found.actor,
        hh,
        found.user_id,
        now=now,
        timezone=at.timezone,
        bucket=query.bucket,
    )
    names = await service.household_member_names(found.actor, hh)
    # The web's actions are the person's: the role alone decides, as TS's inbox
    # page passes ``can(viewer, "notification.dismiss_everyone")``; the agent switch
    # gates ``list_notices`` only.
    may_dismiss = can(found.user_id, found.role, "notification.dismiss_everyone").ok

    def wire(rows: list[service.NotificationRow]) -> list[Notification]:
        return [
            Notification.model_validate(service.to_wire(r, names, may_dismiss, now))
            for r in rows
        ]

    return Inbox(
        unread=inbox.unread,
        today=wire(inbox.today),
        earlier=wire(inbox.earlier),
        snoozed=wire(inbox.snoozed),
    )


@router.post(
    "/notifications/read",
    operation_id="notices_read_notifications",
    summary="Mark the signed-in person's notifications read",
    responses=problem_responses(*_ACTION_ERRORS),
)
async def read_notifications(
    body: MarkReadRequest,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> Changed:
    hh = _household(found)
    if body.notification_ids == "all":
        await service.try_sync_household(found.actor, hh)
    changed = await service.mark_read(
        found.actor, hh, _person(found), body.notification_ids, clock.now()
    )
    return Changed(changed=len(changed))


@router.post(
    "/notifications/{notification_id}/dismiss",
    operation_id="notices_dismiss_notification",
    summary="Dismiss a notification for the person, or for everyone",
    responses=problem_responses(*_ACTION_ERRORS, Code.bad_request),
)
async def dismiss_notification(
    notification_id: str,
    body: DismissRequest,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> Changed:
    hh = _household(found)
    async with run(found.actor) as tx:
        changed = await service.dismiss(
            tx, hh, _person(found), notification_id, body.scope, clock.now()
        )
    return Changed(changed=len(changed))


@router.post(
    "/notifications/{notification_id}/snooze",
    operation_id="notices_snooze_notification",
    summary="Snooze a notification until tomorrow or for a week",
    responses=problem_responses(*_ACTION_ERRORS, Code.bad_request),
)
async def snooze_notification(
    notification_id: str,
    body: SnoozeRequest,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> Changed:
    hh = _household(found)
    now = clock.now()
    at = await service.household_clock(found.actor, hh, now)
    until = service.resolve_snooze_until(body.until, now, at.timezone)
    async with run(found.actor) as tx:
        changed = await service.snooze(
            tx, hh, _person(found), notification_id, until, now
        )
    return Changed(changed=len(changed))


@router.post(
    "/marks/dismiss",
    operation_id="notices_dismiss_mark",
    summary="Dismiss an open data-quality mark for the whole household",
    responses=problem_responses(*_ERRORS, Code.forbidden, Code.invalid_input),
)
async def dismiss_mark(
    body: MarkDismissRequest,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> MarkDismissed:
    hh = _household(found)
    service.assert_dismissible_code(body.code)
    if service.kind_for_code(body.code) is not None:
        raise ApiError(Code.invalid_input, IN_INBOX)
    person = _person(found)
    verdict = can(person.user_id, person.role, "notification.dismiss_everyone")
    if isinstance(verdict, Denied):
        raise ApiError(Code.forbidden, verdict.reason)
    try:
        await service.dismiss_mark(
            found.actor,
            hh,
            person.user_id,
            code=body.code,
            subject_kind=body.subject_kind,
            subject_id=body.subject_id,
            related_id=body.related_id or None,
        )
    except service.NoticeDismissError:
        # The mark is no longer open: nothing to dismiss, as the page answers it.
        return MarkDismissed(dismissed=False)
    return MarkDismissed(dismissed=True)


@router.post(
    "/notices/{code}/act",
    operation_id="notices_act_notice",
    summary="Run an open notice's one-tap action (running low, missing for the recipe meals)",
    responses=problem_responses(*_ERRORS, Code.not_found, Code.invalid_input),
)
async def act_notice(
    code: str,
    body: NoticeActRequest,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> NoticeActed:
    """The web's ``POST /notices/:code/act``: the notice is looked up again for the
    household, and exactly the food it names is added; one no longer open writes
    nothing (``gone``). A code with no one-tap action is not found."""
    if not service.is_actionable_code(code):
        raise ApiError(Code.not_found)
    hh = _household(found)
    at = await service.household_clock(found.actor, hh)
    done = await service.act_on_notice(found.actor, hh, code, body.subject_id, at)
    return NoticeActed(
        status=done.status,
        name=done.name,
        count=done.count,
        check_names=list(done.check_names),
    )


@router.get(
    "/dismissals",
    operation_id="notices_list_dismissals",
    summary="The household's dismissed notices, one key each, newest first",
    responses=problem_responses(*_ERRORS),
)
async def list_dismissals(
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> DismissalKeys:
    async with run(found.actor) as tx:
        rows = await list_for_household(tx, _household(found))
    return DismissalKeys(keys=[key_string(d.key) for d in rows])


@router.post(
    "/possible-duplicates/keep-separate",
    operation_id="notices_keep_separate_possible_duplicates",
    summary="Keep a possible-duplicate pair separate: it stops being suggested",
    status_code=204,
    responses=problem_responses(*_ERRORS, Code.invalid_input),
)
async def keep_separate(
    body: KeepSeparateRequest,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> None:
    """Any member may, as on the web today. A pair that is not suggested now (gone,
    or never a pair) is a 422 with the reason."""
    await service.dismiss_mark(
        found.actor,
        _household(found),
        found.user_id,
        code="food.possible_duplicate",
        subject_kind="food",
        subject_id=body.subject_id,
        related_id=body.related_id or None,
    )
