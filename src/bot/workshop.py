"""Reads mod data from the Arma Reforger Workshop (reforger.armaplatform.com).

The Workshop has no documented public API. Every mod page is a Next.js page that embeds the
mod's data as JSON in a <script id="__NEXT_DATA__"> tag: name, current version, size, preview
images, the changelog and the dependencies of the current version. One page request therefore
gives everything a notification needs.
"""

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime

import aiohttp

log = logging.getLogger(__name__)

WORKSHOP_URL = "https://reforger.armaplatform.com/workshop/{id}"
TIMEOUT = aiohttp.ClientTimeout(total=30)
# Pages are read one at a time with this gap, so a poll of many mods stays gentle on the site.
REQUEST_INTERVAL_SECONDS = 1.0
# A poll gives up after this many failed page requests in a row and counts as a failed poll.
MAX_CONSECUTIVE_ERRORS = 3
RATE_LIMIT_STATUSES = {403, 429}

# Reforger mod ids are 16 hex digits (a GUID), e.g. 5965550F24A0C152.
_ID_RE = re.compile(r"\b([0-9A-Fa-f]{16})\b")
_URL_ID_RE = re.compile(r"/workshop/([0-9A-Fa-f]{16})(?:[-/?#]|$)")
_NEXT_DATA_RE = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)


class WorkshopError(Exception):
    """The Workshop could not be read: network error, server error, rate limit or unknown page layout."""


@dataclass(frozen=True)
class Dependency:
    id: str
    name: str


@dataclass(frozen=True)
class ModDetails:
    id: str
    title: str
    version: str
    found: bool
    time_updated: int = 0
    """When the current version was published (unix time), 0 if unknown."""
    preview_url: str | None = None
    file_size: int = 0
    game_version: str | None = None
    changelog: str = ""
    dependencies: tuple[Dependency, ...] = field(default=())
    author: str | None = None


def not_found(mod_id: str) -> ModDetails:
    return ModDetails(mod_id, mod_id, "", False)


def workshop_url(mod_id: str) -> str:
    return WORKSHOP_URL.format(id=mod_id)


def normalize_id(mod_id: str) -> str:
    return mod_id.upper()


def parse_mod_id(text: str) -> str | None:
    """Accepts a bare id or a Workshop link such as https://reforger.armaplatform.com/workshop/5965550F24A0C152-WhereAmI."""
    text = text.strip()
    match = _URL_ID_RE.search(text) or _ID_RE.fullmatch(text)
    return normalize_id(match.group(1)) if match else None


def _timestamp(value: str | None) -> int:
    if not value:
        return 0
    try:
        return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return 0


def _preview(asset: dict) -> str | None:
    """A mid-sized thumbnail of the first preview image, else the full image."""
    for preview in asset.get("previews") or []:
        thumbs = (preview.get("thumbnails") or {}).get("image/jpeg") or []
        if thumbs and thumbs[0].get("url"):
            return thumbs[0]["url"]
        if preview.get("url"):
            return preview["url"]
    return None


def _dependencies(items: list | None, own_id: str) -> tuple[Dependency, ...]:
    deps: dict[str, Dependency] = {}
    for item in items or []:
        asset = item.get("asset") or {}
        dep_id = asset.get("id")
        if not dep_id or normalize_id(dep_id) == own_id:
            continue
        dep_id = normalize_id(dep_id)
        deps.setdefault(dep_id, Dependency(dep_id, asset.get("name") or dep_id))
    return tuple(deps.values())


def parse_page(html: str, mod_id: str) -> ModDetails:
    """Mod details from a Workshop page. Raises WorkshopError if the page layout is not recognised."""
    match = _NEXT_DATA_RE.search(html)
    if match is None:
        raise WorkshopError("Workshop page has no embedded data, the site layout may have changed")
    try:
        props = json.loads(match.group(1))["props"]["pageProps"]
    except (ValueError, KeyError, TypeError) as exc:
        raise WorkshopError(f"Workshop page data not recognised: {exc!r}") from exc
    asset = props.get("asset")
    if not isinstance(asset, dict) or "currentVersionNumber" not in asset:
        raise WorkshopError("Workshop page data has no mod, the site layout may have changed")

    if asset.get("blocked") or asset.get("private"):
        return not_found(mod_id)

    version = str(asset.get("currentVersionNumber") or "")
    current = next((v for v in asset.get("versions") or [] if v.get("version") == version), {})
    detail = props.get("assetVersionDetail") or {}
    deps = detail.get("dependencies") if "dependencies" in detail else asset.get("dependencies")
    return ModDetails(
        id=mod_id,
        title=asset.get("name") or mod_id,
        version=version,
        found=True,
        time_updated=_timestamp(current.get("createdAt")) or _timestamp(asset.get("updatedAt")),
        preview_url=_preview(asset),
        file_size=int(asset.get("currentVersionSize") or current.get("totalFileSize") or 0),
        game_version=current.get("gameVersion") or asset.get("gameVersion"),
        changelog=(detail.get("changelog") or "").replace("\r\n", "\n").strip(),
        dependencies=_dependencies(deps, mod_id),
        author=(asset.get("author") or {}).get("username"),
    )


class RequestGate:
    """Spaces out requests to the Workshop, shared by the poller and the commands."""

    def __init__(self, interval: float = REQUEST_INTERVAL_SECONDS, clock=time.monotonic):
        self.interval = interval
        self.clock = clock
        self._next_request = 0.0
        self._lock: asyncio.Lock | None = None

    async def wait(self) -> None:
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            delay = self._next_request - self.clock()
            if delay > 0:
                await asyncio.sleep(delay)
            self._next_request = self.clock() + self.interval


gate = RequestGate()


async def fetch_mod(session: aiohttp.ClientSession, mod_id: str, cache_buster: str | None = None) -> ModDetails:
    """Current details of one mod. A missing mod is returned with found=False; anything else
    that prevents reading the page raises WorkshopError."""
    mod_id = normalize_id(mod_id)
    # The site sits behind a CDN that serves pages up to hours old. A query parameter it has
    # not seen before makes it ask the origin, so updates show up on the next poll.
    params = {"_": cache_buster or str(int(time.time()))}
    await gate.wait()
    try:
        async with session.get(workshop_url(mod_id), params=params, timeout=TIMEOUT) as resp:
            if resp.status == 404:
                return not_found(mod_id)
            if resp.status in RATE_LIMIT_STATUSES:
                raise WorkshopError(f"Workshop is rate limiting requests (HTTP {resp.status})")
            if resp.status != 200:
                raise WorkshopError(f"Workshop returned HTTP {resp.status}")
            html = await resp.text()
    except (aiohttp.ClientError, TimeoutError) as exc:
        raise WorkshopError(f"Workshop request failed: {exc!r}") from exc
    return parse_page(html, mod_id)


async def fetch_details(session: aiohttp.ClientSession, ids: list[str]) -> dict[str, ModDetails]:
    """Details of many mods, read one page at a time.

    A mod whose page fails is left out of the result, so one bad page does not hold back the rest.
    Raises WorkshopError if every request failed or several failed in a row (the site is down or
    refusing requests), so the caller can back off."""
    result: dict[str, ModDetails] = {}
    cache_buster = str(int(time.time()))
    errors_in_row = 0
    last_error: WorkshopError | None = None
    for mod_id in dict.fromkeys(normalize_id(i) for i in ids):
        try:
            result[mod_id] = await fetch_mod(session, mod_id, cache_buster)
            errors_in_row = 0
        except WorkshopError as exc:
            log.warning("Could not read mod %s: %s", mod_id, exc)
            last_error = exc
            errors_in_row += 1
            if errors_in_row >= MAX_CONSECUTIVE_ERRORS:
                raise WorkshopError(f"{errors_in_row} requests in a row failed, last: {exc}") from exc
    if ids and not result and last_error is not None:
        raise last_error
    return result
