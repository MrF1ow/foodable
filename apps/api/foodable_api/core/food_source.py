"""Open Food Facts behind one seam: ``FoodSource`` (``apps/server/src/foods.ts``,
``food-search.ts``, ``domain/off-quality.ts``).

A barcode lookup or a name search asks the installed ``FoodSource``; the deploy's is
``OffFoodSource`` over HTTPS. Tests install one whose transport serves the canned
JSON in ``tests/fixtures/off`` (the files the TS recording serves), so no test
reaches Open Food Facts. The kitchen and nutrition domains look barcodes up too,
so the client lives in ``core``.

A hit is a ``FoodResult``: the JSON object TS's ``FoodResult`` is, the shape the
``food_cache`` rows hold. Every path degrades: a miss is ``None``, an outage raises
and the caller falls back to estimating.
"""

import asyncio
import json
import math
import os
import re
import socket
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Protocol, cast

import httpx

from foodable_api.core import clock, flags
from foodable_api.core.actor import SystemActor
from foodable_api.core.db import Tx, run
from foodable_api.core.js_date import iso_string, parse
from foodable_api.core.js_number import (
    js_json,
    math_round,
    number_to_string,
    to_js_string,
)
from foodable_api.core.js_text import (
    JS_WHITESPACE,
    js_trim,
    json_stringify,
    text_decoder_decode,
)

type FoodResult = dict[str, Any]

OFF_PRODUCT_URL = "https://world.openfoodfacts.org/api/v2/product"
OFF_SEARCH_URL = "https://world.openfoodfacts.org/cgi/search.pl"
OFF_SEARCH_PAGE_SIZE = 20
# ``AbortSignal.timeout(8000)``: one deadline over the whole request, body included.
REQUEST_TIMEOUT_S = 8.0
# Bun 1.4's ``fetch`` follows 126 redirects and fails on the 127th; httpx refuses a
# redirect once its history is longer than this, so the counts agree.
MAX_REDIRECTS = 126
SOURCE_OFF = "openfoodfacts"
OFF_TTL_MS = 7 * 24 * 60 * 60 * 1000
ONLINE_FOOD_LOOKUPS_PAUSED_MESSAGE = (
    "Online food lookups are paused; showing your saved foods."
)
USER_AGENT_MISSING = (
    "OFF_USER_AGENT is not configured — Open Food Facts requires a "
    "User-Agent like 'Foodable (you@example.com)'"
)


class FoodSource(Protocol):
    """Where products come from: a barcode's product, or a name's products."""

    async def product(self, barcode: str) -> FoodResult | None: ...

    async def search(self, query: str) -> list[FoodResult]: ...


def now_iso() -> str:
    """``new Date().toISOString()`` on the api's clock."""
    return iso_string(clock.now_ms())


# ---------------------------------------------------------------------------
# Reading an OFF product (``normalizeOFFProduct``)


def normalize_barcode(raw: str | None) -> str | None:
    """The digits of a barcode, when there are 8 to 14 of them."""
    digits = "".join(ch for ch in (raw or "") if "0" <= ch <= "9")
    return digits if 8 <= len(digits) <= 14 else None


_FLOAT_PREFIX = re.compile(
    f"[{re.escape(JS_WHITESPACE)}]*"
    r"([+-]?(?:Infinity|(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?))"
)


def _parse_float(text: str) -> float:
    """``parseFloat``: the longest leading decimal literal, NaN when none."""
    found = _FLOAT_PREFIX.match(text)
    if not found:
        return math.nan
    body = found.group(1)
    if body.endswith("Infinity"):
        return -math.inf if body.startswith("-") else math.inf
    return float(body)


def num(value: object) -> float | None:
    """An OFF nutriment as a finite number to one decimal, or ``None``."""
    if isinstance(value, str):
        n = _parse_float(value)
    elif isinstance(value, bool) or not isinstance(value, int | float):
        return None
    else:
        n = float(value)
    if not math.isfinite(n):
        return None
    return math_round(n * 10) / 10


def _text(value: object) -> str:
    """``String(value ?? "")`` (a list joins its items, an object is
    ``[object Object]``)."""
    return "" if value is None else to_js_string(value)


def normalize_nutriscore(value: object) -> str | None:
    grade = js_trim(_text(value)).lower()
    return grade if grade in ("a", "b", "c", "d", "e") else None


def normalize_nova(value: object) -> int | None:
    group = _parse_float(value) if isinstance(value, str) else value
    if isinstance(group, bool) or not isinstance(group, int | float):
        return None
    return int(group) if group in (1, 2, 3, 4) else None


def normalize_ecoscore(value: object, alt: object = None) -> str | None:
    if value is not None and js_trim(_text(value)) != "":
        raw = value
    elif alt is not None and js_trim(_text(alt)) != "":
        raw = alt
    else:
        return None
    grade = js_trim(_text(raw)).lower()
    if grade == "a+":
        grade = "a-plus"
    return grade if grade in ("a-plus", "a", "b", "c", "d", "e", "f") else None


def _tag_array(value: object) -> list[str] | None:
    if not isinstance(value, list):
        return None
    out: list[str] = []
    for item in value:  # pyright: ignore[reportUnknownVariableType]
        if not isinstance(item, str):
            continue
        tag = js_trim(item).lower()
        if tag and tag not in out:
            out.append(tag)
    return out


def quality_from_off(product: Mapping[str, Any], fetched_at: str) -> dict[str, Any]:
    return {
        "nutriscore_grade": normalize_nutriscore(product.get("nutriscore_grade")),
        "nova_group": normalize_nova(product.get("nova_group")),
        "ecoscore_grade": normalize_ecoscore(
            product.get("ecoscore_grade"), product.get("environmental_score_grade")
        ),
        "additives_tags": _tag_array(product.get("additives_tags")),
        "allergens_tags": _tag_array(product.get("allergens_tags")),
        "traces_tags": _tag_array(product.get("traces_tags")),
        "ingredients_analysis_tags": _tag_array(
            product.get("ingredients_analysis_tags")
        ),
        "labels_tags": _tag_array(product.get("labels_tags")),
        "fetched_at": fetched_at,
    }


def nutrient_levels(raw: object) -> dict[str, str] | None:
    if not isinstance(raw, dict):
        return None
    out: dict[str, str] = {}
    for key, value in raw.items():  # pyright: ignore[reportUnknownVariableType]
        if isinstance(value, str) and js_trim(value).lower() in (
            "low",
            "moderate",
            "high",
        ):
            out[str(key)] = js_trim(value).lower()  # pyright: ignore[reportUnknownArgumentType]
    return out or None


def _serving_volume_ml(product: Mapping[str, Any]) -> float | None:
    if js_trim(_text(product.get("serving_quantity_unit"))).lower() != "ml":
        return None
    ml = num(product.get("serving_quantity"))
    return ml if ml is not None and ml > 0 else None


ETHANOL_DENSITY_G_PER_ML = 0.789


def _alcohol_grams(
    product: Mapping[str, Any], n: Mapping[str, Any], has_serving: bool
) -> float | None:
    if not has_serving:
        return None
    unit = n.get("alcohol_unit")
    if not isinstance(unit, str) or js_trim(unit).lower() != "% vol":
        return None
    raw = n.get("alcohol_serving")
    if raw is None:
        raw = n.get("alcohol_100g")
    if raw is None:
        raw = n.get("alcohol")
    abv = num(raw)
    if abv is None or abv < 0 or abv > 100:
        return None
    ml = _serving_volume_ml(product)
    if ml is None:
        return None
    grams = math_round(ml * (abv / 100) * ETHANOL_DENSITY_G_PER_ML * 100) / 100
    return num(grams)


def _basis(product: Mapping[str, Any]) -> str:
    per = js_trim(_text(product.get("nutrition_data_per"))).lower()
    if per in ("100ml", "100g"):
        return per
    return "100ml" if _serving_volume_ml(product) is not None else "100g"


def normalize_off_product(
    product: Mapping[str, Any], barcode: str, fetched_at: str
) -> FoodResult:
    n_raw = product.get("nutriments")
    n: Mapping[str, Any] = (
        cast("Mapping[str, Any]", n_raw) if isinstance(n_raw, dict) else {}
    )
    serving_size = product.get("serving_size")
    has_serving = _js_truthy(serving_size) and n.get("energy-kcal_serving") is not None

    def pick(serving_key: str, hundred_key: str) -> float | None:
        return num(n.get(serving_key) if has_serving else n.get(hundred_key))

    name = product.get("product_name")
    brands = product.get("brands")
    brand = js_trim(brands.split(",")[0]) if isinstance(brands, str) else ""
    unit = product.get("serving_quantity_unit")
    return {
        "name": (js_trim(name) if isinstance(name, str) else "")
        or f"Product {barcode}",
        "brand": brand or None,
        "serving": js_trim(_text(serving_size)) if has_serving else "100 g",
        "serving_size": (js_trim(serving_size) if isinstance(serving_size, str) else "")
        or None,
        "serving_quantity": num(product.get("serving_quantity")),
        "serving_quantity_unit": _text(unit) if _js_truthy(unit) else None,
        "calories": pick("energy-kcal_serving", "energy-kcal_100g"),
        "protein_g": pick("proteins_serving", "proteins_100g"),
        "carbs_g": pick("carbohydrates_serving", "carbohydrates_100g"),
        "fat_g": pick("fat_serving", "fat_100g"),
        "fiber_g": pick("fiber_serving", "fiber_100g"),
        "sugar_g": pick("sugars_serving", "sugars_100g"),
        "saturated_fat_g": pick("saturated-fat_serving", "saturated-fat_100g"),
        "per_100": {
            "calories": num(n.get("energy-kcal_100g")),
            "protein_g": num(n.get("proteins_100g")),
            "carbs_g": num(n.get("carbohydrates_100g")),
            "fat_g": num(n.get("fat_100g")),
            "fiber_g": num(n.get("fiber_100g")),
            "sugar_g": num(n.get("sugars_100g")),
            "saturated_fat_g": num(n.get("saturated-fat_100g")),
            "alcohol_g": None,
        },
        "nutrition_basis": _basis(product),
        "nutrient_levels": nutrient_levels(product.get("nutrient_levels")),
        "alcohol_g": _alcohol_grams(product, n, has_serving),
        "nutriscore_grade": normalize_nutriscore(product.get("nutriscore_grade")),
        "nova_group": normalize_nova(product.get("nova_group")),
        "quality": quality_from_off(product, fetched_at),
        "source": f"off:{barcode}",
        "source_name": SOURCE_OFF,
        "barcode": barcode,
        **(
            {"allergens_tags": product["allergens_tags"]}
            if "allergens_tags" in product
            else {}
        ),
    }


def usable_food(food: FoodResult) -> FoodResult | None:
    """A stub product with none of the four core macros is a miss."""
    if all(food.get(k) is None for k in ("calories", "protein_g", "carbs_g", "fat_g")):
        return None
    return food


class OffLookupError(RuntimeError):
    """An Open Food Facts lookup failed: unreachable, a non-2xx answer, or a body
    that is not JSON. The web shows the lookup as failed; a route answers it as
    ``lookup_failed``."""


class OffUnreachableError(OffLookupError):
    """Open Food Facts could not be reached, in the words Bun's ``fetch`` uses."""


class OffStatusError(OffLookupError):
    """Open Food Facts answered with a status that is not 2xx (nor a product's 404)."""


FETCH_TIMED_OUT = "The operation timed out."
FETCH_TOO_MANY_REDIRECTS = (
    "TooManyRedirects: The response redirected too many times. For more "
    "information, pass `verbose: true` in the second argument to fetch()"
)
FETCH_REFUSED = (
    "ECONNREFUSED: Unable to connect. Is the computer able to access the url?"
)
FETCH_RESET = (
    "ECONNRESET: The socket connection was closed unexpectedly. For more "
    "information, pass `verbose: true` in the second argument to fetch()"
)


def _causes(error: BaseException) -> list[BaseException]:
    seen: list[BaseException] = []
    at: BaseException | None = error
    while at is not None and at not in seen:
        seen.append(at)
        at = at.__cause__ or at.__context__
    return seen


def fetch_failure_message(error: httpx.TransportError, host: str) -> str:
    """What Bun's ``fetch`` (with ``AbortSignal.timeout``) says for the failure httpx
    raised: TS shows that text and buckets it, so the api says the same."""
    if isinstance(error, httpx.TimeoutException):
        return FETCH_TIMED_OUT
    causes = _causes(error)
    if isinstance(error, httpx.ConnectError):
        if any(isinstance(c, socket.gaierror) for c in causes):
            return f"getaddrinfo ENOTFOUND {host}"
        if any(isinstance(c, ConnectionRefusedError) for c in causes):
            return FETCH_REFUSED
    if isinstance(
        error, httpx.RemoteProtocolError | httpx.ReadError | httpx.WriteError
    ):
        return FETCH_RESET
    return str(error) or type(error).__name__


def decoding_failure_message(error: httpx.DecodingError) -> str:
    """What Bun's ``fetch`` says for a body it cannot decompress. httpx asks only for
    gzip and deflate, so a broken body is Bun's ``ZlibError``."""
    url = str(error.request.url)
    return (
        f'ZlibError fetching "{url}". For more information, pass `verbose: true` '
        "in the second argument to fetch()"
    )


# JavaScriptCore's JSON.parse, as Bun's ``res.json()`` reports a body that is not JSON
# (TS shows the message and buckets it). The first token decides most of it.
_JSON_SPACE = " \t\n\r"
_JSON_PUNCTUATION = frozenset("}],:.()=;")
_JSON_LITERALS = ("true", "false", "null")
_IDENTIFIER_START = re.compile(r"[A-Za-z_$]")
_IDENTIFIER = re.compile(r"[A-Za-z0-9_$]*")
_JSON_PARSE_ERROR = "JSON Parse error: "


class OffBodyError(OffLookupError):
    """A 200 from Open Food Facts whose body is not JSON, in Bun's words."""


def _refuse_constant(name: str) -> Any:
    # Python reads NaN and Infinity; JSON.parse does not.
    raise ValueError(name)


def _first_token_error(text: str) -> str | None:
    """Bun's message when the first token of ``text`` cannot start a JSON value, or
    ``None`` when it can."""
    at = 0
    while at < len(text) and text[at] in _JSON_SPACE:
        at += 1
    if at == len(text):
        return "Unexpected EOF"
    c = text[at]
    if c in _JSON_PUNCTUATION:
        return f"Unexpected token '{c}'"
    if c == "'":
        return "Single quotes (') are not allowed in JSON"
    if c == "-":
        follows = text[at + 1 : at + 2]
        return None if follows.isascii() and follows.isdigit() else "Invalid number"
    if c in '{["' or (c.isascii() and c.isdigit()):
        return None
    if _IDENTIFIER_START.match(c):
        if any(text.startswith(word, at) for word in _JSON_LITERALS):
            return None
        word = cast("re.Match[str]", _IDENTIFIER.match(text, at)).group(0)
        return f'Unexpected identifier "{word}"'
    # One UTF-16 code unit: an astral character shows its high surrogate.
    unit = c if ord(c) < 0x10000 else chr(0xD800 + ((ord(c) - 0x10000) >> 10))
    return f"Unrecognized token '{unit}'"


def read_json_body(content: bytes) -> Any:
    """``await res.json()`` in Bun: ``TextDecoder`` (a bad byte is U+FFFD, one
    leading BOM is dropped), then ``JSON.parse``, failing in its words. Past the first token only a
    whole value with more after it is worded exactly; any other break deep in a
    document says ``Unable to parse JSON string`` (JavaScriptCore names the
    construct)."""
    if not content:
        raise OffBodyError("Unexpected end of JSON input")
    text = text_decoder_decode(content)
    if (first := _first_token_error(text)) is not None:
        raise OffBodyError(_JSON_PARSE_ERROR + first)
    try:
        return json.loads(text, parse_constant=_refuse_constant)
    except ValueError as error:
        raise OffBodyError(_JSON_PARSE_ERROR + "Unable to parse JSON string") from error
    except RecursionError as error:
        # JavaScriptCore parses a far deeper document than Python can. Only a broken
        # or hostile answer nests this deep; it is a failed lookup, never a 500.
        raise OffBodyError(_JSON_PARSE_ERROR + "Unable to parse JSON string") from error


def _js_truthy(value: object) -> bool:
    """JavaScript truthiness of a JSON value: every list and object is truthy."""
    if isinstance(value, list | dict):
        return True
    return bool(value)


def _is_js_zero(value: object) -> bool:
    """``value === 0`` for a JSON value (``false`` is not ``0``)."""
    return isinstance(value, int | float) and not isinstance(value, bool) and value == 0


class OffFoodSource:
    """Open Food Facts over HTTP. ``transport`` is httpx's: the fixtures' in tests.
    ``deadline_s`` bounds each request from connect to the last body byte, as
    ``AbortSignal.timeout`` does (tests shorten it)."""

    def __init__(
        self,
        user_agent: str | None,
        transport: httpx.AsyncBaseTransport | None = None,
        *,
        deadline_s: float = REQUEST_TIMEOUT_S,
    ) -> None:
        self.user_agent = user_agent
        self.transport = transport
        self.deadline_s = deadline_s

    def _headers(self) -> dict[str, str]:
        if not self.user_agent:
            raise OffLookupError(USER_AGENT_MISSING)
        return {"User-Agent": self.user_agent, "Accept": "application/json"}

    async def _get(self, url: str, params: Mapping[str, str] | None = None) -> Any:
        headers = self._headers()
        async with httpx.AsyncClient(
            transport=self.transport,
            timeout=self.deadline_s,
            follow_redirects=True,
            max_redirects=MAX_REDIRECTS,
        ) as client:
            try:
                # ``get`` reads the whole body, so the deadline covers it too.
                async with asyncio.timeout(self.deadline_s):
                    res = await client.get(url, params=params, headers=headers)
            except TimeoutError as error:
                raise OffUnreachableError(FETCH_TIMED_OUT) from error
            except httpx.TooManyRedirects as error:
                raise OffUnreachableError(FETCH_TOO_MANY_REDIRECTS) from error
            except httpx.TransportError as error:
                raise OffUnreachableError(
                    fetch_failure_message(error, httpx.URL(url).host)
                ) from error
            except httpx.DecodingError as error:
                # A body whose gzip or deflate encoding is broken.
                raise OffUnreachableError(decoding_failure_message(error)) from error
        return res

    async def product(self, barcode: str) -> FoodResult | None:
        res = await self._get(f"{OFF_PRODUCT_URL}/{barcode}.json")
        if res.status_code == 404:
            return None
        if not res.is_success:
            raise OffStatusError(f"Open Food Facts request failed: {res.status_code}")
        body: object = read_json_body(res.content)
        if not isinstance(body, dict):
            return None
        fields = cast("Mapping[str, object]", body)
        product = fields.get("product")
        if _is_js_zero(fields.get("status")) or not _js_truthy(product):
            return None
        if not isinstance(product, dict):
            # TS reads a list, string or number as an object with none of the
            # fields, so it has no macros: a miss.
            return None
        return usable_food(
            normalize_off_product(
                cast("Mapping[str, Any]", product), barcode, now_iso()
            )
        )

    async def search(self, query: str) -> list[FoodResult]:
        res = await self._get(
            OFF_SEARCH_URL,
            {
                "search_terms": query,
                "search_simple": "1",
                "action": "process",
                "json": "1",
                "page_size": str(OFF_SEARCH_PAGE_SIZE),
                "page": "1",
            },
        )
        if not res.is_success:
            raise OffStatusError(f"Open Food Facts request failed: {res.status_code}")
        body = read_json_body(res.content)
        products = body.get("products") if isinstance(body, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        hits: list[FoodResult] = []
        for product in products if isinstance(products, list) else []:  # pyright: ignore[reportUnknownVariableType]
            if not isinstance(product, dict):
                continue
            row = cast("Mapping[str, Any]", product)
            raw = row.get("code")
            if raw is None:
                raw = row.get("_id")
            if isinstance(raw, bool) or not isinstance(raw, str | int | float):
                continue
            barcode = normalize_barcode(_text(raw))
            if not barcode:
                continue
            food = usable_food(normalize_off_product(product, barcode, now_iso()))  # pyright: ignore[reportUnknownArgumentType]
            if food:
                hits.append(food)
        return hits


_installed: FoodSource | None = None
_user_agent: str | None = None


def configure(user_agent: str | None) -> None:
    """The deploy's User-Agent for the default source (``create_app``)."""
    global _user_agent
    _user_agent = user_agent


def install(source: FoodSource | None) -> None:
    """Replaces the source (tests install the fixtures'); ``None`` restores HTTP."""
    global _installed
    _installed = source


# ---------------------------------------------------------------------------
# Canned answers: the tests' and a parity recording's (no network)

OFF_HOST = "world.openfoodfacts.org"
_CANNED_PRODUCT = re.compile(r"/api/v2/product/([0-9]+)\.json\Z")
# A parity recording names the folder of canned JSON its api reads Open Food Facts
# from (apps/api/tests/fixtures/off), so the api it runs reaches no network.
PARITY_OFF_DIR_ENV = "FOODABLE_PARITY_OFF_DIR"


class NetworkOffError(httpx.ConnectError):
    """A request to any host but the canned Open Food Facts, or with no canned
    answer: refused the way an unreachable host is."""


def canned_transport(
    off_dir: Path, seen: Callable[[httpx.Request], None] | None = None
) -> httpx.MockTransport:
    """Open Food Facts from ``off_dir``: ``product-<barcode>.json`` when there is
    one, else OFF's "product not found"; ``/cgi/search.pl`` answers
    ``search.json``. ``seen`` is told of every request."""

    def answer(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen(request)
        url = request.url
        if url.host != OFF_HOST:
            raise NetworkOffError(f"network is off ({url.host})", request=request)
        product = _CANNED_PRODUCT.search(url.path)
        if product:
            path = off_dir / f"product-{product.group(1)}.json"
            if path.is_file():
                return httpx.Response(200, json=json.loads(path.read_text("utf-8")))
            return httpx.Response(
                200, json={"status": 0, "status_verbose": "product not found"}
            )
        if url.path == "/cgi/search.pl":
            body = json.loads((off_dir / "search.json").read_text("utf-8"))
            return httpx.Response(200, json=body)
        raise NetworkOffError(f"no canned answer for {url.path}", request=request)

    return httpx.MockTransport(answer)


def install_parity_source(
    user_agent: str | None, env: Mapping[str, str] | None = None
) -> None:
    """A parity run whose recording names its canned folder reads Open Food Facts
    from it, as the recording's web does (``tests/parity/network.ts``)."""
    folder = (os.environ if env is None else env).get(PARITY_OFF_DIR_ENV)
    if folder:
        install(OffFoodSource(user_agent, transport=canned_transport(Path(folder))))


def current() -> FoodSource:
    return _installed if _installed is not None else OffFoodSource(_user_agent)


# ---------------------------------------------------------------------------
# The cache (best effort: a failure is a miss)


def _hydrate(payload: Mapping[str, Any]) -> FoodResult:
    food = dict(payload)
    for key in ("fiber_g", "sugar_g", "alcohol_g", "nutriscore_grade", "nova_group"):
        food[key] = food.get(key)
    return food


def has_per_100(food: Mapping[str, Any]) -> bool:
    return "per_100" in food


def _age_ms(fetched_at: object) -> float:
    return clock.now_ms() - parse(str(fetched_at))


async def _select_cache_row(tx: Tx, source: str, source_id: str) -> Any:
    return await tx.maybe_one(
        "select payload, fetched_at from public.food_cache "
        "where source = %s and source_id = %s",
        (source, source_id),
        "load food cache row",
    )


async def get_cached_food(
    source: str, source_id: str, ttl_ms: int, *, allow_legacy: bool = False
) -> FoodResult | None:
    try:
        async with run(SystemActor()) as tx:
            row = await _select_cache_row(tx, source, source_id)
        if row is None:
            return None
        if _age_ms(row["fetched_at"]) > ttl_ms:
            return None
        food = _hydrate(row["payload"])
        if source == SOURCE_OFF and not allow_legacy and not has_per_100(food):
            return None
        return food
    except Exception:
        return None


async def put_cached_food(source: str, source_id: str, payload: FoodResult) -> None:
    try:
        async with run(SystemActor()) as tx:
            await tx.execute(
                "insert into public.food_cache (source, source_id, payload, "
                "fetched_at) values (%s, %s, %s::jsonb, %s) on conflict (source, "
                "source_id) do update set payload = excluded.payload, "
                "fetched_at = excluded.fetched_at",
                (source, source_id, json_stringify(js_json(payload)), now_iso()),
            )
    except Exception:
        return


async def search_cached_foods_by_name(query: str) -> list[FoodResult]:
    needle = js_trim(query).lower()
    if not needle:
        return []
    try:
        async with run(SystemActor()) as tx:
            rows = await tx.rows(
                "select payload, fetched_at from public.food_cache where source = %s",
                (SOURCE_OFF,),
            )
    except Exception:
        return []
    hits: list[FoodResult] = []
    for row in rows:
        if _age_ms(row["fetched_at"]) > OFF_TTL_MS:
            continue
        food = _hydrate(row["payload"])
        hay = f"{food.get('name')} {food.get('brand') or ''}".lower()
        if needle in hay:
            hits.append(food)
    return hits


def _barcode_cache_servable(cached: FoodResult | None) -> bool:
    return cached is not None and "quality" in cached and "nutrient_levels" in cached


async def lookups_online(household_id: str | None) -> bool:
    return await flags.is_enabled("off-lookups", household_id)


class Notice:
    """Where a lookup says the online lookups are paused."""

    def __init__(self) -> None:
        self.message: str | None = None


async def lookup_barcode(
    barcode: str, household_id: str | None, notice: Notice | None = None
) -> FoodResult | None:
    """Cache first. ``None`` when the product is unknown; raises only when Open Food
    Facts is unreachable and nothing is cached."""
    online = await lookups_online(household_id)
    cached = await get_cached_food(SOURCE_OFF, barcode, OFF_TTL_MS, allow_legacy=True)
    if not online:
        if notice is not None:
            notice.message = ONLINE_FOOD_LOOKUPS_PAUSED_MESSAGE
        return cached
    if _barcode_cache_servable(cached) and cached is not None and has_per_100(cached):
        return cached
    try:
        food = await current().product(barcode)
    except Exception:
        if cached is not None:
            return cached
        raise
    if food is not None:
        await put_cached_food(SOURCE_OFF, barcode, food)
    if food is None and cached is not None:
        if "nutrient_levels" in cached and has_per_100(cached):
            return cached
        stamped = {
            **cached,
            "nutrient_levels": cached.get("nutrient_levels"),
            "per_100": cached.get("per_100"),
        }
        await put_cached_food(SOURCE_OFF, barcode, stamped)
        return stamped
    return food if food is not None else cached


def _rank_household_first(
    hits: list[FoodResult], query: str, names: list[str]
) -> list[FoodResult]:
    needle = js_trim(query).lower()
    matching = [n for n in names if needle in js_trim(n).lower()]
    if not matching:
        return hits

    def household_hit(food: FoodResult) -> bool:
        hay = f"{food.get('name')} {food.get('brand') or ''}".lower()
        food_name = str(food.get("name")).lower()
        for name in matching:
            n = js_trim(name).lower()
            if n and (n in hay or food_name in n):
                return True
        return False

    boosted = [h for h in hits if household_hit(h)]
    return boosted + [h for h in hits if not household_hit(h)]


def _by_source(hits: list[FoodResult]) -> list[FoodResult]:
    seen: dict[str, FoodResult] = {}
    for hit in hits:
        seen.setdefault(str(hit.get("source")), hit)
    return list(seen.values())


async def search_foods_by_name(
    query: str,
    household_names: list[str],
    household_id: str | None,
    notice: Notice | None = None,
) -> list[FoodResult]:
    """Cached hits and Open Food Facts', household names first."""
    trimmed = js_trim(query)
    if not trimmed:
        return []
    cache_hits = await search_cached_foods_by_name(trimmed)
    if not await lookups_online(household_id):
        if notice is not None:
            notice.message = ONLINE_FOOD_LOOKUPS_PAUSED_MESSAGE
        return _rank_household_first(_by_source(cache_hits), trimmed, household_names)
    off_hits = await current().search(trimmed)
    for hit in off_hits:
        await put_cached_food(SOURCE_OFF, str(hit["barcode"]), hit)
    return _rank_household_first(
        _by_source([*cache_hits, *off_hits]), trimmed, household_names
    )


# ---------------------------------------------------------------------------
# Formatting


def _macro(value: float | None, unit: str) -> str:
    return "n/a" if value is None else f"{number_to_string(float(value))} {unit}"


_NOVA_LABELS = {
    1: "unprocessed/minimally processed",
    2: "processed culinary ingredient",
    3: "processed",
    4: "ultra-processed",
}


def format_food_result(food: Mapping[str, Any], alcohol_line: str | None = None) -> str:
    """A lookup for the model; ``alcohol_line`` is the formatted alcohol when the
    person tracks it."""
    title = f"{food['name']} ({food['brand']})" if food.get("brand") else food["name"]
    lines = [
        title,
        f"Serving: {food.get('serving') or 'n/a'}",
        f"Calories: {_macro(food.get('calories'), 'kcal')} · Protein: "
        f"{_macro(food.get('protein_g'), 'g')} · Carbs: "
        f"{_macro(food.get('carbs_g'), 'g')} · Fat: {_macro(food.get('fat_g'), 'g')}",
        f"Fiber: {_macro(food.get('fiber_g'), 'g')} · Sugar (total): "
        f"{_macro(food.get('sugar_g'), 'g')}",
    ]
    scores: list[str] = []
    if food.get("nutriscore_grade"):
        scores.append(f"Nutri-Score: {str(food['nutriscore_grade']).upper()}")
    if food.get("nova_group"):
        group = int(food["nova_group"])
        scores.append(f"NOVA: {group} ({_NOVA_LABELS[group]})")
    if scores:
        lines.append(" · ".join(scores))
    if alcohol_line is not None and food.get("alcohol_g") is not None:
        lines.append(f"Alcohol: {alcohol_line}")
    unknown = [
        k
        for k, v in (("fiber", food.get("fiber_g")), ("sugar", food.get("sugar_g")))
        if v is None
    ]
    if unknown:
        lines.append(
            f"(Open Food Facts has no {' or '.join(unknown)} figure for this product "
            "— that is missing data, not a zero. Estimate from the ingredients or a "
            "web search and still pass the value to log_meal.)"
        )
    lines.append(f"Source: Open Food Facts (barcode {food['barcode']})")
    return "\n".join(lines)
