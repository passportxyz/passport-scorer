"""Linkage source for wallet grouping.

Resolves the set of wallets linked to a given address by querying the Silk
auth-server's public read endpoint, behind a short SWR cache and a killswitch.
Phase 3b of the wallet-linking → Silk migration (holonym-foundation/internal-docs#1058).

The single ``get_linked_addresses`` coroutine is the only public API. Callers
should ``await`` it and treat the returned list as "all addresses to score for
this user, including the requested address." Ordering is not guaranteed by
callers; the canonical-wallet decision lives downstream in the scoring code path.

Operational behaviour:
- ``LINKED_WALLETS_SOURCE_ENABLED`` killswitch: when false/unset, skip the Silk
  call entirely and return the solo set.
- 60s freshness cache on the success path; an empty Silk response (no linkage)
  is cached too (negative caching) so most addresses don't thunder the endpoint.
- On any Silk failure we never poison the cache; we serve the last good value if
  we have one, otherwise fall back to the solo set.
- A service failure marks Silk down for ``SILK_DOWN_TTL`` seconds, and lookups
  skip Silk until it expires. Each fallback logs ``FALLBACK_EVENT``.
"""

from __future__ import annotations

import asyncio
import logging
import re

import aiohttp
from django.conf import settings
from django.core.cache import cache

logger = logging.getLogger(__name__)

# Freshness window for a successful lookup. Within this many seconds we serve the
# cached value without calling Silk.
CACHE_TTL = 60
# How long the "last good" value survives for stale-on-failure fallback. Outlives
# the freshness window so an outage after the 60s lapse can still serve stale data.
LAST_GOOD_TTL = 60 * 60
# Per-request Silk timeout (seconds). Scoring is latency-sensitive; fail fast.
REQUEST_TIMEOUT = 2.0
# After Silk fails as a service (timeout, connection error, 5xx, 401 or 403),
# skip it for this many seconds, so an outage does not add REQUEST_TIMEOUT to
# every score request.
SILK_DOWN_TTL = 10
# Every fallback logs this token with an outcome, so a log metric filter can
# count fallbacks and alert on them: outcome=stale or outcome=solo.
FALLBACK_EVENT = "linked_wallets_fallback"

FRESH_KEY = "linked_wallets:v1:{}"
LAST_GOOD_KEY = "linked_wallets:lastgood:{}"
SILK_DOWN_KEY = "linked_wallets:silk_down"

# The address goes into the Silk URL path, sent with the service key, so only a
# plain EVM address may reach it (Silk applies the same rule and returns 400).
ADDRESS_RE = re.compile(r"^0x[0-9a-f]{40}$")


async def get_linked_addresses(address: str) -> list[str]:
    """Return all addresses linked to ``address`` (always lowercased).

    Returns ``[address]`` when the killswitch is off, when the address is not a
    0x-prefixed EVM address, when Silk reports no linkage, or when Silk is
    unreachable and no cached value exists.
    """
    address = address.lower()

    if not getattr(settings, "LINKED_WALLETS_SOURCE_ENABLED", False):
        return [address]

    if not ADDRESS_RE.fullmatch(address):
        logger.warning(
            "linked wallets: not an EVM address, treating as solo: %r", address
        )
        return [address]

    fresh_key = FRESH_KEY.format(address)
    last_good_key = LAST_GOOD_KEY.format(address)
    cached = await _cache_get(fresh_key)
    if cached is not None:
        return cached

    if await _cache_get(SILK_DOWN_KEY):
        return await _fall_back(address, last_good_key, "Silk marked down")

    try:
        raw_addresses = await _fetch_from_silk(address)
    except Exception as exc:
        if _is_service_failure(exc):
            await _cache_set(SILK_DOWN_KEY, True, SILK_DOWN_TTL)
        return await _fall_back(address, last_good_key, exc)

    linked = _normalize(raw_addresses, address)
    # Success path: refresh both the freshness key and the longer-lived last-good
    # key. Empty Silk responses normalize to the solo set and are cached too.
    await _cache_set(fresh_key, linked, CACHE_TTL)
    await _cache_set(last_good_key, linked, LAST_GOOD_TTL)
    return linked


async def _fall_back(address: str, last_good_key: str, reason) -> list[str]:
    """Serve the last good value if present, else the solo set.

    Never writes the linkage cache, so a failure cannot poison it.
    """
    last_good = await _cache_get(last_good_key)
    if last_good is not None:
        logger.warning(
            "%s outcome=stale: Silk lookup failed for %s, serving stale value (%s)",
            FALLBACK_EVENT,
            address,
            reason,
        )
        return last_good
    logger.warning(
        "%s outcome=solo: Silk lookup failed for %s with no cached value, "
        "falling back to solo (%s)",
        FALLBACK_EVENT,
        address,
        reason,
    )
    return [address]


def _is_service_failure(exc: Exception) -> bool:
    """True when the failure hits every address, not only this one."""
    if isinstance(exc, aiohttp.ClientResponseError):
        return exc.status >= 500 or exc.status in (401, 403)
    return isinstance(exc, (asyncio.TimeoutError, aiohttp.ClientConnectionError))


_session: aiohttp.ClientSession | None = None


def _get_session() -> aiohttp.ClientSession:
    """One shared session per event loop, so lookups reuse connections."""
    global _session
    loop = asyncio.get_running_loop()
    if _session is None or _session.closed or _session._loop is not loop:
        _session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT)
        )
    return _session


async def _fetch_from_silk(address: str) -> list[str]:
    """GET the linked-wallet cluster for ``address`` from the Silk auth-server.

    Raises on any non-2xx response or transport error so the caller can apply its
    fallback policy. Returns the raw ``addresses`` list (possibly empty).
    """
    url = (
        f"{settings.SILK_AUTH_SERVER_URL}"
        f"/api/public/linked-wallets/by-address/{address}"
    )
    headers = {"X-Service-Key": settings.SILK_SERVICE_API_KEY}

    async with _get_session().get(url, headers=headers) as response:
        response.raise_for_status()
        body = await response.json()

    addresses = body.get("addresses", []) if isinstance(body, dict) else None
    # Raise on a malformed body, so the caller's fallback runs (as in Rust).
    if not isinstance(addresses, list) or not all(
        isinstance(addr, str) for addr in addresses
    ):
        # Name only the type: the body can hold linked addresses, and the
        # caller logs this message.
        raise ValueError(
            f"malformed Silk response: addresses is {type(addresses).__name__}"
        )
    return addresses


async def _cache_get(key: str):
    """Read the cache. A cache outage reads as a miss, so scoring goes on."""
    try:
        return await cache.aget(key)
    except Exception as exc:
        logger.warning("linked wallets: cache read failed for %s (%s)", key, exc)
        return None


async def _cache_set(key: str, value, ttl: int) -> None:
    """Write the cache. A cache outage skips the write, so scoring goes on."""
    try:
        await cache.aset(key, value, ttl)
    except Exception as exc:
        logger.warning("linked wallets: cache write failed for %s (%s)", key, exc)


def _normalize(addresses: list[str], address: str) -> list[str]:
    """Lowercase, dedupe, guarantee ``address`` is present, and sort lexically."""
    cluster = {addr.lower() for addr in addresses}
    cluster.add(address)
    return sorted(cluster)
