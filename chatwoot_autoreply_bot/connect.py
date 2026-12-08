"""``/connect``: where a Chatwoot administrator (or a break-glass allowlisted admin) pastes an LLM key and a
business description for one inbox.

Reachable only through Traefik with mpass-auth ForwardAuth, which strips any
client-supplied ``X-Auth-Request-*`` header before setting the verified one. That
header is read here and nowhere else. A missing header fails closed with 401.

Access comes from ``CONNECT_ADMIN_MPASS_IDS`` (every account) or, with
``CHATWOOT_ADMIN_API_TOKEN``, from the user's administrator role in Chatwoot (only the
accounts they administer). The allowlist is checked first, so break-glass works while
Chatwoot is down; a role that cannot be verified is refused.

POSTs need the double-submit CSRF token (``__Host-`` cookie plus a hidden field)
and an ``Origin`` (or ``Referer``) equal to ``PUBLIC_BASE_URL``.
"""

from __future__ import annotations

import hmac
import logging
import secrets
import string
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from chatwoot_autoreply_bot.bodies import BodyTooLarge, read_limited_body
from chatwoot_autoreply_bot.chatwoot_roles import Grant, RoleDirectory, RoleLookupFailed
from chatwoot_autoreply_bot.connect_form import (
    PROMPT_FIELD,
    FormError,
    parse_connect_form,
    parse_inbox_id,
    parse_prompt,
)
from chatwoot_autoreply_bot.connect_page import STYLE_SRC, PageView, PromptEdit, render_connect_page, render_notice
from chatwoot_autoreply_bot.events import InboxRef
from chatwoot_autoreply_bot.identity import AdminAllowlist, Identity
from chatwoot_autoreply_bot.keystore import Connection, InboxKeyStore, PromptChange
from chatwoot_autoreply_bot.llm import LlmCredentials

log = logging.getLogger(__name__)

IDENTITY_HEADER = "X-Auth-Request-Email"
MPASS_ID_HEADER = "X-Auth-Request-Preferred-Username"
EDGE_SECRET_HEADER = "X-Mpass-Edge-Secret"
CSRF_COOKIE = "__Host-cwbot_csrf"
CSRF_FIELD = "csrf_token"
CSRF_TOKEN_ALPHABET = frozenset(string.ascii_letters + string.digits + "-_")
EDIT_PROMPT_QUERY = "prompt_inbox"
MAX_FORM_BYTES = 32 * 1024
MAX_FORM_FIELDS = 8
SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
    "Content-Security-Policy": (
        f"default-src 'none'; style-src {STYLE_SRC}; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
    ),
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
}
VIA_ALLOWLIST = "allowlist"
VIA_ROLE = "role"

CredentialCheck = Callable[[LlmCredentials], Awaitable[str | None]]
Clock = Callable[[], float]
KEYSTORE_UNAVAILABLE = "The key store is unavailable. Try again shortly."
SIGN_IN = "Sign in through mPass to manage auto-reply keys."
NOT_ALLOWED = (
    "Your account is not allowed to manage auto-reply LLM keys. Only Chatwoot administrators of an account can."
)
ROLE_UNVERIFIED = "Could not verify your Chatwoot role, so access is refused for now. Try again shortly."
NO_KEY_FOR_PROMPT = "Connect an LLM key for inbox {inbox_id} before adding a business description."


class Refused(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


@dataclass(frozen=True)
class ConnectDeps:
    allowlist: AdminAllowlist
    edge_secret: str | None = field(repr=False)
    trust_preferred_username: bool
    public_origin: str
    allowed_hosts: Collection[str]
    check_credentials: CredentialCheck
    keystore_of: Callable[[Request], InboxKeyStore]
    clock: Clock
    roles: RoleDirectory | None = None


@dataclass(frozen=True)
class Admin:
    actor: str
    grant: Grant


def connect_router(deps: ConnectDeps) -> APIRouter:
    router = APIRouter()

    @router.get("/connect")
    async def show(request: Request) -> Response:
        return await _guarded(lambda: _show(request, deps))

    @router.post("/connect")
    async def save(request: Request) -> Response:
        return await _guarded(lambda: _save(request, deps))

    @router.post("/connect/{inbox_id}/delete")
    async def delete(request: Request, inbox_id: str) -> Response:
        return await _guarded(lambda: _delete(request, deps, inbox_id))

    @router.post("/connect/{inbox_id}/prompt")
    async def update_prompt(request: Request, inbox_id: str) -> Response:
        return await _guarded(lambda: _update_prompt(request, deps, inbox_id))

    return router


async def _guarded(handler: Callable[[], Awaitable[Response]]) -> Response:
    try:
        response = await handler()
    except Refused as refusal:
        response = HTMLResponse(render_notice(refusal.message), status_code=refusal.status)
    response.headers.update(SECURITY_HEADERS)
    return response


async def _show(request: Request, deps: ConnectDeps) -> Response:
    admin = await _require_admin(request, deps)
    token = _csrf_token(request)
    raw_inbox_id = request.query_params.get(EDIT_PROMPT_QUERY)
    if raw_inbox_id is None:
        return await _page(request, deps, admin, token)
    try:
        inbox_id = parse_inbox_id(raw_inbox_id)
    except FormError as error:
        return await _page(request, deps, admin, token, error=str(error), status=422)
    keystore = deps.keystore_of(request)
    await _authorise_inbox(admin, deps, keystore, inbox_id)
    if await _from_keystore("read", lambda: keystore.connection(inbox_id)) is None:
        return await _page(request, deps, admin, token, error=NO_KEY_FOR_PROMPT.format(inbox_id=inbox_id), status=422)
    prompt = await _from_keystore("read", lambda: keystore.prompt(inbox_id))
    return await _page(request, deps, admin, token, editing=PromptEdit(inbox_id, prompt or ""))


async def _save(request: Request, deps: ConnectDeps) -> Response:
    admin = await _require_admin(request, deps)
    fields = await _verified_form(request, deps.public_origin)
    token = fields[CSRF_FIELD]
    try:
        connect = parse_connect_form(fields, deps.allowed_hosts)
    except FormError as error:
        return await _page(request, deps, admin, token, error=str(error), values=fields, status=422)
    keystore = deps.keystore_of(request)
    account_id = await _authorise_inbox(admin, deps, keystore, connect.inbox_id)
    problem = await deps.check_credentials(connect.credentials)
    if problem is not None:
        log.info(
            "llm key check failed mpass_id=%s inbox=%s host=%s", admin.actor, connect.inbox_id, connect.credentials.host
        )
        return await _page(request, deps, admin, token, error=problem, values=fields, status=422)
    change = await _from_keystore(
        "write",
        lambda: keystore.save(
            connect.inbox_id, connect.credentials, set_by=admin.actor, set_at=deps.clock(), prompt=connect.prompt
        ),
    )
    log.info(
        "llm key saved mpass_id=%s via=%s account=%s inbox=%s host=%s model=%s",
        admin.actor,
        admin.grant.via,
        _account_label(account_id),
        connect.inbox_id,
        connect.credentials.host,
        connect.credentials.model,
    )
    if connect.prompt is not None:
        _log_prompt_change(admin, account_id, connect.inbox_id, change)
    return RedirectResponse("/connect", status_code=303)


async def _delete(request: Request, deps: ConnectDeps, raw_inbox_id: str) -> Response:
    admin = await _require_admin(request, deps)
    fields = await _verified_form(request, deps.public_origin)
    try:
        inbox_id = parse_inbox_id(raw_inbox_id)
    except FormError as error:
        return await _page(request, deps, admin, fields[CSRF_FIELD], error=str(error), status=422)
    keystore = deps.keystore_of(request)
    account_id = await _authorise_inbox(admin, deps, keystore, inbox_id)
    removed = await _from_keystore("read", lambda: keystore.connection(inbox_id))
    await _from_keystore("write", lambda: keystore.delete(inbox_id))
    log.info(
        "llm key deleted mpass_id=%s via=%s account=%s inbox=%s host=%s model=%s",
        admin.actor,
        admin.grant.via,
        _account_label(account_id),
        inbox_id,
        removed.host if removed else "",
        removed.model if removed else "",
    )
    if removed is not None:
        _log_prompt_change(admin, account_id, inbox_id, PromptChange(removed.prompt_length, 0))
    return RedirectResponse("/connect", status_code=303)


async def _update_prompt(request: Request, deps: ConnectDeps, raw_inbox_id: str) -> Response:
    admin = await _require_admin(request, deps)
    fields = await _verified_form(request, deps.public_origin)
    token = fields[CSRF_FIELD]
    try:
        inbox_id = parse_inbox_id(raw_inbox_id)
    except FormError as error:
        return await _page(request, deps, admin, token, error=str(error), status=422)
    keystore = deps.keystore_of(request)
    account_id = await _authorise_inbox(admin, deps, keystore, inbox_id)
    raw_prompt = fields.get(PROMPT_FIELD, "")
    try:
        prompt = parse_prompt(raw_prompt)
    except FormError as error:
        editing = PromptEdit(inbox_id, raw_prompt)
        return await _page(request, deps, admin, token, error=str(error), editing=editing, status=422)
    change = await _from_keystore("write", lambda: keystore.set_prompt(inbox_id, prompt))
    if change is None:
        return await _page(request, deps, admin, token, error=NO_KEY_FOR_PROMPT.format(inbox_id=inbox_id), status=422)
    _log_prompt_change(admin, account_id, inbox_id, change)
    return RedirectResponse("/connect", status_code=303)


def prompt_event(change: PromptChange) -> str | None:
    if change.after and not change.before:
        return "set"
    if change.after:
        return "changed"
    return "removed" if change.before else None


def _log_prompt_change(admin: Admin, account_id: int | None, inbox_id: int, change: PromptChange) -> None:
    """Who changed which inbox's description, and its length; never the text."""
    event = prompt_event(change)
    if event is None:
        return
    log.info(
        "inbox prompt %s mpass_id=%s via=%s account=%s inbox=%s length=%s",
        event,
        admin.actor,
        admin.grant.via,
        _account_label(account_id),
        inbox_id,
        change.after or change.before,
    )


def _account_label(account_id: int | None) -> str:
    return "unknown" if account_id is None else str(account_id)


async def _require_admin(request: Request, deps: ConnectDeps) -> Admin:
    """The admin's actor label (mPass id, never an email) and what they may manage, once every check passes."""
    if deps.edge_secret is not None and not _came_through_edge(request, deps.edge_secret):
        log.warning("connect denied reason=edge_secret")
        raise Refused(401, SIGN_IN)
    preferred_username = request.headers.get(MPASS_ID_HEADER) if deps.trust_preferred_username else None
    identity = Identity.from_headers(request.headers.get(IDENTITY_HEADER), preferred_username)
    if not identity.email:
        raise Refused(401, SIGN_IN)
    actor = deps.allowlist.actor_label(identity)
    return Admin(actor, await _grant(identity, actor, deps))


async def _grant(identity: Identity, actor: str, deps: ConnectDeps) -> Grant:
    if deps.allowlist.permits(identity):
        return Grant(VIA_ALLOWLIST)
    if deps.roles is None:
        log.warning("connect denied mpass_id=%s reason=not_listed", actor)
        raise Refused(403, NOT_ALLOWED)
    try:
        account_ids = await deps.roles.administered_accounts(identity)
    except RoleLookupFailed:
        log.warning("connect denied mpass_id=%s reason=role_unverified", actor)
        raise Refused(403, ROLE_UNVERIFIED) from None
    if not account_ids:
        log.warning("connect denied mpass_id=%s reason=not_administrator", actor)
        raise Refused(403, NOT_ALLOWED)
    return Grant(VIA_ROLE, account_ids)


async def _authorise_inbox(admin: Admin, deps: ConnectDeps, keystore: InboxKeyStore, inbox_id: int) -> int | None:
    """The inbox's account, once it is one this admin may manage; an inbox never seen is looked up in Chatwoot."""
    known = await _from_keystore("read", lambda: keystore.inbox(inbox_id))
    account_id = known.account_id if known else None
    if admin.grant.everything:
        return account_id
    if account_id is None:
        located = await _locate_inbox(deps, admin.grant, inbox_id)
        if located is not None:
            await _from_keystore("write", lambda: keystore.remember_inbox(located))
            account_id = located.account_id
    if not admin.grant.covers(account_id):
        log.warning("connect denied mpass_id=%s inbox=%s reason=account_scope", admin.actor, inbox_id)
        raise Refused(403, f"Inbox {inbox_id} is not in a Chatwoot account you administer.")
    return account_id


async def _locate_inbox(deps: ConnectDeps, grant: Grant, inbox_id: int) -> InboxRef | None:
    if deps.roles is None or grant.account_ids is None:
        return None
    try:
        return await deps.roles.locate_inbox(inbox_id, grant.account_ids)
    except RoleLookupFailed as error:
        log.warning("inbox lookup failed inbox=%s error=%s", inbox_id, error)
        raise Refused(403, ROLE_UNVERIFIED) from None


def visible_to(
    grant: Grant, inboxes: Sequence[InboxRef], connections: Sequence[Connection]
) -> tuple[list[InboxRef], list[Connection]]:
    """Role admins see their accounts' inboxes only; a key whose inbox account is not known yet stays hidden."""
    account_of = {inbox.inbox_id: inbox.account_id for inbox in inboxes}
    return (
        [inbox for inbox in inboxes if grant.covers(inbox.account_id)],
        [connection for connection in connections if grant.covers(account_of.get(connection.inbox_id))],
    )


def _came_through_edge(request: Request, edge_secret: str) -> bool:
    """Only Traefik's mPass router sets this header; it keeps backend neighbours from forging identity headers."""
    presented = request.headers.get(EDGE_SECRET_HEADER, "")
    return hmac.compare_digest(presented.encode(), edge_secret.encode())


async def _verified_form(request: Request, public_origin: str) -> dict[str, str]:
    """Origin first, then the body, then the double-submit token; any failure is a 403 (or 413/400)."""
    if not _same_origin(request, public_origin):
        raise Refused(403, "This request did not come from the Connect page.")
    fields = await _read_form(request)
    cookie_token = request.cookies.get(CSRF_COOKIE, "")
    form_token = fields.get(CSRF_FIELD, "")
    if not cookie_token or not hmac.compare_digest(cookie_token.encode(), form_token.encode()):
        raise Refused(403, "The form expired. Reload the page and try again.")
    return fields


def _same_origin(request: Request, public_origin: str) -> bool:
    origin = request.headers.get("origin")
    if origin is not None:
        return origin.strip().lower() == public_origin
    referer = urlsplit(request.headers.get("referer", ""))
    return bool(referer.netloc) and f"{referer.scheme}://{referer.netloc}".lower() == public_origin


async def _read_form(request: Request) -> dict[str, str]:
    try:
        body = await read_limited_body(request, MAX_FORM_BYTES)
        parsed = parse_qs(body.decode("utf-8"), keep_blank_values=True, max_num_fields=MAX_FORM_FIELDS)
    except BodyTooLarge as error:
        raise Refused(413, "The form is too large.") from error
    except ValueError as error:
        raise Refused(400, "The form could not be read.") from error
    return {name: values[0] for name, values in parsed.items()}


def _csrf_token(request: Request) -> str:
    token = request.cookies.get(CSRF_COOKIE, "")
    return token if _well_formed_token(token) else secrets.token_urlsafe(32)


def _well_formed_token(token: str) -> bool:
    return 32 <= len(token) <= 128 and set(token) <= CSRF_TOKEN_ALPHABET


async def _page(
    request: Request,
    deps: ConnectDeps,
    admin: Admin,
    csrf_token: str,
    *,
    error: str | None = None,
    values: Mapping[str, str] | None = None,
    editing: PromptEdit | None = None,
    status: int = 200,
) -> Response:
    keystore = deps.keystore_of(request)
    all_connections = await _from_keystore("read", keystore.connections)
    all_inboxes = await _from_keystore("read", keystore.inboxes)
    inboxes, connections = visible_to(admin.grant, all_inboxes, all_connections)
    view = PageView(
        csrf_token=csrf_token,
        allowed_hosts=deps.allowed_hosts,
        connections=connections,
        inboxes=inboxes,
        error=error,
        values=values or {},
        editing=editing,
    )
    response = HTMLResponse(render_connect_page(view), status_code=status)
    response.set_cookie(CSRF_COOKIE, csrf_token, path="/", secure=True, httponly=True, samesite="strict")
    return response


async def _from_keystore[T](operation: str, call: Callable[[], Awaitable[T]]) -> T:
    """A keystore outage becomes a 503 page with the security headers; only the error class is logged."""
    try:
        return await call()
    except Exception as failure:
        log.error("keystore %s failed error=%s", operation, type(failure).__name__)
        raise Refused(503, KEYSTORE_UNAVAILABLE) from failure
