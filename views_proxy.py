from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from lnbits.core.crud import get_account, get_wallet
from lnbits.decorators import check_user_extension_access
from lnbits.settings import settings
from loguru import logger

from .crud import get_roxy_by_hash
from .helpers import resolve_target_url

roxy_proxy_router = APIRouter()


async def _owner_can_use_roxy(wallet_id: str) -> bool:
    """Whether the roxy's owner would still be let into Roxy's own API.

    The API routes get this for free from LNbits' key checker, which turns a
    caller away if their wallet is deleted, their account is deactivated or
    not on the allowed-users list, or Roxy is disabled for them or made
    admin-only. This endpoint is public and has no key to check, so it has to
    apply the same rules itself -- otherwise a roxy keeps redirecting on the
    operator's domain after its owner has been locked out, and the owner can no
    longer even disable it.
    """
    # deleted=False explicitly: LNbits 1.0.x's get_wallet() defaults to
    # deleted=None, which returns soft-deleted wallets too.
    wallet = await get_wallet(wallet_id, deleted=False)
    if not wallet:
        return False
    if not settings.is_user_allowed(wallet.user):
        return False
    # Returns None for a deactivated account (LNbits versions that have
    # account activation) or a missing one.
    if not await get_account(wallet.user):
        return False
    status = await check_user_extension_access(wallet.user, "roxy")
    return status.success


def _with_extra_query(url: str, extra: list[tuple[str, str]]) -> str:
    """Append extra query params to url, preserving any it already has."""
    if not extra:
        return url
    parts = urlsplit(url)
    merged = parse_qsl(parts.query, keep_blank_values=True) + extra
    query = urlencode(merged)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))


@roxy_proxy_router.get("/{unique_hash}", name="roxy.api_proxy")
async def api_proxy(request: Request, unique_hash: str) -> Response:
    roxy = await get_roxy_by_hash(unique_hash)
    if not roxy:
        return JSONResponse(status_code=404, content={"detail": "Roxy not found."})
    if not await _owner_can_use_roxy(roxy.wallet):
        # Same response as a nonexistent roxy, and checked before is_enabled:
        # a visitor must not be able to tell that the owner was locked out.
        logger.debug(f"Roxy {unique_hash!r}: owner lost access, not redirecting.")
        return JSONResponse(status_code=404, content={"detail": "Roxy not found."})
    if not roxy.is_enabled:
        return JSONResponse(
            status_code=410, content={"detail": "This roxy is disabled."}
        )

    try:
        target = resolve_target_url(roxy.target_url)
    except ValueError as exc:
        # Logged server-side only -- this endpoint is public and
        # unauthenticated, so the response body must not leak the configured
        # target (internal hosts, ports, embedded credentials, etc.).
        logger.warning(f"Roxy {unique_hash!r}: could not resolve target: {exc!s}")
        return JSONResponse(
            status_code=502,
            content={"detail": "Could not resolve target."},
        )

    location = _with_extra_query(target, request.query_params.multi_items())
    return RedirectResponse(
        url=location,
        # 307, not 301/302/308: preserves GET semantics, and -- paired with
        # Cache-Control below -- must never be treated as permanent. A
        # roxy's entire point is that its target can be repointed later;
        # a cached redirect would silently defeat that.
        status_code=307,
        headers={"Cache-Control": "no-store"},
    )
