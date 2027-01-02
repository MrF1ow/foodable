"""The api's sign-in, OAuth and viewer routes, all at the root.

OAuth (``/register``, ``/authorize``, ``/token``) answers exactly as the Bun server
does: the same JSON bodies, statuses and checks, because agents parse them. The
sign-in routes follow the form-post contract: a browser form post answers 303,
to ``/login?ls=<id>&error=<code>`` on failure and to the return path or the OAuth
redirect on success; a JSON caller gets problem+json. ``/authorize`` no longer renders
a page: it stores the login session and sends the browser to the web's
``/login?ls=<id>``, which reads ``GET /auth/login-sessions/{id}`` and posts its form
to ``/approve``.

Limited per IP, one shared sign-in bucket of 30 a minute (TS limits its OAuth paths
the same way): ``POST /register``, ``GET /authorize``, ``POST /token``,
``POST /approve``, ``POST /auth/login`` and ``POST /auth/signup``; and in a
page-view bucket of its own, 60 a minute, ``POST /auth/login-sessions`` (the web asks
for one each time it draws the sign-in page for a signed-out visitor, so page views
never spend sign-in attempts; the limit keeps one address from flooding the
site-session cap in ``login_sessions`` and evicting a member's pending sign-in).
Not limited: ``GET /auth/login-sessions/{session_id}`` (one indexed read for the
login page), ``POST /auth/logout`` (TS's ``/logout`` is not limited either) and the
discovery documents.
"""

import json
import logging
import secrets
from collections.abc import Mapping
from typing import Any, Literal
from urllib.parse import parse_qsl, urlencode

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from foodable_api.core import ids, whatwg_url
from foodable_api.core.auth import accounts, oauth
from foodable_api.core.auth.discovery import DISCOVERY_DOCUMENTS
from foodable_api.core.auth.login_sessions import (
    LoginSession,
    get_login_session,
    put_login_session,
    put_site_login_session,
    take_login_session,
)
from foodable_api.core.auth.site_sessions import (
    SESSION_COOKIE,
    clear_session_cookie,
    create_session,
    revoke_all_sessions,
    revoke_session,
    session_cookie,
)
from foodable_api.core.auth.viewer import (
    Viewer,
    household_of,
    leftover_cookie_headers,
    viewer,
)
from foodable_api.core.client_ip import client_ip, rate_limit_key_for_ip
from foodable_api.core.config import Settings
from foodable_api.core.errors import ApiError, Code, problem_response, problem_responses
from foodable_api.core.flags import viewer_flags
from foodable_api.core.js_text import has_lone_surrogate, js_trim
from foodable_api.core.origin import base_url, is_https
from foodable_api.core.rate_limit import RateLimiter, RateLimitResult
from foodable_api.core.safe_paths import safe_return_path

logger = logging.getLogger("foodable.auth")

router = APIRouter()
DEFAULT_LIMITER = RateLimiter()
LOGIN_PAGE = "/login"


def _settings(request: Request) -> Settings:
    return request.app.state.settings


def _limiter(request: Request) -> RateLimiter:
    found = getattr(request.app.state, "rate_limiter", None)
    return found if isinstance(found, RateLimiter) else DEFAULT_LIMITER


def _ip_key(request: Request) -> str:
    return rate_limit_key_for_ip(
        client_ip(request, _settings(request).client_ip_config())
    )


async def _auth_limit(request: Request) -> RateLimitResult:
    return await _limiter(request).check_auth(_ip_key(request))


def _limit_headers(result: RateLimitResult) -> dict[str, str]:
    headers = {
        "X-RateLimit-Limit": str(result.limit),
        "X-RateLimit-Remaining": str(result.remaining),
    }
    if not result.allowed:
        headers["Retry-After"] = str(result.retry_after_seconds or 60)
    return headers


def _oauth_rate_limited(result: RateLimitResult) -> JSONResponse:
    return JSONResponse(
        {
            "error": "rate_limited",
            "error_description": (
                f"Rate limit exceeded ({result.limit} requests per minute). "
                f"Retry after {result.retry_after_seconds}s."
            ),
        },
        status_code=429,
        headers=_limit_headers(result),
    )


class _JsJSONResponse(JSONResponse):
    """JSON as ``JSON.stringify`` writes it: a lone surrogate (which a JSON request
    body can carry and ``/register`` echoes) is escaped, not a UTF-8 encode error."""

    def render(self, content: Any) -> bytes:
        text = json.dumps(
            content, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        )
        return "".join(
            f"\\u{ord(char):04x}" if has_lone_surrogate(char) else char for char in text
        ).encode("utf-8")


def _json(body: Mapping[str, Any], status: int, limit: RateLimitResult) -> JSONResponse:
    return _JsJSONResponse(
        dict(body), status_code=status, headers=_limit_headers(limit)
    )


def _media_type(request: Request) -> str:
    """The content type without parameters or case, as Hono reads it."""
    return js_trim(request.headers.get("content-type", "").split(";")[0]).lower()


def _is_json(request: Request) -> bool:
    return _media_type(request) == "application/json"


async def _fields(request: Request) -> dict[str, str]:
    """A form post's text fields, or a JSON body's string members."""
    if _is_json(request):
        try:
            body = json.loads(await request.body() or b"null")
        except ValueError, RecursionError:  # RecursionError: nested past the C stack
            return {}
        if not isinstance(body, dict):
            return {}
        items: dict[str, Any] = body  # pyright: ignore[reportUnknownVariableType]
        return {k: v for k, v in items.items() if isinstance(v, str)}
    return await _form_fields(request)


async def _form_fields(request: Request) -> dict[str, str]:
    """A form post's text fields; anything else, JSON included, has none (Hono's
    ``parseBody``, as TS reads ``/token``)."""
    return (await _read_form(request))[0]


async def _read_form(request: Request) -> tuple[dict[str, str], frozenset[str]]:
    """A form post's text fields, and the names whose value is a file part.

    As Hono's ``parseBody``: the media type is matched without case or parameters,
    and the last value of a repeated name wins."""
    kind = _media_type(request)
    if kind == "application/x-www-form-urlencoded":
        text = (await request.body()).decode("utf-8", "replace")
        return dict(parse_qsl(text, keep_blank_values=True)), frozenset()
    if kind == "multipart/form-data":
        form = await request.form()
        try:
            last = dict(form.multi_items())
        finally:
            await form.close()
        texts = {k: v for k, v in last.items() if isinstance(v, str)}
        return texts, frozenset(k for k in last if k not in texts)
    return {}, frozenset()


# --- discovery


def _discovery_route(path: str) -> None:
    document = DISCOVERY_DOCUMENTS[path]

    async def serve(request: Request) -> JSONResponse:
        return JSONResponse(document(base_url(request, _settings(request))))

    router.add_api_route(
        path,
        serve,
        # HEAD as Hono answers it: the GET's status and headers, no body.
        methods=["GET", "HEAD"],
        include_in_schema=False,
        name=f"discovery:{path}",
    )


for _path in DISCOVERY_DOCUMENTS:
    _discovery_route(_path)


# --- OAuth: registration, authorization, token


def _log_rejected_redirect(route: str, uris: Any, name: Any) -> None:
    listed: list[Any] = uris if isinstance(uris, list) else [uris]  # pyright: ignore[reportUnknownVariableType]
    shown = [u[:300] if isinstance(u, str) else u for u in listed[:5]]
    client = name[:100] if isinstance(name, str) else None
    logger.warning(
        "[auth] %s: redirect_uri rejected %s client_name=%s",
        route,
        json.dumps(shown),
        json.dumps(client),
    )


@router.post("/register", include_in_schema=False)
async def register_client(request: Request) -> JSONResponse:
    limit = await _auth_limit(request)
    if not limit.allowed:
        return _oauth_rate_limited(limit)
    settings = _settings(request)
    try:
        body = json.loads(await request.body())
    except ValueError, RecursionError:  # RecursionError: nested past the C stack
        return _json({"error": "invalid_client_metadata"}, 400, limit)
    if body is None:
        # TS reads a member of null and answers 500; a 400 says the same more truly.
        return _json({"error": "invalid_client_metadata"}, 400, limit)
    # Any other JSON that is not an object has no redirect_uris, as in TS.
    meta: dict[str, Any] = body if isinstance(body, dict) else {}  # pyright: ignore[reportUnknownVariableType]
    extra = oauth.extra_redirect_uris(settings.allowed_redirect_uris)
    raw_uris = meta.get("redirect_uris")
    listed: list[Any] | None = (
        list(raw_uris)  # pyright: ignore[reportUnknownArgumentType]
        if isinstance(raw_uris, list)
        else None
    )

    if listed is not None and not oauth.is_storable_client_metadata(listed):
        return _json({"error": "invalid_client_metadata"}, 400, limit)

    def allowed(uri: Any) -> bool:
        return isinstance(uri, str) and oauth.is_allowed_redirect_uri(uri, extra)

    if not listed or not all(allowed(u) for u in listed):
        rejected: list[Any] = (
            [u for u in listed if not allowed(u)] if listed is not None else [raw_uris]
        )
        _log_rejected_redirect("register", rejected, meta.get("client_name"))
        return _json({"error": "invalid_redirect_uri"}, 400, limit)
    redirect_uris = [str(u) for u in listed]
    name = meta.get("client_name")
    registered = await oauth.register_client(
        name if isinstance(name, str) else None, redirect_uris
    )
    client_id = registered or settings.oauth_client_id
    if client_id is None:
        return _json({"error": "server_error"}, 500, limit)
    return _json(
        {
            "client_id": client_id,
            "token_endpoint_auth_method": "none",
            "redirect_uris": redirect_uris,
        },
        200,
        limit,
    )


async def _is_known_client(settings: Settings, client_id: str) -> bool:
    if settings.oauth_client_id and client_id == settings.oauth_client_id:
        return True
    return await oauth.is_registered_client(client_id)


@router.api_route("/authorize", methods=["GET", "HEAD"], include_in_schema=False)
async def authorize(request: Request) -> Response:
    limit = await _auth_limit(request)
    if not limit.allowed:
        return _oauth_rate_limited(limit)
    settings = _settings(request)
    params = request.query_params

    def q(name: str) -> str | None:
        # Hono's c.req.query reads the first of a repeated parameter.
        values = params.getlist(name)
        return values[0] if values else None

    if q("response_type") != "code":
        return _json({"error": "unsupported_response_type"}, 400, limit)
    redirect_uri, state, client_id = q("redirect_uri"), q("state"), q("client_id")
    if not redirect_uri or not state or not client_id:
        return _json(
            {
                "error": "invalid_request",
                "error_description": "client_id, redirect_uri, and state are required",
            },
            400,
            limit,
        )
    if not await _is_known_client(settings, client_id):
        return _json({"error": "invalid_client"}, 400, limit)
    if not oauth.is_allowed_redirect_uri(
        redirect_uri, oauth.extra_redirect_uris(settings.allowed_redirect_uris)
    ):
        _log_rejected_redirect("authorize", [redirect_uri], None)
        return _json(
            {
                "error": "invalid_request",
                "error_description": "redirect_uri is not allowed",
            },
            400,
            limit,
        )
    challenge = q("code_challenge")
    if not challenge:
        return _json(
            {
                "error": "invalid_request",
                "error_description": "code_challenge is required",
            },
            400,
            limit,
        )
    if q("code_challenge_method") != "S256":
        return _json(
            {
                "error": "invalid_request",
                "error_description": "code_challenge_method must be S256",
            },
            400,
            limit,
        )
    if not oauth.is_valid_pkce_challenge(challenge):
        return _json({"error": "invalid_request"}, 400, limit)
    session_id = ids.new_id()
    await put_login_session(
        session_id,
        LoginSession(
            state=state,
            redirect_uri=redirect_uri,
            client_id=client_id,
            purpose="mcp",
            code_challenge=challenge,
        ),
    )
    return Response(
        status_code=302,
        headers={
            **_limit_headers(limit),
            "Location": f"{LOGIN_PAGE}?{urlencode({'ls': session_id})}",
        },
    )


@router.post("/token", include_in_schema=False)
async def token(request: Request) -> JSONResponse:
    limit = await _auth_limit(request)
    if not limit.allowed:
        return _oauth_rate_limited(limit)
    settings = _settings(request)
    body, files = await _read_form(request)
    grant_type = body.get("grant_type")
    client_id = body.get("client_id") or None
    # A file part is never a credential (TS: not a grant value).
    if "client_id" in files or (
        client_id is not None and not oauth.is_grant_value(client_id)
    ):
        return _json({"error": "invalid_client"}, 401, limit)

    if grant_type == "refresh_token":
        # A file part is a value that can never match (TS: invalid_grant).
        if "refresh_token" in files:
            return _json({"error": "invalid_grant"}, 400, limit)
        refresh = body.get("refresh_token")
        if not refresh:
            return _json({"error": "invalid_request"}, 400, limit)
        if not oauth.is_grant_value(refresh):
            return _json({"error": "invalid_grant"}, 400, limit)
        pair = await oauth.exchange_refresh(refresh, client_id)
        if pair is None:
            return _json({"error": "invalid_grant"}, 400, limit)
        return _json(_token_body(pair), 200, limit)

    if grant_type != "authorization_code":
        return _json({"error": "unsupported_grant_type"}, 400, limit)
    if "code" in files:
        return _json({"error": "invalid_grant"}, 400, limit)
    code = body.get("code")
    if not code:
        return _json({"error": "invalid_request"}, 400, limit)
    if not oauth.is_grant_value(code):
        return _json({"error": "invalid_grant"}, 400, limit)
    if client_id is not None and not await _is_known_client(settings, client_id):
        return _json({"error": "invalid_client"}, 401, limit)
    secret = body.get("client_secret") or None
    if secret is not None and (
        settings.oauth_client_secret is None
        or not secrets.compare_digest(
            secret.encode(), settings.oauth_client_secret.encode()
        )
    ):
        return _json({"error": "invalid_client"}, 401, limit)
    result = await oauth.exchange_code(
        code, body.get("redirect_uri"), client_id, body.get("code_verifier")
    )
    if isinstance(result, oauth.Refusal):
        return _json(result.body, 400, limit)
    return _json(_token_body(result), 200, limit)


def _token_body(pair: oauth.TokenPair) -> dict[str, Any]:
    return {
        "access_token": pair.access_token,
        "token_type": "Bearer",
        "expires_in": oauth.TOKEN_EXPIRES_IN_SECONDS,
        "refresh_token": pair.refresh_token,
    }


# --- sign-in: the form-post contract


def _login_page(
    session_id: str | None, code: Code, next_path: str | None = None
) -> str:
    query: dict[str, str] = {}
    if session_id:
        query["ls"] = session_id
    if next_path:
        query["next"] = next_path
    query["error"] = code.value
    return f"{LOGIN_PAGE}?{urlencode(query)}"


def _see_other(location: str, headers: list[tuple[str, str]] | None = None) -> Response:
    response = Response(status_code=303, headers={"Location": location})
    for name, value in headers or []:
        response.headers.append(name, value)
    return response


def _refuse(
    request: Request,
    error: ApiError,
    session_id: str | None,
    next_path: str | None = None,
    limit: RateLimitResult | None = None,
) -> Response:
    extra = list(error.headers)
    if limit is not None:
        extra += [(k.lower(), v) for k, v in _limit_headers(limit).items()]
    if _is_json(request):
        response = problem_response(error)
        for name, value in extra[len(error.headers) :]:
            response.headers.append(name, value)
        return response
    return _see_other(_login_page(session_id, error.code, next_path), extra)


async def _sign_in_response(
    request: Request, user_id: str, destination: str
) -> Response:
    """Start a session for ``user_id`` and send the browser to ``destination``."""
    settings = _settings(request)
    secure = is_https(request, settings)
    member = await household_of(user_id)
    token = await create_session(
        user_id,
        str(member["household_id"]) if member else None,
        request.headers.get("user-agent"),
    )
    headers = [("set-cookie", session_cookie(token, secure))]
    headers += leftover_cookie_headers(request, settings)
    if _is_json(request):
        response = JSONResponse({"user_id": user_id, "redirect_to": destination})
        for name, value in headers:
            response.headers.append(name, value)
        return response
    return _see_other(destination, headers)


async def _finish(request: Request, session: LoginSession, user_id: str) -> Response:
    """Where a successful sign-in goes: the site's return path with a session, or the
    agent's callback with an authorization code."""
    if session.purpose == "site":
        return await _sign_in_response(
            request, user_id, safe_return_path(session.redirect_uri)
        )
    settings = _settings(request)
    code = ids.new_id()
    # The deploy-wide id names no single app: a token under it records no client.
    client = (
        None if session.client_id == settings.oauth_client_id else session.client_id
    )
    await oauth.store_auth_code(
        code, session.redirect_uri, user_id, session.code_challenge, client
    )
    location = oauth.callback_location(session.redirect_uri, code, session.state)
    if _is_json(request):
        return JSONResponse({"user_id": user_id, "redirect_to": location})
    return _see_other(location)


type Mode = Literal["approve", "login", "signup"]


async def _authenticate(
    mode: Mode, fields: Mapping[str, str], settings: Settings
) -> str:
    email = accounts.auth_email_for_sign_in(fields.get("email", ""))
    password = fields.get("password", "")
    invite = fields.get("invite_code")
    policy = accounts.parse_signup_policy(settings.signup_policy)
    match mode:
        case "approve":
            return await accounts.approve(email, password, invite, policy)
        case "login":
            try:
                return await accounts.sign_in(email, password)
            except ApiError:
                raise
            except Exception as error:
                raise ApiError(
                    Code.sign_in_unavailable, accounts.SIGN_IN_UNAVAILABLE
                ) from error
        case "signup":
            return await accounts.register(email, password, invite, policy)


def _stamped(response: Response, limit: RateLimitResult) -> Response:
    """``response`` with the limiter's headers, once each: 767f9128's
    ``rateLimitAuth`` stamped them on every answer past the limiter (a redirect, a
    refusal, a success), before the route ran."""
    for name, value in _limit_headers(limit).items():
        response.headers[name] = value
    return response


async def _sign_in_flow(request: Request, mode: Mode) -> Response:
    limit = await _auth_limit(request)
    return _stamped(await _sign_in_answer(request, mode, limit), limit)


async def _sign_in_answer(
    request: Request, mode: Mode, limit: RateLimitResult
) -> Response:
    fields = await _fields(request)
    session_id = fields.get("session_id") or fields.get("ls") or None
    next_path = fields.get("next") or None
    if not limit.allowed:
        return _refuse(
            request,
            ApiError(Code.rate_limited),
            session_id,
            next_path,
            limit,
        )
    if (
        (mode == "approve" and not session_id)
        or not fields.get("email")
        or not fields.get("password")
    ):
        return _refuse(
            request, ApiError(Code.invalid_input), session_id, next_path, limit
        )
    session: LoginSession | None = None
    if session_id:
        session = await get_login_session(session_id)
        # A session the TS server wrote can hold a callback TS allows and the api's
        # parse narrows (a non-ASCII host, a custom-scheme extra entry). Refuse it
        # before the session is spent or a code is stored, never a 500 after.
        if session is None or (
            session.purpose != "site"
            and not oauth.is_allowed_redirect_uri(
                session.redirect_uri,
                oauth.extra_redirect_uris(_settings(request).allowed_redirect_uris),
            )
        ):
            return _refuse(
                request, ApiError(Code.login_session_expired), None, next_path
            )
    try:
        user_id = await _authenticate(mode, fields, _settings(request))
    except ApiError as error:
        return _refuse(request, error, session_id, next_path, limit)
    if session_id:
        taken = await take_login_session(session_id)
        if taken is None:
            return _refuse(
                request, ApiError(Code.login_session_expired), None, next_path
            )
        return await _finish(request, taken, user_id)
    return await _sign_in_response(request, user_id, safe_return_path(next_path))


@router.post("/approve", include_in_schema=False)
async def approve(request: Request) -> Response:
    """The login page's form: sign in, or register as the policy allows."""
    return await _sign_in_flow(request, "approve")


class SignInResult(BaseModel):
    user_id: str
    redirect_to: str


class SignInForm(BaseModel):
    """What ``/auth/login`` reads, as a browser form post or as JSON."""

    email: str = Field(description="An email, or a username")
    password: str
    session_id: str | None = Field(
        default=None, description="The pending sign-in (login session) to finish"
    )
    ls: str | None = Field(default=None, description="Another name for session_id")
    next: str | None = Field(
        default=None,
        description="Where to go after a sign-in without a login session; only a "
        "/share path is kept, anything else returns to /",
    )


class SignUpForm(SignInForm):
    """What ``/auth/signup`` reads, as a browser form post or as JSON."""

    invite_code: str | None = Field(
        default=None, description="Required when the sign-up policy is invite"
    )


# The routes read the raw request (a browser form or JSON), so FastAPI cannot see
# their bodies; the contract names them here, and main.py adds the schemas.
FORM_BODY_MODELS: tuple[type[BaseModel], ...] = (SignInForm, SignUpForm)


def _form_body(model: type[BaseModel]) -> dict[str, Any]:
    ref = {"$ref": f"#/components/schemas/{model.__name__}"}
    return {
        "requestBody": {
            "required": True,
            "content": {
                "application/x-www-form-urlencoded": {"schema": ref},
                "application/json": {"schema": ref},
            },
        }
    }


SEE_OTHER: dict[int | str, dict[str, Any]] = {
    303: {
        "description": "A browser form post: on success the return path or the "
        "OAuth callback, on failure /login?ls=<id>&error=<code>",
        "headers": {"Location": {"schema": {"type": "string"}}},
    }
}


@router.post(
    "/auth/login",
    operation_id="auth_create_login",
    tags=["auth"],
    summary="Sign in with an email (or username) and password",
    response_model=SignInResult,
    responses={
        **SEE_OTHER,
        **problem_responses(
            Code.invalid_credentials,
            Code.invalid_input,
            Code.login_session_expired,
            Code.rate_limited,
            Code.sign_in_unavailable,
        ),
    },
    openapi_extra=_form_body(SignInForm),
)
async def login(request: Request) -> Response:
    return await _sign_in_flow(request, "login")


@router.post(
    "/auth/signup",
    operation_id="auth_create_signup",
    tags=["auth"],
    summary="Create a login as the sign-up policy allows, and sign in",
    response_model=SignInResult,
    responses={
        **SEE_OTHER,
        **problem_responses(
            Code.signup_closed,
            Code.invite_required,
            Code.invalid_invite,
            Code.weak_password,
            Code.invalid_email,
            # An email that already has a login gets this, never "already taken".
            Code.invalid_credentials,
            Code.invalid_input,
            Code.login_session_expired,
            Code.rate_limited,
        ),
    },
    openapi_extra=_form_body(SignUpForm),
)
async def signup(request: Request) -> Response:
    return await _sign_in_flow(request, "signup")


@router.post(
    "/auth/logout",
    operation_id="auth_delete_session",
    tags=["auth"],
    summary="Sign out this browser",
    status_code=204,
    responses={
        303: {
            "description": "A browser form post (Accept: text/html): back to /",
            "headers": {"Location": {"schema": {"type": "string"}}},
        }
    },
)
async def logout(request: Request) -> Response:
    settings = _settings(request)
    await revoke_session(request.cookies.get(SESSION_COOKIE))
    secure = is_https(request, settings)
    headers = [("set-cookie", clear_session_cookie(secure))]
    headers += leftover_cookie_headers(request, settings)
    if _is_json(request) or "text/html" not in request.headers.get("accept", ""):
        response = Response(status_code=204)
        for name, value in headers:
            response.headers.append(name, value)
        return response
    return _see_other("/", headers)


class NewLoginSession(BaseModel):
    next: str | None = None


class LoginSessionCreated(BaseModel):
    id: str
    signup_policy: accounts.SignupPolicy = Field(
        description="FOODABLE_SIGNUP_POLICY: the page shows the invite box under invite"
    )


class LoginSessionView(BaseModel):
    purpose: Literal["site", "oauth"]
    client_name: str | None
    redirect_host: str | None
    redirect_uri: str | None = Field(
        description="The whole callback the code goes to, as /authorize judged it"
    )
    next: str | None
    signup_policy: accounts.SignupPolicy = Field(
        description="FOODABLE_SIGNUP_POLICY: the page shows the invite box under invite"
    )


def _signup_policy(request: Request) -> accounts.SignupPolicy:
    return accounts.parse_signup_policy(_settings(request).signup_policy)


@router.post(
    "/auth/login-sessions",
    operation_id="auth_create_login_session",
    tags=["auth"],
    summary="Start a site sign-in that returns to a safe path",
    status_code=201,
    response_model=LoginSessionCreated,
    responses=problem_responses(Code.invalid_input, Code.rate_limited),
)
async def create_login_session(
    request: Request, body: NewLoginSession, response: Response
) -> LoginSessionCreated | JSONResponse:
    limit = await _limiter(request).check_login_page(_ip_key(request))
    if not limit.allowed:
        return problem_response(ApiError(Code.rate_limited), _limit_headers(limit))
    response.headers.update(_limit_headers(limit))
    session_id = ids.new_id()
    await put_site_login_session(
        session_id,
        LoginSession(
            state="site",
            redirect_uri=safe_return_path(body.next),
            client_id=_settings(request).oauth_client_id or "site",
            purpose="site",
        ),
    )
    return LoginSessionCreated(id=session_id, signup_policy=_signup_policy(request))


@router.get(
    "/auth/login-sessions/{session_id}",
    operation_id="auth_get_login_session",
    tags=["auth"],
    summary="What the login page shows for a pending sign-in",
    responses=problem_responses(Code.not_found, Code.invalid_input),
)
async def read_login_session(request: Request, session_id: str) -> LoginSessionView:
    session = await get_login_session(session_id)
    if session is None:
        raise ApiError(Code.not_found, "That sign-in has expired; start again.")
    policy = _signup_policy(request)
    if session.purpose == "site":
        return LoginSessionView(
            purpose="site",
            client_name=None,
            redirect_host=None,
            redirect_uri=None,
            next=safe_return_path(session.redirect_uri),
            signup_policy=policy,
        )
    # The host the code goes to: the parse /authorize judged (TS's URL.hostname).
    target = whatwg_url.parse(session.redirect_uri)
    return LoginSessionView(
        purpose="oauth",
        client_name=await oauth.client_name(session.client_id),
        redirect_host=target.host if target else None,
        redirect_uri=target.href if target else session.redirect_uri,
        next=None,
        signup_policy=policy,
    )


# --- the viewer


class MeUser(BaseModel):
    id: str
    email: str | None
    display_name: str | None


class MeHousehold(BaseModel):
    id: str
    name: str | None


class MeFlags(BaseModel):
    ui: dict[str, bool]
    api: dict[str, bool] = Field(
        description=(
            "The api-scope flags for the viewer's household; the web reads them "
            "with the ui flags to decide what each page shows"
        )
    )


class Me(BaseModel):
    user: MeUser
    household: MeHousehold | None
    role: str | None
    allowed_actions: list[str]
    flags: MeFlags
    # The person's settings, from the profile and settings domains.
    settings: dict[str, Any]


@router.get(
    "/api/v1/me",
    operation_id="me_get_viewer",
    tags=["me"],
    summary="Who is signed in, their household, role, allowed actions and ui flags",
    responses=problem_responses(Code.unauthenticated),
)
async def me(found: Viewer = Depends(viewer)) -> Me:  # noqa: B008
    return Me(
        user=MeUser(
            id=found.user_id, email=found.email, display_name=found.display_name
        ),
        household=(
            MeHousehold(id=found.household_id, name=found.household_name)
            if found.household_id
            else None
        ),
        role=found.role,
        allowed_actions=list(found.allowed_actions),
        flags=MeFlags(**await viewer_flags(found.household_id, found.role)),
        settings={},
    )


class RevokedSessions(BaseModel):
    revoked: int


@router.post(
    "/api/v1/me/sessions/revoke-all",
    operation_id="me_revoke_sessions",
    tags=["me"],
    summary=(
        "Sign out everywhere: end every session and AI connection "
        "of the signed-in person"
    ),
    response_model=RevokedSessions,
    responses=problem_responses(Code.unauthenticated),
)
async def revoke_all(
    request: Request,
    found: Viewer = Depends(viewer),  # noqa: B008
) -> JSONResponse:
    revoked = await revoke_all_sessions(found.user_id)
    await oauth.revoke_member_tokens(found.user_id)
    response = JSONResponse(RevokedSessions(revoked=revoked).model_dump())
    settings = _settings(request)
    response.headers.append(
        "set-cookie", clear_session_cookie(is_https(request, settings))
    )
    for name, value in leftover_cookie_headers(request, settings):
        response.headers.append(name, value)
    return response
