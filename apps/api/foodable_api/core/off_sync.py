"""The Open Food Facts copy: one hourly job, production only.

The job streams OFF's dump and delta files, keeps the region's products, and
writes them into ``off_products``: the fields in ``_KEEP`` unchanged, plus a
``concept`` when a product's ingredients are one known thing. Each full import
also downloads OFF's ingredients taxonomy into ``off_concepts``. Lookups never
call OFF. A local or test api does not register the job, so it never downloads
those files.

After each delta file and each full import, a household that has ``off-follow`` on
has its foods that came from OFF compared with their product in the copy
(``follow_off_changes``), and the numbers and quality tags that differ are copied
onto the ones nobody has edited. The follow step runs in the same transaction as the
file's cursor update (or the import's final state), so a failed step moves neither
and the next try, which compares the rows as they are, catches up. The copy never
goes back, so the step may run after any of them: even the rewrite that writes every
row keeps a row that is newer than the dump's (``_REWRITE``).

Right after it, with ``off-follow`` on or off, the plain foods that read an Open Food
Facts row as their stored fallback are chosen again (``refresh_off_fallbacks``): the
row they hold is copied again where it changed, a food whose row is gone, obsolete or
short of a macro looks for another and keeps its last numbers when there is none, and
a food with a code of its own or a concept and no pick tries again, so it gets numbers
when OFF gains a product for it. So is the plain food of each product the follow step
gave numbers. It runs in the same transaction too, and never waits for a food or a
product a person's write holds: it leaves that plain food out, and once the file has
committed the foods left out that the next file would not look at again are chosen
again (``_tell_recipes``). A food with a concept and no pick costs a concept search each
file, so the step searches ``SEARCH_BATCH`` of them and the others are searched once the file
has committed, a batch at a time.

A plain food gets its ingredient (a concept of the taxonomy) from its name when it is
made, and from ``assign_concepts_and_fallbacks_all`` for every food that was there
before: that pass runs at the end of the first tick whose copy is whole (the taxonomy
loaded, the rewrite done), at the end of each tick that has loaded the taxonomy again,
and again at the end of every tick after a full import until one pass has finished
(``_pass_due``). It is not a step of the file's transaction: it has its own, one for each batch of
``ASSIGN_BATCH`` foods, so a person's write never waits for more than one batch, and a
food a person holds is left for the next try.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import threading
import time
import zlib
from collections.abc import (
    AsyncGenerator,
    Awaitable,
    Callable,
    Iterator,
    Mapping,
    Sequence,
)
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any, Literal, LiteralString, NamedTuple, cast
from urllib.parse import urljoin, urlsplit

import httpx

from foodable_api.core import clock, food_source, recipe_follow
from foodable_api.core.actor import SystemActor
from foodable_api.core.db import Tx, run
from foodable_api.core.flags import is_enabled
from foodable_api.core.food_source import normalize_barcode, off_key
from foodable_api.core.jobs import Job, JobLockLostError
from foodable_api.core.js_text import JS_WS_BODY
from foodable_api.domains.foods import service as foods_service
from foodable_api.domains.foods.service import plural_free_food_key
from foodable_api.domains.nutrition.service import MAX_CALORIES, MAX_MACRO_G

log = logging.getLogger("foodable.off_sync")

type Region = Literal["us", "europe", "all"]
type OffSyncStage = Literal["index", "download", "parse", "write", "delete"]

DUMP_URL = "https://static.openfoodfacts.org/data/openfoodfacts-products.jsonl.gz"
DELTA_BASE = "https://static.openfoodfacts.org/data/delta/"
TAXONOMY_URL = "https://static.openfoodfacts.org/data/taxonomies/ingredients.json"
# What the copy keeps of a product. A change to ``_KEEP`` or to how ``concept`` is
# worked out raises it, and the next tick rewrites every row. A field added to
# ``_KEEP`` also goes into ``_REWRITE``, for the rows it keeps.
KEPT_VERSION = 1
# The real taxonomy is about 4 MB with about 6,900 entries.
MAX_TAXONOMY_BYTES = 16 * 1024 * 1024
MIN_TAXONOMY_ENTRIES = 1000
MAX_TAXONOMY_TEXT = 200
# The longest real chain, a concept and all its ancestors, has 22 tags.
MAX_CONCEPT_TAGS = 64
UPSERT_BATCH = 1000
# The flag that lets a household's products follow the copy, and how many of them
# one read and one product lookup cover.
FOLLOW_FLAG = "off-follow"
FOLLOW_BATCH = 500
# Foods one transaction of the first match reads and writes, and the foods whose
# fallback one transaction of it chooses; the recipes are told in pieces of
# ``TELL_CHUNK``.
ASSIGN_BATCH = 500
# Foods one transaction searches the Open Food Facts copy for: a search of a concept
# of 20,000 rows costs 5 ms a food when it finds no usable row and about 45 ms when it
# does, so a transaction holds its foods for about half a second at most, and a
# person's write waits no longer than that.
SEARCH_BATCH = 10
TELL_CHUNK = 100
# A food a person holds while its batch runs is tried again this many times, this far
# apart, before the pass stops and leaves it to the next tick.
_HELD_TRIES = 2
_HELD_PAUSE_S = 1.0
DELETE_BATCH = 5000
MAX_LINE_BYTES = 4 * 1024 * 1024
QUEUE_BATCHES = 8
READ_CHUNK = 1024 * 1024
HTTP_TIMEOUT = httpx.Timeout(connect=30, read=120, write=30, pool=30)
MAX_REDIRECTS = 5
MAX_CODE_CHARS = 64
MAX_RETRY_AFTER = timedelta(hours=24)
FULL_EVERY = timedelta(days=7)
FULL_MIN_GAP = timedelta(hours=24)
FULL_RETRY_AFTER = timedelta(hours=6)
MAX_INDEX_BYTES = 1024 * 1024
DELTA_EVERY = timedelta(hours=6)
NIGHT_HOURS = frozenset({7, 8, 9, 10})
SEEN_RATIO = 0.8
MISSING_LIST_MAX = 200
_TIME_LIMIT = timedelta(hours=6)
# The scheduler's own limit, a backstop past the run's: the run stops itself at
# ``_TIME_LIMIT`` and records it, then has this long to join its worker and write.
_SCHEDULER_GRACE = timedelta(minutes=15)
_BIGINT_MAX = 2**63 - 1
_BIGINT_MIN = -(2**63)
_LAST_ERROR_CHARS = 500
_WRITE_TIMEOUT_MS = 60_000
_US_TAG = "en:united-states"
_EUROPE_TAGS = frozenset(
    {
        "en:austria",
        "en:belgium",
        "en:bulgaria",
        "en:croatia",
        "en:cyprus",
        "en:czech-republic",
        "en:denmark",
        "en:estonia",
        "en:finland",
        "en:france",
        "en:germany",
        "en:greece",
        "en:hungary",
        "en:ireland",
        "en:italy",
        "en:latvia",
        "en:lithuania",
        "en:luxembourg",
        "en:malta",
        "en:netherlands",
        "en:poland",
        "en:portugal",
        "en:romania",
        "en:slovakia",
        "en:slovenia",
        "en:spain",
        "en:sweden",
        "en:united-kingdom",
        "en:switzerland",
        "en:norway",
        "en:iceland",
        "en:liechtenstein",
    }
)
REGION_TAGS: Mapping[Region, frozenset[str]] = {
    "us": frozenset({_US_TAG}),
    "europe": _EUROPE_TAGS,
    "all": frozenset(),
}
_KEEP = (
    "code",
    "product_name",
    "product_name_en",
    "brands",
    "quantity",
    "serving_size",
    "serving_quantity",
    "serving_quantity_unit",
    "nutrition_data_per",
    "nutriments",
    "nutrient_levels",
    "nutriscore_grade",
    "nova_group",
    "environmental_score_grade",
    "ecoscore_grade",
    "additives_tags",
    "allergens_tags",
    "traces_tags",
    "ingredients_analysis_tags",
    "labels_tags",
    "categories_tags",
    "countries_tags",
    "obsolete",
    "last_modified_t",
    "schema_version",
)
_DELTA_NAME = re.compile(r"^openfoodfacts_products_([0-9]+)_([0-9]+)\.json\.gz\Z")
_URL_RE = re.compile(rf"https?://[^{JS_WS_BODY}\"']+")
_DONE = object()

_region: Region = "us"
_user_agent: str | None = None
# The stage a run is in, for a failure that is not a ``SyncError`` of its own.
_stage: ContextVar[OffSyncStage] = ContextVar("off_sync_stage", default="download")
# Whether this tick has loaded the taxonomy again: its foods are matched again at the end.
_reloaded: ContextVar[bool] = ContextVar("off_sync_reloaded", default=False)


class SyncError(Exception):
    """A sync run stopped. ``stage`` is the log stage; ``retry_after`` is seconds."""

    def __init__(
        self,
        stage: OffSyncStage,
        message: str,
        *,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.stage: OffSyncStage = stage
        self.retry_after = retry_after


@dataclass(frozen=True, slots=True)
class ImportSummary:
    region: Region
    kept: int
    deleted: int
    unknown_schema: int
    size_bytes: int
    took_s: float
    # Whether every row was written, and how many products now have a concept.
    rewrote: bool = False
    with_concept: int = 0
    # What the follow step did: foods changed, values copied, values left alone, and
    # the stored fallbacks the refresh after it changed.
    followed: int = 0
    copied: int = 0
    skipped: int = 0
    fallbacks: int = 0


@dataclass(frozen=True, slots=True)
class DeltaSummary:
    files: int
    upserted: int
    deleted: int
    unknown_schema: int
    followed: int = 0
    copied: int = 0
    skipped: int = 0
    fallbacks: int = 0


@dataclass(slots=True)
class Followed:
    """What one follow step did. ``changed`` lists, by household, the foods whose
    numbers it wrote: the recipes that use them are told once it has committed."""

    followed: int = 0
    copied: int = 0
    skipped: int = 0
    # Plain foods whose stored fallback ``refresh_off_fallbacks`` changed; their ids
    # are in ``changed`` too.
    fallbacks: int = 0
    changed: dict[str, list[str]] = field(default_factory=lambda: {})
    # Every plain food ``refresh_off_fallbacks`` left out because a person's write held
    # it or one of its products, a food the next file would look at again or not: each
    # is chosen again once the step has committed (``_tell_recipes``).
    deferred: dict[str, list[str]] = field(default_factory=lambda: {})
    # The plain foods that want a search (no pick, or one whose row went bad) and that
    # ``refresh_off_fallbacks`` did not search in its transaction (it searches ``SEARCH_BATCH`` of them at most): each is
    # searched once the file has committed, in transactions of their own
    # (``_tell_recipes``).
    unpicked: dict[str, list[str]] = field(default_factory=lambda: {})

    def add(self, other: Followed) -> None:
        self.followed += other.followed
        self.copied += other.copied
        self.skipped += other.skipped
        self.fallbacks += other.fallbacks
        for household_id, food_ids in other.changed.items():
            held = self.changed.setdefault(household_id, [])
            held.extend(i for i in food_ids if i not in held)
        for household_id, food_ids in other.deferred.items():
            kept = self.deferred.setdefault(household_id, [])
            kept.extend(i for i in food_ids if i not in kept)
        for household_id, food_ids in other.unpicked.items():
            waiting = self.unpicked.setdefault(household_id, [])
            waiting.extend(i for i in food_ids if i not in waiting)


@dataclass(frozen=True, slots=True)
class _Plan:
    """What to write onto one food: the numbers that differ, the quality block when
    a field of it does, and the values copied and kept."""

    nutrients: dict[str, float]
    quality: foods_service.FoodQuality | None
    quality_copied: int
    copied: int
    skipped: int

    @property
    def writes(self) -> bool:
        return bool(self.nutrients) or self.quality is not None


@dataclass(frozen=True, slots=True)
class _State:
    region: str | None
    ready: bool
    delta_cursor: int | None
    last_full_at: datetime | None
    last_checked_at: datetime | None
    row_count: int | None
    retry_at: datetime | None
    kept_version: int
    concepts_assigned_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class _DeltaFile:
    start: int
    end: int
    name: str


@dataclass(frozen=True, slots=True)
class _Row:
    code: str
    product: dict[str, object]
    modified: int
    concept: str | None = None


@dataclass(frozen=True, slots=True)
class Concept:
    """One entry of OFF's ingredients taxonomy, as ``off_concepts`` keeps it."""

    id: str
    name_en: str | None
    folded: str
    folded_slug: str
    parents: tuple[str, ...]


@dataclass
class _ParseStats:
    unknown_schema: int = 0
    max_modified: int = 0
    # In-region codes read: a delta counts them itself, a full import reads the
    # count from ``off_import_seen`` (no in-memory set of a whole region).
    saw: int = 0
    # Lines dropped as unreadable (B16): too long, NUL, not JSON, not an object,
    # no usable code, or not UTF-8.
    bad: int = 0


def configure(region: Region, user_agent: str | None) -> None:
    """The region's copy and the User-Agent sent to OFF's static files."""
    global _region, _user_agent
    _region = region
    _user_agent = user_agent


def current_region() -> Region:
    """The region ``configure`` set. Lookups and the canned load read it."""
    return _region


def in_region(product: Mapping[str, object], region: Region) -> bool:
    """Whether ``product`` belongs in ``region``. ``all`` keeps every product."""
    if region == "all":
        return True
    raw = product.get("countries_tags")
    if not isinstance(raw, list):
        return False
    tags = cast("list[object]", raw)
    if region == "us":
        return _US_TAG in tags
    return any(isinstance(tag, str) and tag in _EUROPE_TAGS for tag in tags)


async def sync_tick(*, transport: httpx.BaseTransport | None = None) -> None:
    """One hourly wake-up. Makes no request unless a full import or a delta check is due."""
    with contextlib.suppress(SyncError):
        await _limited(lambda: _tick(transport))


async def full_import(
    region: Region, *, transport: httpx.BaseTransport | None = None
) -> ImportSummary:
    """Stream the dump, keep ``region``, then delete codes the dump no longer has."""
    return await _limited(lambda: _recorded(_full_import(region, transport)))


async def apply_deltas(
    region: Region, *, transport: httpx.BaseTransport | None = None
) -> DeltaSummary:
    """Apply delta files whose window ends after the cursor, oldest first."""

    async def body() -> DeltaSummary:
        listed = await _index(transport)
        return await _apply_files(region, listed, transport)

    return await _limited(lambda: _recorded(body()))


OFF_SYNC_JOB = Job(
    "off-sync",
    every=timedelta(hours=1),
    first_after=timedelta(minutes=2),
    run=sync_tick,
    time_limit=_TIME_LIMIT + _SCHEDULER_GRACE,
)


async def _limited[T](body: Callable[[], Awaitable[T]]) -> T:
    """Run ``body`` for at most ``_TIME_LIMIT``. Past it, the run stops itself and
    records the timeout. A cancel from outside (a lost lock, a shutdown) writes
    nothing."""
    window = asyncio.timeout(_TIME_LIMIT.total_seconds())
    try:
        async with window:
            return await body()
    except TimeoutError as err:
        if not window.expired():
            raise
        timed_out = SyncError(_stage.get(), "timed out after 6 h")
        await _fail(timed_out)
        raise timed_out from err


async def _recorded[T](body: Awaitable[T]) -> T:
    """Record a failed run (``last_error``, ``retry_at``) before passing it on."""
    try:
        return await body
    except SyncError as err:
        await _fail(err)
        raise


async def _tick(transport: httpx.BaseTransport | None) -> None:
    """The step the clock calls for, then, outside every transaction of it, the first
    match of the foods to the ingredients when it is due. A step that failed is raised
    after the match has had its turn: it needs no file from OFF."""
    _reloaded.set(False)
    failure: SyncError | None = None
    try:
        await _step(transport)
    except SyncError as err:
        failure = err
    await _assign_if_due()
    if failure is not None:
        raise failure


async def _step(transport: httpx.BaseTransport | None) -> None:
    try:
        state = await _load_state()
    except Exception as err:
        log.warning("off-sync: state read failed: %s", err)
        return
    now = clock.wall()
    if state.retry_at is not None and state.retry_at > now:
        return
    rewrite_owed = state.kept_version < KEPT_VERSION
    if (
        not state.ready
        or state.region != _region
        or rewrite_owed
        or _weekly_due(state, now)
    ):
        try:
            await _recorded(_full_import(_region, transport))
        except SyncError as err:
            # OFF named a wait: nothing more is asked of it, delta files included.
            if err.retry_after is not None:
                raise
            # Only an owed rewrite on a filled copy in the right region lets the
            # delta files go on; any other failed import stops the run.
            if not (rewrite_owed and state.ready and state.region == _region):
                raise
            await _deltas_while_rewrite_waits(now, transport)
        return
    if not _deltas_due(state, now):
        return
    listed = await _recorded(_index(transport))
    if _cursor_stale(listed, state.delta_cursor) and _gap_open(state, now):
        await _recorded(_full_import(_region, transport))
        return
    await _recorded(_apply_files(_region, listed, transport))


async def _deltas_while_rewrite_waits(
    now: datetime, transport: httpx.BaseTransport | None
) -> None:
    """A copy that is ready and in the right region takes its due delta files while
    the forced rewrite keeps failing. Its failure stays recorded, so it still waits."""
    # Recording the failure drops a lost job lock without a word. This read raises
    # it again, so a run that lost its lock asks OFF for nothing.
    state = await _load_state()
    if not _deltas_due(state, now):
        return
    listed = await _recorded(_index(transport))
    await _recorded(_apply_files(_region, listed, transport))


async def _index(transport: httpx.BaseTransport | None) -> list[_DeltaFile]:
    _stage.set("index")
    return await asyncio.to_thread(_fetch_index, transport)


@contextlib.asynccontextmanager
async def _tx(stage: OffSyncStage, timeout_ms: int | None = None) -> AsyncGenerator[Tx]:
    """A system transaction whose failure stops the run as ``stage``. A lost lock
    passes through as itself, so nothing is written for it."""
    try:
        async with run(SystemActor(), timeout_ms=timeout_ms) as tx:
            yield tx
    except SyncError, JobLockLostError:
        raise
    except Exception as err:
        raise SyncError(stage, f"{type(err).__name__}: {err}") from err


def _weekly_due(state: _State, now: datetime) -> bool:
    if now.hour not in NIGHT_HOURS:
        return False
    if state.last_full_at is None:
        return True
    return now - state.last_full_at >= FULL_EVERY


def _deltas_due(state: _State, now: datetime) -> bool:
    if state.last_checked_at is None:
        return True
    return now - state.last_checked_at >= DELTA_EVERY


def _gap_open(state: _State, now: datetime) -> bool:
    if state.last_full_at is None:
        return True
    return now - state.last_full_at >= FULL_MIN_GAP


def _cursor_stale(files: list[_DeltaFile], cursor: int | None) -> bool:
    if not files:
        return False
    oldest = min(item.start for item in files)
    return cursor is None or cursor < oldest


async def _full_import(
    region: Region, transport: httpx.BaseTransport | None
) -> ImportSummary:
    started = time.monotonic()
    state = await _load_state()
    first_ready = not state.ready
    region_changed = state.region != region
    baseline = state.row_count or 0
    same_region = state.region == region
    # A copy kept in an older shape is rewritten whole, from the new taxonomy.
    rewrite = state.kept_version < KEPT_VERSION
    parents = await _taxonomy_for_import(rewrite, transport)
    # ``load_concepts`` leaves the stage at ``write``: the dump is a download again.
    _stage.set("download")
    await _execute("truncate public.off_import_seen")
    stats = _ParseStats()
    stop = threading.Event()
    await _stream(
        DUMP_URL,
        "download",
        transport,
        stop,
        stats,
        region,
        seen=True,
        parents=parents,
        rewrite=rewrite,
    )
    stats.saw = await _count("public.off_import_seen")
    _log_bad(stats.bad)
    if stats.saw == 0:
        raise SyncError("write", "full import kept no rows")
    deleted = 0
    skip: str | None = None
    if same_region and baseline > 0 and stats.saw < SEEN_RATIO * baseline:
        skip = f"delete skipped: saw {stats.saw} of {baseline}"
        log.warning("off-sync: %s", skip)
    else:
        _stage.set("delete")
        deleted = await _delete_unseen()
    _stage.set("write")
    await _execute("truncate public.off_import_seen")
    now = clock.wall()
    row_count = await _count("public.off_products")
    # Only a rewrite writes a version, so a reset made while a weekly import ran stays.
    kept_version = KEPT_VERSION if rewrite else 0
    # The follow step and the state commit together: a step that fails leaves the
    # copy as it was and waits like any failed run, so the dump is not asked for
    # again before the recorded wait is over.
    async with _tx("write", _WRITE_TIMEOUT_MS) as tx:
        followed = await follow_off_changes(tx)
        followed.add(await refresh_off_fallbacks(tx, followed))
        await tx.execute(
            "update public.off_sync_state set ready = true, region = %s, "
            "row_count = %s, last_full_at = %s, last_checked_at = null, "
            "delta_cursor = %s, last_run_at = %s, last_error = %s, retry_at = null, "
            "kept_version = greatest(kept_version, %s) "
            "where id = 1",
            (
                region,
                row_count,
                now,
                stats.max_modified,
                now,
                skip,
                kept_version,
            ),
        )
    await _tell_recipes(followed)
    size = await _table_size()
    with_concept = await _concept_count()
    took = time.monotonic() - started
    log.info(
        "off-sync: full import region=%s kept=%s deleted=%s unknown_schema=%s "
        "size=%s took=%s followed=%s copied=%s skipped=%s fallbacks=%s rewrite=%s "
        "with_concept=%s",
        region,
        stats.saw,
        deleted,
        stats.unknown_schema,
        size,
        f"{took:.3f}",
        followed.followed,
        followed.copied,
        followed.skipped,
        followed.fallbacks,
        rewrite,
        with_concept,
    )
    if first_ready or region_changed:
        await _report_missing()
    return ImportSummary(
        region=region,
        kept=stats.saw,
        deleted=deleted,
        unknown_schema=stats.unknown_schema,
        size_bytes=size,
        took_s=took,
        rewrote=rewrite,
        with_concept=with_concept,
        followed=followed.followed,
        copied=followed.copied,
        skipped=followed.skipped,
        fallbacks=followed.fallbacks,
    )


async def _apply_files(
    region: Region,
    listed: list[_DeltaFile],
    transport: httpx.BaseTransport | None,
) -> DeltaSummary:
    state = await _load_state()
    cursor = -1 if state.delta_cursor is None else state.delta_cursor
    files = sorted(
        (item for item in listed if item.end > cursor),
        key=lambda item: (item.start, item.end),
    )
    upserted = 0
    deleted = 0
    unknown = 0
    bad = 0
    followed = Followed()
    # While the copy is not filled (a rewrite is owed, or an import is owed or failed
    # half way) only some rows have their ingredient: a search would keep one of
    # those for good. The import that fills it searches.
    search_off = foods_service.off_copy_is_filled(
        ready=state.ready,
        kept_version=state.kept_version,
        region=state.region,
        expected_version=KEPT_VERSION,
        expected_region=region,
    )
    parents = await _stored_parents() if files else {}
    for item in files:
        _stage.set("download")
        stats = _ParseStats()
        out_of_region: list[str] = []
        stop = threading.Event()
        await _stream(
            DELTA_BASE + item.name,
            "download",
            transport,
            stop,
            stats,
            region,
            seen=False,
            parents=parents,
            out_of_region=out_of_region,
        )
        _stage.set("delete")
        deleted += await _delete_codes(out_of_region)
        _stage.set("write")
        # The file's products are committed. The follow step and the cursor commit
        # together, so a step that fails leaves the cursor, and the next try reads
        # the file again, its products write nothing, and the step catches up.
        async with _tx("write", _WRITE_TIMEOUT_MS) as tx:
            found = await follow_off_changes(tx)
            found.add(await refresh_off_fallbacks(tx, found, search_off=search_off))
            await tx.execute(
                "update public.off_sync_state set delta_cursor = %s where id = 1",
                (item.end,),
            )
        await _tell_recipes(found, search_off=search_off)
        followed.add(found)
        upserted += stats.saw
        unknown += stats.unknown_schema
        bad += stats.bad
    _log_bad(bad)
    _stage.set("write")
    now = clock.wall()
    row_count = await _count("public.off_products")
    async with _tx("write", _WRITE_TIMEOUT_MS) as tx:
        # A wait still running belongs to a failed rewrite, which these files do not end.
        await tx.execute(
            "update public.off_sync_state set row_count = %s, last_checked_at = %s, "
            "last_run_at = %s, "
            "last_error = case when retry_at > %s then last_error end, "
            "retry_at = case when retry_at > %s then retry_at end where id = 1",
            (row_count, now, now, now, now),
        )
    log.info(
        "off-sync: deltas files=%s upserted=%s deleted=%s unknown_schema=%s "
        "followed=%s copied=%s skipped=%s fallbacks=%s",
        len(files),
        upserted,
        deleted,
        unknown,
        followed.followed,
        followed.copied,
        followed.skipped,
        followed.fallbacks,
    )
    return DeltaSummary(
        files=len(files),
        upserted=upserted,
        deleted=deleted,
        unknown_schema=unknown,
        followed=followed.followed,
        copied=followed.copied,
        skipped=followed.skipped,
        fallbacks=followed.fallbacks,
    )


async def _stream(
    url: str,
    stage: OffSyncStage,
    transport: httpx.BaseTransport | None,
    stop: threading.Event,
    stats: _ParseStats,
    region: Region,
    *,
    seen: bool,
    parents: Mapping[str, Sequence[str]],
    rewrite: bool = False,
    out_of_region: list[str] | None = None,
) -> None:
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[object] = asyncio.Queue(QUEUE_BATCHES)
    holder: list[BaseException] = []

    def worker() -> None:
        try:
            _download(
                url,
                stage,
                transport,
                stop,
                loop,
                queue,
                stats,
                region,
                out_of_region,
                parents,
            )
            _handoff(loop, queue, stop, _DONE)
        except BaseException as err:
            holder.append(err)
            _handoff(loop, queue, stop, err)

    thread = threading.Thread(target=worker, name="off-sync", daemon=True)
    thread.start()
    try:
        while True:
            item = await queue.get()
            if item is _DONE or isinstance(item, BaseException):
                break
            if isinstance(item, list):
                await _upsert(cast("list[_Row]", item), seen=seen, rewrite=rewrite)
    finally:
        stop.set()
        await asyncio.to_thread(thread.join, 30)
    if holder:
        err = holder[0]
        if isinstance(err, SyncError):
            raise err
        raise SyncError(stage, f"{type(err).__name__}: {err}") from err


def _download(
    url: str,
    stage: OffSyncStage,
    transport: httpx.BaseTransport | None,
    stop: threading.Event,
    loop: asyncio.AbstractEventLoop,
    queue: asyncio.Queue[object],
    stats: _ParseStats,
    region: Region,
    out_of_region: list[str] | None,
    parents: Mapping[str, Sequence[str]],
) -> None:
    batch: list[_Row] = []
    # A delta file is small, so it counts its distinct codes here; a full import
    # counts them in ``off_import_seen`` instead of holding a whole region.
    seen: set[str] | None = set() if out_of_region is not None else None

    def emit(row: _Row | None, code_out: str | None = None) -> None:
        if code_out is not None and out_of_region is not None:
            out_of_region.append(code_out)
        if row is None:
            return
        batch.append(row)
        if len(batch) >= UPSERT_BATCH:
            _flush()

    def _flush() -> None:
        if not batch:
            return
        rows = _dedupe(batch)
        batch.clear()
        if not _handoff(loop, queue, stop, rows):
            raise SyncError(stage, "stopped")

    with httpx.Client(
        transport=transport, timeout=HTTP_TIMEOUT, follow_redirects=False
    ) as client:
        response = _open(client, url, stage)
        try:
            for line in _gunzip_lines(response, stop, stage, stats):
                if stop.is_set():
                    return
                row, out_code = _read_line(
                    line, region, stats, parents, prefilter=out_of_region is None
                )
                if out_code is not None:
                    emit(None, out_code)
                elif row is not None:
                    if seen is not None and row.code not in seen:
                        stats.saw += 1
                        seen.add(row.code)
                    emit(row)
            _flush()
        finally:
            response.close()


def _read_line(
    line: bytes,
    region: Region,
    stats: _ParseStats,
    parents: Mapping[str, Sequence[str]],
    *,
    prefilter: bool,
) -> tuple[_Row | None, str | None]:
    """``(row, out_of_region_code)``. A skipped line is ``(None, None)``."""
    if line.endswith(b"\r"):
        line = line[:-1]
    if not line:
        return None, None
    # A full import can drop a line that cannot be in the region. A delta
    # has to parse it: a product that left the region is deleted by its code.
    if prefilter and region != "all" and not _prefilter(line, region):
        return None, None
    if b"\x00" in line or b"\\u0000" in line:
        stats.bad += 1
        return None, None
    try:
        text = line.decode("utf-8")
    except UnicodeDecodeError:
        stats.bad += 1
        return None, None
    try:
        parsed = cast("object", json.loads(text))
    except json.JSONDecodeError, RecursionError, ValueError:
        stats.bad += 1
        return None, None
    if not isinstance(parsed, dict):
        stats.bad += 1
        return None, None
    raw = cast("dict[object, object]", parsed)
    if _has_surrogate(raw):
        stats.bad += 1
        return None, None
    document = {key: item for key, item in raw.items() if isinstance(key, str)}
    modified = _modified(document.get("last_modified_t"))
    if modified > stats.max_modified:
        stats.max_modified = modified
    version = document.get("schema_version")
    if isinstance(version, int) and not isinstance(version, bool) and version > 1004:
        stats.unknown_schema += 1
    code = _code(document.get("code"))
    if code is None:
        stats.bad += 1
        return None, None
    if not in_region(document, region):
        return None, code
    concept = concept_of(document.get("ingredients_tags"), parents)
    return _Row(code, _cut(document), modified, concept), None


def _log_bad(count: int) -> None:
    if count:
        log.warning("off-sync: skipped %s unreadable lines", count)


def _prefilter(line: bytes, region: Region) -> bool:
    if region == "us":
        return b'"en:united-states"' in line
    return any(f'"{tag}"'.encode() in line for tag in _EUROPE_TAGS)


def _cut(document: Mapping[str, object]) -> dict[str, object]:
    kept = {key: document[key] for key in _KEEP if key in document}
    nutrition = document.get("nutrition")
    if isinstance(nutrition, dict) and "aggregated_set" in nutrition:
        kept["nutrition"] = {"aggregated_set": nutrition["aggregated_set"]}
    return kept


def _modified(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    if value < _BIGINT_MIN or value > _BIGINT_MAX:
        return 0
    return value


def _code(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    if len(value) > MAX_CODE_CHARS:
        return None
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return None
    return value


def _has_surrogate(value: object) -> bool:
    if isinstance(value, str):
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            return True
        return False
    if isinstance(value, dict):
        pairs = cast("dict[object, object]", value)
        return any(
            _has_surrogate(key) or _has_surrogate(item) for key, item in pairs.items()
        )
    if isinstance(value, list):
        items = cast("list[object]", value)
        return any(_has_surrogate(item) for item in items)
    return False


def _dedupe(rows: list[_Row]) -> list[_Row]:
    by_code: dict[str, _Row] = {}
    for row in rows:
        previous = by_code.get(row.code)
        if previous is None or row.modified >= previous.modified:
            by_code[row.code] = row
    return list(by_code.values())


# ---------------------------------------------------------------------------
# Following the copy: household foods that came from OFF


async def follow_off_changes(tx: Tx) -> Followed:
    """Compare every household food that came from OFF with its product in the copy
    and copy what differs onto the ones nobody has edited, for each household that
    has ``off-follow`` on.

    It compares the rows as they are now, not the codes a delta file changed, so a
    retried file catches up and switching the flag on later takes the next pass.
    Only a food whose source is still ``openfoodfacts`` follows: a person's edit
    makes it ``manual`` first.

    The locks it takes, inside ``tx``: plain reads first (the households, their flags,
    their foods, the products), then ``for no key update`` on each food it writes, in
    ascending id within a household (the order the foods domain takes foods in), and
    last the cursor or state row, which the caller updates. It locks no product row
    and no recipe. A lookup reads ``off_sync_state`` and then ``off_products``, and a
    person's edit locks foods in that same order, so neither can wait on the follow
    while the follow waits on it.

    A person's edit of a food's numbers that holds the food first has committed by
    the time the follow has the lock, and the re-read made then shows the food as
    ``manual``: it is skipped. An edit that arrives later waits, and changes the
    followed values."""
    result = Followed()
    households = await tx.fetch(
        "select distinct household_id::text as household_id from public.foods "
        "where off_source_id is not null and nutrition_source = 'openfoodfacts' "
        "and archived_at is null order by 1"
    )
    store = foods_service.store_of(tx)
    for row in households:
        household_id = str(row["household_id"])
        if not await is_enabled(FOLLOW_FLAG, household_id):
            continue
        await _follow_household(tx, store, household_id, result)
    return result


_FALLBACK_SELECT: LiteralString = (
    "select household_id::text as household_id, id::text as id, "
    # The one kind that costs a concept search every file until it finds a row.
    "(concept is not null and fallback_off_code is null) as unpicked "
    "from public.foods "
    "where kind = 'food' and generic_food_id is null and archived_at is null "
    # No custom numbers: all four macros typed on it, not from OFF.
    "and not (calories is not null and protein_g is not null "
    "and carbs_g is not null and fat_g is not null "
    "and nutrition_source is distinct from 'openfoodfacts') "
    # Something to read: a pick it holds, a concept, or a code of its own.
    "and (fallback_off_code is not null "
    "or concept is not null "
    "or (off_source_id is not null and nutrition_source = 'openfoodfacts')) "
    # Holds an OFF pick (to copy again, or to replace), or could still get one: no
    # product pick, and no usual product whose numbers it reads (one with no nutrients
    # counts as none, as in ``resolve_product``).
    "and (fallback_off_code is not null "
    "or (fallback_product_id is null "
    "and not exists (select 1 from public.foods usual "
    "where usual.id = foods.usual_product_id "
    "and num_nonnulls(usual.calories, usual.protein_g, usual.carbs_g, usual.fat_g, "
    "usual.fiber_g, usual.sugar_g, usual.alcohol_g, usual.caffeine_mg) > 0)"
    ")) "
)
_FALLBACK_CANDIDATES: LiteralString = _FALLBACK_SELECT + "order by household_id, id"
# The candidates that hold no pick yet: what the first match chooses for.
_UNPICKED_CANDIDATES: LiteralString = (
    _FALLBACK_SELECT + "and fallback_off_code is null order by household_id, id"
)


async def refresh_off_fallbacks(
    tx: Tx, followed: Followed | None = None, *, search_off: bool = True
) -> Followed:
    """Chooses again the stored fallback of every plain food that reads, or could
    read, a row of the Open Food Facts copy, from the rows as they are now (so a
    retried file catches up), with ``off-follow`` on or off:

    - a food holding a pick whose row still qualifies and is possible has the row's
      kept fields copied again where they differ;
    - a food whose row is gone, obsolete, short of a macro or no longer possible
      (``foods_service.off_row_is_possible``) looks for another in its concept, read as
      ``foods_service.pick_from_ingredient`` reads it; with none it keeps its pick and
      the last numbers it had (the foods rule: a held pick is never swapped for
      nothing), and tries again after the next file;
    - a food with a code of its own or a concept, no usual that has any nutrient, no
      custom numbers and no stored pick searches its concept and its own row, so it gets numbers once OFF
      gains a product for it;
    - the plain food of each product the follow step gave numbers to (``followed``):
      a product that was short of a macro may now be the food's pick, and a pick
      whose numbers moved is a different set of figures.

    It runs after ``follow_off_changes`` in the same transaction, and asks the state of
    the copy through its caller: a full import has just filled the copy and commits the
    state row with it, and a delta file's caller passes ``search_off=False`` while the
    copy is not filled (``foods_service.off_copy_is_filled``: not ready, a rewrite
    owed, or another region). Every other search of the copy asks the same rule (a
    person's write, ``refresh_fallback``; the first match, ``_assign_ready``), so a
    half-filled copy is never searched: each food keeps the pick it holds, or none,
    until the import that fills it. It never
    waits (``refresh_fallback(wait=False)``): the
    follow step holds foods already, a lock taken below one it holds could wait on a
    person's write that holds the lower food and waits for the higher. It takes the
    plain foods ``no key update`` and each of their live products ``key share``, by
    id, nobody else holding them, and leaves a plain food out when it or one of its
    products is held. Every food it leaves out is in ``deferred``, whether or not the
    next file would look at it again, and ``_tell_recipes`` chooses it again once the
    transaction has committed. A food whose concept search gives no pick is searched
    again after every file: one with none, and one whose held row went bad with nothing
    to replace it. So each file costs the search, on a concept of 20,000 rows about 5 ms
    a food when no row has four macros and about 45 ms when some do, picked or refused by
    the rule, and a food that gets a pick costs nothing after. Searched in this transaction, 300 foods held every food of the step for 1.6 s
    a file (5.4 s on the first, 100 of them finding a row), and a person's write of one
    of them waited that long; so only ``SEARCH_BATCH`` of them are searched here and the
    others are in ``unpicked``, searched after the commit, ``SEARCH_BATCH`` at a time,
    each batch in a transaction of its own. A food with no pick past that number is not
    even locked here; one whose held row went bad is known only once it is read
    (``foods_service.SearchRoom``), and keeps its last numbers until it is searched.
    Returns what it changed, for the recipes to be told once the transaction has
    committed (``_tell_recipes``)."""
    result = Followed()
    store = foods_service.store_of(tx)
    by_household: dict[str, list[str]] = {}
    # A food with a concept and no pick searches the concept every file until it finds
    # a row, which holds it (and every food of the step) for as long as all of them
    # take: at most ``SEARCH_BATCH`` of them are searched here, and the rest after the
    # file has committed, a batch at a time (``_tell_recipes``).
    room = SEARCH_BATCH
    for row in await tx.fetch(_FALLBACK_CANDIDATES):
        household_id = str(row["household_id"])
        if row["unpicked"]:
            if room == 0:
                result.unpicked.setdefault(household_id, []).append(str(row["id"]))
                continue
            room -= 1
        by_household.setdefault(household_id, []).append(str(row["id"]))
    if followed is not None:
        for household_id, changed_ids in followed.changed.items():
            held = by_household.setdefault(household_id, [])
            known = set(held)
            held.extend(i for i in changed_ids if i not in known)
    searches = foods_service.SearchRoom(SEARCH_BATCH)
    for household_id, food_ids in by_household.items():
        for start in range(0, len(food_ids), FOLLOW_BATCH):
            left: list[str] = []
            changed = await foods_service.refresh_fallback(
                store,
                household_id,
                food_ids[start : start + FOLLOW_BATCH],
                search_off=search_off,
                wait=False,
                left=left,
                room=searches,
            )
            if searches.later:
                result.unpicked.setdefault(household_id, []).extend(searches.later)
                searches.later = []
            result.fallbacks += len(changed)
            result.changed.setdefault(household_id, []).extend(changed)
            if left:
                result.deferred.setdefault(household_id, []).extend(left)
    return result


async def _choose_again(
    household_id: str,
    food_ids: Sequence[str],
    failed: list[str] | None = None,
    batch: int = FOLLOW_BATCH,
    *,
    search_off: bool = True,
) -> list[str]:
    """Chooses again, once the file has committed, the plain foods it left out, in
    units so small that a food held for as long as a statement may wait costs only
    itself: the foods nobody holds now go in batches of ``FOLLOW_BATCH``, never
    waiting (most are free by now, and it is a handful of transactions for hundreds),
    and each food still held comes back and is chosen again alone, in a transaction
    of its own that waits for its holder as any write does. A transaction that fails
    is logged and loses only its own foods: the next write that touches a food, or
    the next file, chooses again. Returns the foods whose pick changed; the foods of a
    transaction that failed are added to ``failed`` when it is given. A lost job lock
    stops the run."""
    changed: list[str] = []
    held: list[str] = []
    for start in range(0, len(food_ids), batch):
        piece = food_ids[start : start + batch]
        left: list[str] = []
        try:
            changed.extend(
                await foods_service.refresh_after_commit(
                    SystemActor(),
                    household_id,
                    piece,
                    search_off=search_off,
                    wait=False,
                    left=left,
                )
            )
        except JobLockLostError:
            raise
        except Exception:
            log.exception("off-sync: fallbacks were not chosen again for %s", piece)
            if failed is not None:
                failed.extend(piece)
            continue
        held.extend(left)
    for food_id in held:
        try:
            changed.extend(
                await foods_service.refresh_after_commit(
                    SystemActor(),
                    household_id,
                    [food_id],
                    search_off=search_off,
                )
            )
        except JobLockLostError:
            raise
        except Exception:
            log.exception("off-sync: fallbacks were not chosen again for %s", food_id)
            if failed is not None:
                failed.append(food_id)
    return changed


async def _tell_recipes(followed: Followed, *, search_off: bool = True) -> None:
    """Once the step has committed: the plain foods it left alone are chosen again, in
    a transaction of their own (a failure is logged, and the next run or the next
    write that touches the food chooses again), and the recipes that read a food
    whose numbers the step changed re-snapshot their future meals, as they do after
    any food write: that takes the recipe's lock, which comes before a food's.
    ``search_off`` is the step's own (``refresh_off_fallbacks``)."""
    for household_id, food_ids in followed.deferred.items():
        changed = await _choose_again(
            household_id,
            food_ids,
            search_off=search_off,
        )
        held = followed.changed.setdefault(household_id, [])
        held.extend(i for i in changed if i not in held)
    for household_id, food_ids in followed.unpicked.items():
        searched = await _choose_again(
            household_id,
            food_ids,
            batch=SEARCH_BATCH,
            search_off=search_off,
        )
        followed.fallbacks += len(searched)
        held = followed.changed.setdefault(household_id, [])
        held.extend(i for i in searched if i not in held)
    for household_id, food_ids in followed.changed.items():
        await _tell_in_pieces(household_id, food_ids)


async def _tell_in_pieces(household_id: str, food_ids: Sequence[str]) -> None:
    """Tells the recipes (and the meals from today on that follow a food) about foods
    whose numbers changed, ``TELL_CHUNK`` foods at a time, each piece in its own
    transactions: a first match can change hundreds, and a recipe's lock is held only
    while that piece is followed."""
    ids = list(dict.fromkeys(food_ids))
    for start in range(0, max(len(ids), 1), TELL_CHUNK):
        await recipe_follow.after_food_write(
            SystemActor(), household_id, ids[start : start + TELL_CHUNK]
        )


# ---------------------------------------------------------------------------
# The first match of the foods to the ingredients

# The plain foods whose name is matched: the rule of ``concept_eligible`` (a plain food,
# not a supply, a product, a branded or scanned food or a quick log), live, with no
# ingredient and none chosen by a person. A person's none (a cleared food) is a
# ``person`` source, so it stays none.
_ASSIGN_ELIGIBLE: LiteralString = (
    "kind = 'food' and generic_food_id is null and brand is null "
    "and off_source_id is null and not quick_logged and archived_at is null "
    "and concept is null and concept_source is distinct from 'person'"
)
# An ingredient the name match gave, or none was recorded for (never a person's), that
# the loaded taxonomy does not have.
_STALE_CONCEPT: LiteralString = (
    "concept is not null and concept_source is distinct from 'person' "
    "and not exists (select 1 from public.off_concepts k where k.id = foods.concept)"
)
_STALE_PAGE: LiteralString = (
    "select id::text as id from public.foods where "  # noqa: S608 - fixed text
    + _STALE_CONCEPT
    + " order by id limit %s for no key update skip locked"
)
_STALE_COUNT: LiteralString = (
    "select count(*)::bigint as n from public.foods where "  # noqa: S608 - fixed text
    + _STALE_CONCEPT
)
_ASSIGN_PAGE: LiteralString = (
    "select id::text as id from public.foods where "  # noqa: S608 - fixed text
    + _ASSIGN_ELIGIBLE
    + " and (%s::uuid is null or id > %s::uuid) order by id limit %s"
)
_ASSIGN_LOCK: LiteralString = (
    "select id::text as id, name, ("  # noqa: S608 - fixed text
    + _ASSIGN_ELIGIBLE
    + ") as eligible from public.foods where id = any(%s::uuid[]) "
    "order by id for no key update skip locked"
)


class _Batch(NamedTuple):
    """One transaction of the first match: the foods it looked at, the last of them
    (where the next one starts), those a person's write held (left for another try)
    and how many it gave an ingredient."""

    size: int
    last: str | None
    held: list[str]
    matched: int


def _pass_due(state: _State) -> bool:
    """Whether a pass of the first match is owed: none has finished yet, this tick has
    loaded the taxonomy again, or a full import has finished since the last pass did
    (a pass that was cut short after the taxonomy was loaded again leaves the import's
    time later than its own, so the next tick makes it again, as often as it takes)."""
    assigned = state.concepts_assigned_at
    if assigned is None or _reloaded.get():
        return True
    return state.last_full_at is not None and state.last_full_at > assigned


async def _assign_if_due() -> None:
    """The match when a pass is owed (``_pass_due``): one pass, so a first tick does not
    do its work twice. A failure is logged and stops nothing: the pass needs no file,
    and the next tick resumes."""
    try:
        if not _pass_due(await _load_state()):
            return
        await assign_concepts_and_fallbacks_all()
    except JobLockLostError:
        raise
    except Exception as err:
        log.warning("off-sync: ingredients were not matched: %s", err)


async def assign_concepts_and_fallbacks_all() -> bool:
    """Gives every plain food whose name is one ingredient of the taxonomy that
    ingredient, and chooses the fallback of each plain food that has one and no pick,
    so the foods that were there before the match read numbers as a food made now does.
    Whether it finished: only then is ``concepts_assigned_at`` set to now, by the first
    pass that finishes (which lets ``strict-macros`` be turned on, and every write
    search the copy) and by each one after it (which is what tells a pass that was cut
    short from one that was not: ``_pass_due``). A pass that did not finish leaves what
    it wrote and is made again by the next tick.

    It runs with ``off-follow`` on or off, after the file's transaction has committed
    and never inside it: one transaction for each ``ASSIGN_BATCH`` foods, locking them
    ``no key update`` by id and skipping a food a person's write holds, so a person never
    waits for more than a batch and is never overwritten (each write repeats
    ``concept_source is distinct from 'person'``). The pass is the one writer of an
    ingredient that is not a person's or a food's own make: the sync's job lock
    serializes it with the files."""
    try:
        if not await _assign_ready():
            return False
        started = time.monotonic()
        cleared_all = await _clear_lost_concepts()
        matched, left = await _match_names()
        chosen = await _choose_unpicked()
        found = chosen.found
        done = cleared_all and not left and chosen.complete
        if done:
            async with _tx("write") as tx:
                await tx.execute(
                    "update public.off_sync_state set concepts_assigned_at = %s "
                    "where id = 1",
                    (clock.wall(),),
                )
            # A person's write that ran while the pass chose rows read the column as
            # null: it searched nothing, and its food was not among those the pass
            # read. Read the candidates once more, now that a write sees the copy as
            # matched, and choose the ones that were not there before.
            found += (await _choose_unpicked(chosen.seen)).found
        log.info(
            "off-sync: ingredients matched=%s held=%s fallbacks=%s "
            "without_numbers=%s done=%s took=%s",
            matched,
            len(left),
            found,
            await _count_foods_without_numbers(),
            done,
            f"{time.monotonic() - started:.3f}",
        )
        return done
    except JobLockLostError:
        raise
    except Exception as err:
        log.warning("off-sync: ingredients were not matched: %s", err)
        return False


async def _assign_ready() -> bool:
    """Whether the first match may search the copy: the taxonomy is loaded and the copy
    is filled (``foods_service.off_copy_is_filled``: ready, of the version the code
    keeps and of the region the sync is set to), as every other search of it asks. A
    full import loads the taxonomy before it fills the copy, so an import that failed
    half way leaves the taxonomy loaded and the copy half filled, and a pass that
    searched it would keep the only row there so far for good."""
    async with _tx("write") as tx:
        state = await foods_service.off_copy_state(tx)
        loaded = await tx.fetch("select 1 from public.off_concepts limit 1")
    return (
        state is not None
        and bool(loaded)
        and foods_service.off_copy_is_filled(
            ready=state.ready,
            kept_version=state.kept_version,
            region=state.region,
            expected_version=KEPT_VERSION,
            expected_region=_region,
        )
    )


async def _clear_lost_concepts() -> bool:
    """Clears the ingredient the name match gave a food and the taxonomy no longer
    has (a person's is shown by its slug and counts as none, and stays). The fallback
    it chose is left as it is: the food keeps its numbers. Whether none is left."""
    while True:
        async with _tx("write", _WRITE_TIMEOUT_MS) as tx:
            stale = await tx.fetch(_STALE_PAGE, (ASSIGN_BATCH,))
            await _clear_concepts(tx, [str(row["id"]) for row in stale])
        if not stale:
            break
    async with _tx("write") as tx:
        left = await tx.fetch(_STALE_COUNT)
    return int(left[0]["n"]) == 0


async def _match_names() -> tuple[int, list[str]]:
    """Matches the names of the foods that have no ingredient, a batch at a time, and
    tries again the foods a person's write held. Returns how many foods it gave an
    ingredient and the foods still held after the tries."""
    matched = 0
    held: list[str] = []
    after: str | None = None
    while True:
        batch = await _assign_batch(after)
        matched += batch.matched
        held.extend(batch.held)
        after = batch.last
        if batch.size < ASSIGN_BATCH:
            break
    for _ in range(_HELD_TRIES):
        if not held:
            break
        await asyncio.sleep(_HELD_PAUSE_S)
        async with _tx("write", _WRITE_TIMEOUT_MS) as tx:
            held, found = await _assign_ids(tx, held)
        matched += found
    return matched, held


async def _assign_batch(after: str | None) -> _Batch:
    """One transaction of the match: the next ``ASSIGN_BATCH`` foods after ``after``."""
    async with _tx("write", _WRITE_TIMEOUT_MS) as tx:
        page = await tx.fetch(_ASSIGN_PAGE, (after, after, ASSIGN_BATCH))
        ids = [str(row["id"]) for row in page]
        if not ids:
            return _Batch(0, None, [], 0)
        held, matched = await _assign_ids(tx, ids)
    return _Batch(len(ids), ids[-1], held, matched)


async def _assign_ids(tx: Tx, ids: Sequence[str]) -> tuple[list[str], int]:
    """Matches these foods, in this transaction: locks the ones nobody holds, reads
    each one's name and whether it still qualifies under the lock, and writes the
    ingredient of each that folds to exactly one entry. Returns the foods it could not
    lock and how many it wrote."""
    locked = await tx.fetch(_ASSIGN_LOCK, (list(ids),))
    taken = {str(row["id"]) for row in locked}
    held = [i for i in ids if i not in taken]
    keys: dict[str, str] = {}
    for row in locked:
        key = plural_free_food_key(str(row["name"]))
        if row["eligible"] and key:
            keys[str(row["id"])] = key
    if not keys:
        return held, 0
    wanted = sorted(set(keys.values()))
    entries = await tx.fetch(
        "select id, folded, folded_slug from public.off_concepts "
        "where folded = any(%s) or folded_slug = any(%s)",
        (wanted, wanted),
    )
    by_key: dict[str, set[str]] = {}
    for entry in entries:
        for key in {str(entry["folded"]), str(entry["folded_slug"])}:
            if key in wanted:
                by_key.setdefault(key, set()).add(str(entry["id"]))
    chosen: dict[str, str] = {}
    for food_id, key in keys.items():
        concept = foods_service.one_concept(sorted(by_key.get(key, ())))
        if concept is not None:
            chosen[food_id] = concept
    await _write_concepts(tx, chosen)
    return held, len(chosen)


_WRITE_CONCEPTS: LiteralString = (
    "update public.foods f set concept = m.concept, concept_source = 'name' "
    "from unnest(%s::uuid[], %s::text[]) as m(id, concept) "
    "where f.id = m.id and f.concept is null "
    "and f.concept_source is distinct from 'person'"
)
_CLEAR_CONCEPTS: LiteralString = (
    "update public.foods set concept = null, concept_source = null "
    "where id = any(%s::uuid[]) "
    "and concept_source is distinct from 'person'"
)


async def _write_concepts(tx: Tx, chosen: Mapping[str, str]) -> None:
    """Gives each food its ingredient by name, where it has none and a person has not
    chosen (or cleared) one: a person's choice wins whatever happened since the read."""
    if not chosen:
        return
    await tx.execute(_WRITE_CONCEPTS, (list(chosen), list(chosen.values())))


async def _clear_concepts(tx: Tx, ids: Sequence[str]) -> None:
    """Takes the ingredient off each food whose source is not a person's. The pick it
    chose stays, with its numbers."""
    if not ids:
        return
    await tx.execute(_CLEAR_CONCEPTS, (list(ids),))


class _Chosen(NamedTuple):
    """What ``_choose_unpicked`` did: whether every food it tried was chosen for, how
    many got a pick, and the foods it read (the next call can leave them out)."""

    complete: bool
    found: int
    seen: frozenset[str]


async def _choose_unpicked(already: frozenset[str] = frozenset()) -> _Chosen:
    """Chooses the fallback of every plain food that has an ingredient (its own code
    counts) and no pick yet and is not in ``already``, ``SEARCH_BATCH`` foods at a time
    after the matches have committed, and tells the recipes of each piece that changed:
    a food that could not be chosen for stops the pass from finishing."""
    async with _tx("write") as tx:
        candidates = await tx.fetch(_UNPICKED_CANDIDATES)
    by_household: dict[str, list[str]] = {}
    seen = {str(row["id"]) for row in candidates}
    for row in candidates:
        if str(row["id"]) not in already:
            by_household.setdefault(str(row["household_id"]), []).append(str(row["id"]))
    complete = True
    found = 0
    for household_id, food_ids in by_household.items():
        for start in range(0, len(food_ids), SEARCH_BATCH):
            failed: list[str] = []
            changed = await _choose_again(
                household_id, food_ids[start : start + SEARCH_BATCH], failed
            )
            complete = complete and not failed
            found += len(changed)
            if changed:
                await _tell_in_pieces(household_id, changed)
    return _Chosen(complete, found, frozenset(seen))


async def _count_foods_without_numbers() -> int | None:
    """How many live foods read fewer than the four macros in every household, by the
    rule that lets ``strict-macros`` be switched on (``foods_without_numbers``): one
    read of each household's foods, no lock, in a transaction of its own. ``None``
    when it could not be read: a log line never stops the pass."""
    try:
        async with _tx("write") as tx:
            households = await tx.fetch("select id::text as id from public.households")
            store = foods_service.store_of(tx)
            return sum(
                [
                    len(await foods_service.foods_without_numbers(store, str(h["id"])))
                    for h in households
                ]
            )
    except JobLockLostError:
        raise
    except Exception as err:
        log.warning("off-sync: foods without numbers were not counted: %s", err)
        return None


async def _follow_household(
    tx: Tx, store: foods_service.FoodsStore, household_id: str, result: Followed
) -> None:
    linked = await tx.fetch(
        "select id::text as id, off_source_id from public.foods "
        "where household_id = %s and off_source_id is not null "
        "and nutrition_source = 'openfoodfacts' and archived_at is null "
        "order by id",
        (household_id,),
    )
    pairs: list[tuple[str, str, str]] = []
    for row in linked:
        digits = normalize_barcode(str(row["off_source_id"]))
        if digits is not None:
            pairs.append((str(row["id"]), digits, off_key(digits)))
    for start in range(0, len(pairs), FOLLOW_BATCH):
        batch = pairs[start : start + FOLLOW_BATCH]
        foods = await foods_service.foods_by_ids(
            store, household_id, [food_id for food_id, _, _ in batch]
        )
        found = await tx.fetch(
            "select code, product from public.off_products where code = any(%s)",
            ([code for _, _, code in batch],),
        )
        documents = {
            str(item["code"]): cast("dict[str, Any]", item["product"])
            for item in found
            if isinstance(item["product"], dict)
        }
        for food_id, digits, code in batch:
            food = foods.get(food_id)
            document = documents.get(code)
            if food is None or document is None:
                continue
            await _follow_food(store, household_id, food, digits, document, result)


async def _follow_food(
    store: foods_service.FoodsStore,
    household_id: str,
    food: foods_service.Food,
    digits: str,
    document: Mapping[str, Any],
    result: Followed,
) -> None:
    plan = _plan(food, digits, document)
    if not plan.writes:
        result.skipped += plan.skipped
        return

    async def hold() -> Mapping[str, Literal["no key update"]]:
        return {food.id: "no key update"}

    # Held from here to the commit. A person's edit that holds it first has
    # committed by the time the lock is ours, and the row read next shows it.
    await foods_service.lock_foods_until_stable(store, household_id, hold)
    current = await foods_service.get_food(store, household_id, food.id)
    if (
        current is None
        or current.archived_at
        or current.nutrition_source != "openfoodfacts"
        or current.off_source_id != food.off_source_id
    ):
        return
    plan = _plan(current, digits, document)
    copied, skipped = plan.copied, plan.skipped
    if plan.nutrients:
        await foods_service.save_food(store, replace(current, **plan.nutrients))
    if plan.quality is not None:
        written = await foods_service.set_food_quality(
            store, household_id, food.id, plan.quality
        )
        if written is None:
            # The row refused it (a stamp that is not newer): nothing was copied.
            copied -= plan.quality_copied
            skipped += plan.quality_copied
    if plan.nutrients:
        result.followed += 1
        result.changed.setdefault(household_id, []).append(food.id)
    elif copied:
        result.followed += 1
    result.copied += copied
    result.skipped += skipped


_QUALITY_FIELDS = (
    "nutriscore_grade",
    "nova_group",
    "ecoscore_grade",
    "additives",
    "allergens_tags",
    "traces_tags",
    "ingredients_analysis_tags",
    "labels_tags",
)


def _plan(food: foods_service.Food, digits: str, document: Mapping[str, Any]) -> _Plan:
    """What the product in the copy changes on ``food``. A value OFF has as empty
    (none, missing, not a number, negative, over the limit, or an empty list) is
    skipped: the household's stays, and it is counted when there is one to keep."""
    copied = 0
    skipped = 0
    nutrients: dict[str, float] = {}
    hit = food_source.food_from_off_row(document, digits)
    offered: Mapping[str, float | None] = {}
    # Numbers per 100 ml are not numbers per 100 g: a product that changed basis
    # follows none of its numbers.
    if hit is not None and foods_service.basis_of(food) == (
        hit.get("nutrition_basis") or "100g"
    ):
        offered = foods_service.catalog_nutrition_from_off(hit)
    for key in foods_service.OFF_FILL_KEYS:
        held = cast("float | None", getattr(food, key))
        number = _usable(key, offered.get(key))
        if number is None:
            if held is not None:
                skipped += 1
        elif number != held:
            nutrients[key] = number
            copied += 1
    quality = foods_service.food_quality_from_hit(
        {"quality": food_source.quality_from_off(document, food_source.now_iso())}
    )
    merged: dict[str, Any] = {}
    quality_copied = 0
    for name in _QUALITY_FIELDS:
        wanted = getattr(quality, name) if quality is not None else None
        held_value = getattr(food.off_quality, name) if food.off_quality else None
        if wanted is None or wanted == []:
            merged[name] = held_value
            if held_value is not None and held_value != []:
                skipped += 1
        else:
            merged[name] = wanted
            if wanted != held_value:
                quality_copied += 1
    copied += quality_copied
    stamped = (
        foods_service.FoodQuality(**merged, fetched_at=quality.fetched_at)
        if quality is not None and quality_copied
        else None
    )
    return _Plan(nutrients, stamped, quality_copied, copied, skipped)


def _usable(key: str, value: float | None) -> float | None:
    """A nutrient from OFF that may be copied: a finite number from zero to the
    most a food may hold. Anything else is as good as none."""
    if value is None or value != value or value < 0:
        return None
    limit = MAX_CALORIES if key == "calories" else MAX_MACRO_G
    return value if value <= limit else None


# ---------------------------------------------------------------------------
# Concepts


def concept_of(
    ingredients_tags: object, parents: Mapping[str, Sequence[str]]
) -> str | None:
    """The one concept a product's ingredients are, or None.

    ``parents`` maps each known concept to its parents in the taxonomy. A tag
    that is not a string is ignored; a string that is not a known concept makes
    the answer none, so a concept is never guessed. Otherwise it is the one tag
    that has every other tag among its ancestors (a product whose ingredients
    are ``en:oat-flakes``, ``en:oat`` and ``en:cereal`` is ``en:oat-flakes``).
    No such tag, or two of them (a cycle in the taxonomy), is none."""
    if not isinstance(ingredients_tags, list):
        return None
    tags: dict[str, None] = {}
    for tag in cast("list[object]", ingredients_tags):
        if not isinstance(tag, str):
            continue
        if tag not in parents:
            return None
        tags[tag] = None
        if len(tags) > MAX_CONCEPT_TAGS:
            return None
    found: str | None = None
    for candidate in tags:
        ancestors = _ancestors(candidate, parents)
        if all(tag == candidate or tag in ancestors for tag in tags):
            if found is not None:
                return None
            found = candidate
    return found


def _ancestors(tag: str, parents: Mapping[str, Sequence[str]]) -> set[str]:
    """Every concept above ``tag``. A concept is walked once, so a cycle in the
    taxonomy ends the walk instead of running it for ever."""
    visited: set[str] = set()
    pending = list(parents.get(tag, ()))
    while pending:
        current = pending.pop()
        if current in visited:
            continue
        visited.add(current)
        pending.extend(parents.get(current, ()))
    return visited


def parse_taxonomy(body: bytes) -> list[Concept]:
    """The usable entries of OFF's ingredients taxonomy, read as data only.

    Every value is type-checked: an entry whose value is not an object, or that
    holds a NUL or a lone surrogate, is dropped; a name or a parent that is not
    usable text is left out of its entry. A file that is not a JSON object, or
    leaves fewer than ``MIN_TAXONOMY_ENTRIES`` entries, is refused."""
    try:
        parsed = cast("object", json.loads(body))
    except json.JSONDecodeError, RecursionError, ValueError:
        raise SyncError("download", "concepts: the taxonomy is not JSON") from None
    if not isinstance(parsed, dict):
        raise SyncError("download", "concepts: the taxonomy is not a JSON object")
    concepts: list[Concept] = []
    for key, value in cast("dict[object, object]", parsed).items():
        concept = _concept(key, value)
        if concept is not None:
            concepts.append(concept)
    if len(concepts) < MIN_TAXONOMY_ENTRIES:
        raise SyncError(
            "download",
            f"concepts: the taxonomy has {len(concepts)} usable entries, "
            f"under {MIN_TAXONOMY_ENTRIES}",
        )
    return concepts


def _concept(key: object, value: object) -> Concept | None:
    if not isinstance(key, str) or not isinstance(value, dict):
        return None
    entry = cast("dict[object, object]", value)
    if _unusable(key) or not key.strip() or len(key) > MAX_TAXONOMY_TEXT:
        return None
    name = _english_name(entry.get("name"))
    raw_parents = entry.get("parents")
    parents: dict[str, None] = {}
    if isinstance(raw_parents, list):
        for parent in cast("list[object]", raw_parents):
            if not isinstance(parent, str):
                continue
            if _unusable(parent):
                return None
            if parent.strip() and len(parent) <= MAX_TAXONOMY_TEXT:
                parents[parent] = None
    if name is False:
        return None
    slug = key.split(":", 1)[1] if ":" in key else key
    folded_slug = _fold(slug.replace("-", " "))
    name_en = name or None
    folded = (_fold(name_en) if name_en else "") or folded_slug
    return Concept(key, name_en, folded, folded_slug, tuple(parents))


def _english_name(value: object) -> str | Literal[False]:
    """The trimmed English name, ``""`` when there is none worth keeping, or
    False for a name that cannot be stored (it makes its entry corrupt)."""
    if not isinstance(value, dict):
        return ""
    name = cast("dict[object, object]", value).get("en")
    if not isinstance(name, str):
        return ""
    if _unusable(name):
        return False
    name = name.strip()
    return name if len(name) <= MAX_TAXONOMY_TEXT else ""


def _unusable(text: str) -> bool:
    """Text Postgres cannot hold: a NUL, or a lone surrogate."""
    if "\x00" in text:
        return True
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return True
    return False


def _fold(text: str) -> str:
    """A name folded as a food's name is: the one key the name match compares."""
    return plural_free_food_key(text)


async def load_concepts(
    *, transport: httpx.BaseTransport | None = None
) -> dict[str, tuple[str, ...]]:
    """Download OFF's ingredients taxonomy and replace ``off_concepts`` with it in
    one transaction. Returns each concept's parents. Any failure raises a
    ``SyncError`` and leaves the table as it was."""
    _stage.set("download")
    body = await asyncio.to_thread(_fetch_taxonomy, transport)
    concepts = await asyncio.to_thread(parse_taxonomy, body)
    rows = json.dumps(
        [
            {
                "id": concept.id,
                "name_en": concept.name_en,
                "folded": concept.folded,
                "folded_slug": concept.folded_slug,
                "parents": list(concept.parents),
            }
            for concept in concepts
        ],
        ensure_ascii=True,
    )
    _stage.set("write")
    async with _tx("write", _WRITE_TIMEOUT_MS) as tx:
        await tx.execute("delete from public.off_concepts")
        await tx.execute(
            "insert into public.off_concepts "
            "(id, name_en, folded, folded_slug, parents) "
            "select r.id, r.name_en, r.folded, r.folded_slug, "
            "array(select jsonb_array_elements_text(r.parents)) "
            "from jsonb_to_recordset(%s::jsonb) "
            "as r(id text, name_en text, folded text, folded_slug text, "
            "parents jsonb)",
            (rows,),
        )
    log.info("off-sync: concepts loaded=%s", len(concepts))
    _reloaded.set(True)
    return {concept.id: concept.parents for concept in concepts}


def _fetch_taxonomy(transport: httpx.BaseTransport | None) -> bytes:
    try:
        return _read_taxonomy(transport)
    except SyncError as err:
        raise SyncError(
            err.stage, f"concepts: {err}", retry_after=err.retry_after
        ) from err
    except Exception as err:
        # A refused connection, a timeout or a broken answer stops it like an
        # HTTP error does.
        raise SyncError("download", f"concepts: {type(err).__name__}: {err}") from err


def _taxonomy_client(transport: httpx.BaseTransport | None) -> httpx.Client:
    return httpx.Client(
        transport=transport,
        timeout=HTTP_TIMEOUT,
        follow_redirects=False,
    )


def _read_taxonomy(transport: httpx.BaseTransport | None) -> bytes:
    over = f"taxonomy is over {MAX_TAXONOMY_BYTES // (1024 * 1024)} MiB"
    with _taxonomy_client(transport) as client:
        response = _open(
            client,
            TAXONOMY_URL,
            "download",
            headers={"Accept-Encoding": "identity"},
        )
        try:
            declared = response.headers.get("content-length")
            length = (
                int(declared)
                if declared and declared.isascii() and declared.isdigit()
                else None
            )
            if length is not None and length > MAX_TAXONOMY_BYTES:
                raise SyncError("download", over)
            body = bytearray()
            for chunk in response.iter_bytes(READ_CHUNK):
                body.extend(chunk)
                if len(body) > MAX_TAXONOMY_BYTES:
                    raise SyncError("download", over)
            encoded = response.headers.get("content-encoding", "identity")
        finally:
            response.close()
    if length is not None and encoded == "identity" and len(body) != length:
        raise SyncError(
            "download", f"taxonomy stream ended short: {len(body)} of {length}"
        )
    return bytes(body)


async def _stored_parents() -> dict[str, tuple[str, ...]]:
    """The taxonomy as the last successful load left it."""
    async with _tx("write", _WRITE_TIMEOUT_MS) as tx:
        found = await tx.fetch("select id, parents from public.off_concepts")
    return {
        str(row["id"]): tuple(str(parent) for parent in row["parents"]) for row in found
    }


async def _taxonomy_for_import(
    rewrite: bool, transport: httpx.BaseTransport | None
) -> dict[str, tuple[str, ...]]:
    """The taxonomy a full import works out concepts from. A taxonomy that cannot
    be loaded stops a rewrite, which would otherwise write every product without
    its concept; a weekly import goes on with the taxonomy already stored (none, if
    no load has ever finished, which leaves its changed products without a
    concept)."""
    try:
        return await load_concepts(transport=transport)
    except SyncError as err:
        log.warning("off-sync: concepts failed: %s", _scrub(err))
        if rewrite:
            raise
    return await _stored_parents()


def _gunzip_lines(
    response: httpx.Response,
    stop: threading.Event,
    stage: OffSyncStage,
    stats: _ParseStats | None = None,
) -> Iterator[bytes]:
    expected = _content_length(response, stage)
    decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
    got = 0
    buf = bytearray()
    skipping = False

    def take(data: bytes) -> Iterator[bytes]:
        nonlocal skipping
        view = data
        while view:
            if stop.is_set():
                return
            if skipping:
                nl = view.find(b"\n")
                if nl < 0:
                    return
                skipping = False
                view = view[nl + 1 :]
                continue
            nl = view.find(b"\n")
            piece = view if nl < 0 else view[:nl]
            if len(buf) + len(piece) > MAX_LINE_BYTES:
                if stats is not None:
                    stats.bad += 1
                buf.clear()
                if nl < 0:
                    skipping = True
                    return
                view = view[nl + 1 :]
                continue
            buf.extend(piece)
            if nl < 0:
                return
            line = bytes(buf)
            buf.clear()
            view = view[nl + 1 :]
            yield line

    def inflate(data: bytes) -> Iterator[bytes]:
        # A gzip file may hold several members back to back: each one ends with
        # its own trailer, and the next starts in ``unused_data``.
        nonlocal decomp
        while data:
            if decomp.eof:
                decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
            try:
                out = decomp.decompress(data)
            except zlib.error as err:
                raise SyncError("download", f"zlib.error: {err}") from err
            yield out
            data = decomp.unused_data if decomp.eof else b""

    for chunk in response.iter_raw(READ_CHUNK):
        if stop.is_set():
            return
        got += len(chunk)
        for inflated in inflate(chunk):
            yield from take(inflated)
    if stop.is_set():
        return
    if not decomp.eof:
        try:
            tail = decomp.flush()
        except zlib.error as err:
            raise SyncError("download", f"zlib.error: {err}") from err
        yield from take(tail)
    if buf and not skipping:
        yield bytes(buf)
    if not decomp.eof:
        raise SyncError("download", "gzip trailer missing or bad")
    if got != expected:
        raise SyncError("download", f"stream ended short: {got} of {expected}")


def _content_length(response: httpx.Response, stage: OffSyncStage) -> int:
    raw = response.headers.get("content-length")
    if raw is None or not raw.isascii() or not raw.isdigit():
        raise SyncError(stage, "response has no numeric Content-Length")
    return int(raw)


def _open(
    client: httpx.Client,
    url: str,
    stage: OffSyncStage,
    headers: Mapping[str, str] | None = None,
) -> httpx.Response:
    if not _user_agent:
        raise SyncError(stage, "OFF_USER_AGENT is unset")
    current = url
    hops = 0
    while True:
        parts = urlsplit(current)
        if parts.scheme != "https":
            raise SyncError(
                stage,
                f"redirect is not https: {parts.scheme}://{parts.netloc}{parts.path}",
            )
        request = client.build_request(
            "GET", current, headers={**(headers or {}), "User-Agent": _user_agent}
        )
        response = client.send(request, stream=True)
        if response.status_code in {301, 302, 303, 307, 308}:
            hops += 1
            location = response.headers.get("location")
            response.close()
            if hops > MAX_REDIRECTS or not location:
                raise SyncError(stage, "too many redirects")
            current = urljoin(current, location)
            continue
        if not 200 <= response.status_code < 300:
            status = response.status_code
            retry_after = _retry_after(response.headers.get("retry-after"))
            response.close()
            raise SyncError(stage, f"HTTP {status}", retry_after=retry_after)
        return response


def _retry_after(raw: str | None) -> float | None:
    """The wait a ``Retry-After`` names, in seconds: it is a count of them or a date.
    None when it names none, or one already over."""
    if raw is None:
        return None
    text = raw.strip()
    cap = int(MAX_RETRY_AFTER.total_seconds())
    try:
        if text.isascii() and text.isdigit():
            seconds = min(int(text), cap)
        else:
            until = parsedate_to_datetime(text)
            if until.tzinfo is None:
                until = until.replace(tzinfo=UTC)
            seconds = min((until - clock.wall()).total_seconds(), cap)
    except ValueError:
        return None
    return float(seconds) if seconds > 0 else None


def _fetch_index(transport: httpx.BaseTransport | None) -> list[_DeltaFile]:
    try:
        return _read_index(transport)
    except SyncError:
        raise
    except Exception as err:
        # A refused connection, a timeout or a broken answer stops the run like
        # an HTTP error does, so the retry wait applies.
        raise SyncError("index", f"{type(err).__name__}: {err}") from err


def _read_index(transport: httpx.BaseTransport | None) -> list[_DeltaFile]:
    with httpx.Client(
        transport=transport, timeout=HTTP_TIMEOUT, follow_redirects=False
    ) as client:
        response = _open(client, DELTA_BASE + "index.txt", "index")
        try:
            length = _content_length(response, "index")
            if length > MAX_INDEX_BYTES:
                raise SyncError("index", "delta/index.txt is over 1 MiB")
            body = response.read()
        finally:
            response.close()
    if len(body) > MAX_INDEX_BYTES:
        raise SyncError("index", "delta/index.txt is over 1 MiB")
    if len(body) != length:
        raise SyncError("index", f"stream ended short: {len(body)} of {length}")
    files: list[_DeltaFile] = []
    skipped = 0
    text = body.decode("utf-8", "replace")
    for raw_line in text.splitlines():
        parsed = _delta_line(raw_line)
        if parsed is None:
            continue
        if parsed == "skip":
            skipped += 1
            continue
        files.append(parsed)
    if skipped:
        log.warning("off-sync: skipped %s delta index lines", skipped)
    if not files:
        raise SyncError("index", "delta/index.txt is empty")
    return files


def _delta_line(raw: str) -> _DeltaFile | Literal["skip"] | None:
    text = raw.strip()
    if not text:
        return None
    match = _DELTA_NAME.match(text)
    if match is None:
        return "skip"
    start = int(match.group(1))
    end = int(match.group(2))
    if start > _BIGINT_MAX or end > _BIGINT_MAX or start >= end:
        return "skip"
    return _DeltaFile(start, end, text)


def _handoff(
    loop: asyncio.AbstractEventLoop,
    queue: asyncio.Queue[object],
    stop: threading.Event,
    item: object,
) -> bool:
    if stop.is_set():
        return False
    future = asyncio.run_coroutine_threadsafe(queue.put(item), loop)
    while True:
        if stop.is_set():
            future.cancel()
            return False
        try:
            future.result(timeout=0.2)
            return True
        except TimeoutError:
            continue
        except asyncio.CancelledError:
            return False


_INSERT: LiteralString = (
    "insert into public.off_products (code, product, last_modified_t, concept) "
    "select u.code, u.product::jsonb, u.modified, u.concept "
    "from unnest(%s::text[], %s::text[], %s::bigint[], %s::text[]) "
    "as u(code, product, modified, concept) "
    "on conflict (code) do update set "
)
_UPSERT: LiteralString = (
    _INSERT + "product = excluded.product, last_modified_t = excluded.last_modified_t, "
    "concept = excluded.concept"
)
# An ordinary run writes only what OFF changed since.
_ONLY_NEWER: LiteralString = (
    " where public.off_products.last_modified_t < excluded.last_modified_t"
)
# A rewrite writes every row, but the copy never goes back. A stored row that is newer
# than the dump's keeps its own values and its ``last_modified_t``. From the dump it
# takes only ``categories_tags``, the field this ``KEPT_VERSION`` added, and the
# concept, each when it has none. Any other field it lacks is one OFF has dropped
# since: an old ``nutrition`` would be read before the row's newer ``nutriments``.
# An older or equal row is replaced whole, and so is a stored document that is no
# object, which ``||`` would turn into a list.
_KEEPS_STORED: LiteralString = (
    "(public.off_products.last_modified_t > excluded.last_modified_t "
    "and jsonb_typeof(public.off_products.product) = 'object')"
)
_REWRITE: LiteralString = (
    f"{_INSERT}"
    f"product = case when {_KEEPS_STORED} "
    "then jsonb_strip_nulls(jsonb_build_object("
    "'categories_tags', excluded.product->'categories_tags')) "
    "|| public.off_products.product "
    "else excluded.product end, "
    f"last_modified_t = case when {_KEEPS_STORED} "
    "then public.off_products.last_modified_t "
    "else excluded.last_modified_t end, "
    f"concept = case when {_KEEPS_STORED} "
    "then coalesce(public.off_products.concept, excluded.concept) "
    "else excluded.concept end"
)


async def _upsert(rows: list[_Row], *, seen: bool, rewrite: bool = False) -> None:
    rows = _dedupe(rows)
    if not rows:
        return
    codes = [row.code for row in rows]
    products = [json.dumps(row.product, ensure_ascii=True) for row in rows]
    modified = [row.modified for row in rows]
    concepts = [row.concept for row in rows]
    query = _REWRITE if rewrite else _UPSERT + _ONLY_NEWER
    async with _tx("write", _WRITE_TIMEOUT_MS) as tx:
        await tx.execute(query, (codes, products, modified, concepts))
        if seen:
            await tx.execute(
                "insert into public.off_import_seen (code) "
                "select unnest(%s::text[]) on conflict do nothing",
                (codes,),
            )


async def _delete_unseen() -> int:
    deleted = 0
    last = ""
    while True:
        async with _tx("delete") as tx:
            found = await tx.fetch(
                "select code from public.off_products where code > %s "
                "order by code limit %s",
                (last, DELETE_BATCH),
            )
            if not found:
                return deleted
            codes = [str(row["code"]) for row in found]
            last = codes[-1]
            gone = await tx.fetch(
                "with removed as ("
                "  delete from public.off_products p "
                "  where p.code = any(%s) and not exists ("
                "    select 1 from public.off_import_seen s where s.code = p.code"
                "  ) returning 1"
                ") select count(*)::bigint as n from removed",
                (codes,),
            )
            deleted += int(gone[0]["n"])
        if len(codes) < DELETE_BATCH:
            return deleted


async def _delete_codes(codes: list[str]) -> int:
    deleted = 0
    for start in range(0, len(codes), DELETE_BATCH):
        chunk = codes[start : start + DELETE_BATCH]
        async with _tx("delete") as tx:
            gone = await tx.fetch(
                "with removed as ("
                "  delete from public.off_products where code = any(%s) returning 1"
                ") select count(*)::bigint as n from removed",
                (chunk,),
            )
            deleted += int(gone[0]["n"])
    return deleted


async def _count(
    table: Literal["public.off_products", "public.off_import_seen"],
) -> int:
    async with _tx("write", _WRITE_TIMEOUT_MS) as tx:
        if table == "public.off_products":
            found = await tx.fetch(
                "select count(*)::bigint as n from public.off_products"
            )
        else:
            found = await tx.fetch(
                "select count(*)::bigint as n from public.off_import_seen"
            )
    return int(found[0]["n"])


async def _table_size() -> int:
    """The table's size for the summary line, after the import has committed: a
    failed read is logged as 0, not a failed run."""
    try:
        async with _tx("write", _WRITE_TIMEOUT_MS) as tx:
            found = await tx.fetch(
                "select pg_total_relation_size('public.off_products')::bigint as n"
            )
    except SyncError as err:
        log.warning("off-sync: table size read failed: %s", err)
        return 0
    return int(found[0]["n"])


async def _concept_count() -> int:
    """Products with a concept, for the summary line: a failed read is logged as 0."""
    try:
        async with _tx("write", _WRITE_TIMEOUT_MS) as tx:
            found = await tx.fetch(
                "select count(*)::bigint as n from public.off_products "
                "where concept is not null"
            )
    except SyncError as err:
        log.warning("off-sync: concept count read failed: %s", err)
        return 0
    return int(found[0]["n"])


async def _execute(query: LiteralString, params: tuple[object, ...] = ()) -> None:
    async with _tx("write") as tx:
        await tx.execute(query, params)


async def _load_state() -> _State:
    async with _tx("write") as tx:
        await tx.execute(
            "insert into public.off_sync_state (id) values (1) on conflict do nothing"
        )
        found = await tx.fetch(
            "select region, ready, delta_cursor, last_full_at, last_checked_at, "
            "row_count, retry_at, kept_version, concepts_assigned_at "
            "from public.off_sync_state where id = 1"
        )
    if not found:
        return _State(None, False, None, None, None, None, None, 0)
    row = found[0]
    return _State(
        region=None if row["region"] is None else str(row["region"]),
        ready=bool(row["ready"]),
        delta_cursor=None if row["delta_cursor"] is None else int(row["delta_cursor"]),
        last_full_at=_at(row["last_full_at"]),
        last_checked_at=_at(row["last_checked_at"]),
        row_count=None if row["row_count"] is None else int(row["row_count"]),
        retry_at=_at(row["retry_at"]),
        kept_version=int(row["kept_version"]),
        concepts_assigned_at=_at(row["concepts_assigned_at"]),
    )


def _at(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value
    return None


async def _report_missing() -> None:
    try:
        async with run(SystemActor(), timeout_ms=_WRITE_TIMEOUT_MS) as tx:
            barcodes = await tx.fetch(
                "select distinct barcode from public.food_barcodes"
            )
            keys: list[str] = []
            for row in barcodes:
                normalized = normalize_barcode(str(row["barcode"]))
                if normalized is None:
                    continue
                keys.append(off_key(normalized))
            held: set[str] = set()
            if keys:
                found = await tx.fetch(
                    "select code from public.off_products where code = any(%s)",
                    (keys,),
                )
                held = {str(row["code"]) for row in found}
    except Exception as err:
        log.warning("off-sync: missing-barcode query failed: %s", err)
        return
    missing = [key for key in keys if key not in held]
    shown = missing[:MISSING_LIST_MAX]
    extra = len(missing) - len(shown)
    tail = ", ".join(shown)
    if extra > 0:
        tail = f"{tail}, +{extra} more" if tail else f"+{extra} more"
    log.info(
        "off-sync: %s of %s household barcodes in the copy; missing: %s",
        len(keys) - len(missing),
        len(keys),
        tail,
    )


async def _fail(err: SyncError) -> None:
    """Write ``last_error``, ``last_run_at`` and ``retry_at``. A lost lock refuses the
    write, which is then dropped."""
    message = _scrub(err)
    now = clock.wall()
    wait = FULL_RETRY_AFTER
    if err.retry_after is not None:
        wait = max(wait, timedelta(seconds=err.retry_after))
    try:
        async with run(SystemActor()) as tx:
            await tx.execute(
                "update public.off_sync_state set last_error = %s, last_run_at = %s, "
                "retry_at = %s where id = 1",
                (message, now, now + wait),
            )
    except JobLockLostError:
        return
    except Exception:
        log.warning("off-sync: could not record the failure", exc_info=True)
        return
    log.warning("off-sync: failed %s: %s", err.stage, message)


def _scrub(err: SyncError) -> str:
    """The failure for ``last_error``: the message (a wrapped error's own class
    and words), URLs cut to host and path, the User-Agent removed."""
    text = str(err)

    def host_path(match: re.Match[str]) -> str:
        parts = urlsplit(match.group(0))
        return f"{parts.scheme}://{parts.netloc}{parts.path}"

    text = _URL_RE.sub(host_path, text)
    if _user_agent:
        text = text.replace(_user_agent, "")
    return text[:_LAST_ERROR_CHARS]
