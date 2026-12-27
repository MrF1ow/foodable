"""What the composite views work out beyond their parts: the shell around every
page, read the way ``web/attention.ts`` read it from the TS stores."""

import asyncio
import logging
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from datetime import date, datetime
from typing import Any

from foodable_api.core import clock, food_source, request_reads
from foodable_api.core import insights as ins
from foodable_api.core.auth.viewer import Viewer
from foodable_api.core.db import run
from foodable_api.core.errors import ApiError, Code
from foodable_api.core.js_text import js_trim
from foodable_api.core.tz import today_date_param, validate_tz
from foodable_api.domains.foods import service as foods
from foodable_api.domains.goals import service as goals
from foodable_api.domains.household import service as household
from foodable_api.domains.notices import service as notices
from foodable_api.domains.nutrition import service as nutrition
from foodable_api.domains.nutrition.service import Row
from foodable_api.domains.profile import service as profile
from foodable_api.domains.water import service as water_service
from foodable_api.domains.weight import service as weight

logger = logging.getLogger("foodable.views")


async def macros_required(household_id: str) -> bool:
    """``strict-macros`` is on for the household, so the forms that add a food ask for
    its four macros as required fields."""
    return await foods.strict_macros_on(household_id)


async def mark_locked(
    found: Viewer, household_id: str, *meal_lists: Sequence[dict[str, Any]]
) -> None:
    """Each meal row's ``locked``: the nutrition service's rule (``is_locked_meal``)
    while ``strict-macros`` is on; while it is off a row keeps ``MealRow``'s false.
    A row read without its items has them counted, in one statement, only while the
    flag is on."""
    rows = [meal for meals in meal_lists for meal in meals]
    if not rows or not await foods.strict_macros_on(household_id):
        return
    counts: dict[str, int] = {}
    bare = [meal for meal in rows if "items" not in meal]
    if bare:
        async with run(found.actor) as tx:
            for user_id in sorted({str(meal["user_id"]) for meal in bare}):
                counts.update(
                    await nutrition.item_counts(
                        tx,
                        user_id,
                        [str(m["id"]) for m in bare if str(m["user_id"]) == user_id],
                    )
                )
    for meal in rows:
        held = len(meal["items"]) if "items" in meal else counts.get(str(meal["id"]), 0)
        meal["locked"] = nutrition.is_locked_meal(held)


async def mark_quick_foods(
    found: Viewer, household_id: str, meals: Sequence[dict[str, Any]]
) -> None:
    """Each meal row's ``quick_food_id``: the food of a quick log (``is_quick_log``: one
    item, its totals typed) while that food is live and still marked ``quick_logged``,
    else null. Read in one statement for the rows' items."""
    named = {
        str(meal["id"]): str(meal["items"][0]["food_id"])
        for meal in meals
        if nutrition.is_quick_log(meal.get("items", []))
        and meal["items"][0].get("food_id")
    }
    if not named:
        return
    async with run(found.actor) as tx:
        marked = await foods.quick_logged_among(tx, household_id, set(named.values()))
    for meal in meals:
        food_id = named.get(str(meal["id"]))
        meal["quick_food_id"] = food_id if food_id in marked else None


# ---- the badge on each food and product row


def scored_hits(
    hits: Sequence[Mapping[str, Any]], weights: Mapping[str, float]
) -> list[dict[str, Any]]:
    """Open Food Facts hits with the ``score`` and ``score_label`` their quality
    earns for the viewer's ``weights``."""
    out: list[dict[str, Any]] = []
    for hit in hits:
        score, label = foods.hit_badge(hit, weights)
        out.append({**hit, "score": score, "score_label": label})
    return out


async def notifications_unread(found: Viewer, household_id: str, now: datetime) -> bool:
    """``loadNotificationsUnread``: something new is in the person's inbox (read in
    UTC, as the bell always read it)."""
    inbox = await notices.load_inbox(
        found.actor, household_id, found.user_id, now=now, timezone="UTC"
    )
    now_iso = profile.js_iso(now)
    return any(notices.is_new(r, now_iso) for r in (*inbox.today, *inbox.earlier))


async def shell(found: Viewer, household_id: str) -> dict[str, object]:
    """The shell's reads: the household's notices (which bring its stored
    notifications up to date first, so the bell's dot reads after them), its name,
    members and pictures. What does not wait on the sync is read beside it.

    The members and what the sync lists (the fridge, the grocery lines, the
    dismissals, the weigh-ins) are read once for this person and shown from there
    (``request_reads``); the notifications and the bell's choices never are."""
    with request_reads.request_reads(found.actor, household_id):
        return await _shell(found, household_id)


async def _shell(found: Viewer, household_id: str) -> dict[str, object]:
    at = await notices.household_clock(found.actor, household_id)

    async def after_sync() -> tuple[notices.PageNotices, bool]:
        # The sync and the notices each list the catalog for several notice
        # kinds; neither changes a food, so it is read and resolved once.
        with foods.read_only_listing():
            await notices.try_sync_household(found.actor, household_id, at)
            return await asyncio.gather(
                notices.page_notices(found.actor, household_id, at), bell()
            )

    async def bell() -> bool:
        # A failed read of the bell's dot is logged and shows no dot.
        try:
            return await notifications_unread(found, household_id, clock.now())
        except Exception as err:
            logger.error(
                "[notifications] household=%s unread read failed: %s",
                household_id[:8],
                err,
            )
            return False

    async def pictures() -> dict[str, str]:
        # A picture is a nicety: when the read fails every page still renders,
        # with initials (TS caught it the same way).
        try:
            async with run(found.actor) as tx:
                return await household.avatar_versions(tx, household_id)
        except Exception:
            return {}

    # The members first: the sync reads them too, and asks for them from here.
    members = await household.list_members(found.actor, household_id)
    (shown, unread), avatars = await asyncio.gather(after_sync(), pictures())
    return {
        "household_name": found.household_name or "",
        "member_count": len(members),
        "avatar_versions": avatars,
        "notifications_unread": unread,
        "notices": shown.notices,
        "possible_duplicate_pairs": shown.possible_duplicate_pairs,
        "today": at.today,
        "timezone": at.timezone,
    }


STREAK_LOOKBACK_DAYS = 400


def sunday_week_start(day: str) -> str:
    """``sundayWeekStart``: the Sunday that starts ``day``'s week."""
    y, m, d = (int(p) for p in day.split("-"))
    # Python's Monday is 0; JS's Sunday is 0.
    return nutrition.shift_local_date(day, -((date(y, m, d).weekday() + 1) % 7))


def _window(start: str, end: str, tz: str) -> tuple[str, str]:
    lower = profile.js_iso(profile.zoned_day_start_utc(start, tz))
    upper = profile.js_iso(profile.zoned_next_day_start_utc(end, tz))
    return lower, upper


async def _subject(
    found: Viewer, household_id: str, member: str | None
) -> tuple[str, str | None]:
    """The member whose day is read, and their name when it is a peer's: one
    outside the viewer's household is refused (``dashboardAccess``)."""
    if not member or member == found.user_id:
        return found.user_id, None
    members = await household.list_members(found.actor, household_id)
    peer = next((m for m in members if str(m["user_id"]) == member), None)
    if peer is None:
        raise ApiError(Code.forbidden, "You can't see that member's day.")
    return member, str(peer["display_name"])


async def _profiles(
    found: Viewer, subject_id: str
) -> tuple[profile.Profile | None, profile.Profile | None, str]:
    """The viewer's and the subject's settings, and the subject's zone (UTC when
    unset or not a zone)."""
    viewer_profile = await profile.get_profile(found.actor, found.user_id)
    subject_profile = (
        viewer_profile
        if subject_id == found.user_id
        else await profile.get_profile(found.actor, subject_id)
    )
    tz = (profile.timezone_of(subject_profile) or "").strip()
    return viewer_profile, subject_profile, tz if tz and validate_tz(tz) else "UTC"


def _subject_profile_out(
    found: Viewer, subject_id: str, subject_profile: profile.Profile | None
) -> dict[str, Any]:
    """The subject's settings as the page sends them. Show AI is a person's own
    choice, read only by them: the page of another member carries it off, whatever
    that member chose."""
    out = profile.profile_out(subject_id, subject_profile)
    if subject_id != found.user_id:
        out["show_ai"] = False
    return out


async def today(
    found: Viewer, household_id: str, member: str | None, raw_date: str | None
) -> dict[str, object]:
    """``renderDashboardPage``'s reads: the member asked for must be in the viewer's
    household (else 403, as ``dashboardAccess`` refused a peer it could not find)."""
    actor = found.actor
    subject_id, subject_name = await _subject(found, household_id, member)
    viewer_profile, subject_profile, tz = await _profiles(found, subject_id)
    today_ = profile.today_in_tz(tz)
    day = today_date_param(raw_date, today_)
    week_start = sunday_week_start(day)
    week_end = nutrition.shift_local_date(week_start, 6)
    streak_start = nutrition.shift_local_date(today_, -STREAK_LOOKBACK_DAYS)
    at = await notices.household_clock(actor, household_id)

    day_lo, day_hi = _window(day, day, tz)
    week_lo, week_hi = _window(week_start, week_end, tz)
    streak_lo, streak_hi = _window(streak_start, today_, tz)
    async with run(actor) as tx:
        meals = await nutrition.with_meal_items(
            tx,
            subject_id,
            await nutrition.mark_batches(
                tx,
                subject_id,
                await nutrition.meals_in_window(tx, subject_id, day_lo, day_hi),
                tz,
            ),
        )
        week_meals = await nutrition.meals_in_window(tx, subject_id, week_lo, week_hi)
        week_water = await water_service.entries_in_window(
            tx, subject_id, week_lo, week_hi
        )
        standing = await goals.goals_row(tx, subject_id)
        goal_days = (
            await goals.day_override_rows(tx, subject_id, week_start, week_end)
            if ins.is_calendar_date(week_start) and ins.is_calendar_date(week_end)
            else []
        )
        instants = [
            *await nutrition.meal_times_between(tx, subject_id, streak_lo, streak_hi),
            *await water_service.entry_times_between(
                tx, subject_id, streak_lo, streak_hi
            ),
        ]
        latest = await goals.latest_weight_row(tx, found.user_id)
    logged = sorted({ins.date_in_tz(at_, tz) for at_ in instants})
    await mark_locked(found, household_id, meals, week_meals)
    return {
        "viewer_profile": profile.profile_out(found.user_id, viewer_profile),
        "subject_profile": _subject_profile_out(found, subject_id, subject_profile),
        "subject_id": subject_id,
        "subject_name": subject_name,
        "date": day,
        "today": today_,
        "household_today": at.today,
        "meals": meals,
        "week_meals": week_meals,
        "week_water": week_water,
        "goals": standing,
        "goal_days": goal_days,
        "logged_dates": logged,
        "latest_weight": latest,
    }


TRENDS_HISTORY_DAYS = 365


async def trends(
    found: Viewer, household_id: str, member: str | None
) -> dict[str, object]:
    """``loadTrendsPageData``'s reads: a member's last 365 local days of meals
    (without items), water, goals and weigh-ins."""
    actor = found.actor
    subject_id, subject_name = await _subject(found, household_id, member)
    viewer_profile, subject_profile, tz = await _profiles(found, subject_id)
    today_ = profile.today_in_tz(tz)
    start = nutrition.shift_local_date(today_, -(TRENDS_HISTORY_DAYS - 1))
    lo, hi = _window(start, today_, tz)
    async with run(actor) as tx:
        meals = await nutrition.meals_in_window(tx, subject_id, lo, hi)
        water = await water_service.entries_in_window(tx, subject_id, lo, hi)
        weights = await weight.weigh_ins_in_window(tx, subject_id, lo, hi)
        standing = await goals.goals_row(tx, subject_id)
        goal_days = await goals.day_override_rows(tx, subject_id, start, today_)
    await mark_locked(found, household_id, meals)
    return {
        "viewer_profile": profile.profile_out(found.user_id, viewer_profile),
        "subject_profile": _subject_profile_out(found, subject_id, subject_profile),
        "subject_id": subject_id,
        "subject_name": subject_name,
        "today": today_,
        "start": start,
        "timezone": tz,
        "meals": meals,
        "water": water,
        "weights": weights,
        "goals": standing,
        "goal_days": goal_days,
    }


async def notifications(
    found: Viewer, household_id: str, *, with_shell: bool = False
) -> dict[str, object]:
    """The inbox's reads (``loadInbox``), as stored. ``with_shell`` reads the
    shell first, whose sync brings the stored rows up to date, as the inbox page
    needs: the reads that do not wait on it run beside it."""
    actor = found.actor

    async def rows() -> tuple[
        dict[str, object] | None,
        tuple[
            list[notices.NotificationRow],
            list[notices.Pref],
            list[notices.Dismissal],
        ],
    ]:
        shown = await shell(found, household_id) if with_shell else None
        return shown, await notices.inbox_rows(actor, household_id, found.user_id)

    at, mine, members, (shown, (stored, prefs, dismissed)) = await asyncio.gather(
        notices.household_clock(actor, household_id),
        profile.get_profile(actor, found.user_id),
        household.list_members(actor, household_id),
        rows(),
    )
    return {
        "profile": profile.profile_out(found.user_id, mine),
        "timezone": at.timezone,
        "rows": [asdict(r) for r in stored],
        "prefs": [asdict(p) for p in prefs],
        "dismissals": [asdict(d) for d in dismissed],
        "member_names": {str(m["user_id"]): str(m["display_name"]) for m in members},
        "shell": shown,
    }


# ---- the log sheet's search (``web/routes/log.ts``)

RECENT_LOG_SCAN_DAYS = 90


async def log_history(found: Viewer, query: str, limit: int) -> tuple[bool, list[Row]]:
    """``loadHistoryMeals``' reads: the meals matching the words (newest first,
    ``limit`` of them), else every meal of the last ``RECENT_LOG_SCAN_DAYS`` local
    days for ``recentLogs`` to keep the distinct ones. ``(recent, meals)``."""
    trimmed = js_trim(query)
    tz = await profile.user_timezone(found.actor, found.user_id)
    if trimmed:
        found_meals = await nutrition.search_meals(
            found.actor, found.user_id, [trimmed], limit, "", tz
        )
        recent = False
    else:
        end = profile.date_in_tz(clock.now(), tz)
        start = nutrition.shift_local_date(end, -RECENT_LOG_SCAN_DAYS)
        found_meals = await nutrition.meals_between(
            found.actor, found.user_id, start, end, tz
        )
        recent = True
    if found.household_id is not None:
        await mark_locked(found, found.household_id, found_meals)
        await mark_quick_foods(found, found.household_id, found_meals)
    return recent, found_meals


async def log_search_off(
    found: Viewer, household_id: str, query: str
) -> tuple[list[food_source.FoodResult], dict[str, str]]:
    """The local copy's products for the words (none while it is not ready or a
    read fails), each with its badge for the viewer's score settings, and the
    household food each of their barcodes is filed under."""
    try:
        hits = await food_source.search_foods_by_name(js_trim(query), [])
    except Exception:
        hits = []
    barcodes = [str(h["barcode"]) for h in hits if h.get("barcode")]
    async with run(found.actor) as tx:
        owners = await foods.barcode_food_ids(tx, household_id, barcodes)
        weights = (
            await foods.resolved_score_settings(tx, household_id, found.user_id)
        ).weights
    return scored_hits(hits, weights), owners
