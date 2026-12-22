import logging
import time
from pathlib import Path

import discord
from discord.ext import tasks

from . import workshop
from .deps import watch_dependencies
from .notifier import (
    build_update_embed,
    dependencies_message,
    missing_message,
    workshop_back_message,
    workshop_down_message,
)
from .store import Store

log = logging.getLogger(__name__)

# While the Workshop keeps failing, the poll interval doubles up to this cap.
MAX_BACKOFF_MINUTES = 60
# The update message may ping users and roles, never @everyone or @here.
UPDATE_MENTIONS = discord.AllowedMentions(everyone=False, users=True, roles=True)
# Servers are told once the Workshop has been failing this long, and again when it recovers.
OUTAGE_NOTICE_SECONDS = 3600


def backoff_minutes(base: int, failures: int) -> int:
    if failures == 0:
        return base
    return min(base * 2 ** min(failures - 1, 10), max(base, MAX_BACKOFF_MINUTES))


class Poller:
    def __init__(self, client: discord.Client, store: Store, session, interval_minutes: int, heartbeat: Path):
        self.client = client
        self.store = store
        self.session = session
        self.heartbeat = heartbeat
        self.base_interval = interval_minutes
        self.interval_minutes = interval_minutes
        self.failures = 0
        self.failing_since: float | None = None
        self.outage_notified = False
        self.last_success: float | None = None
        self.last_error: str | None = None
        self.unreadable: list[str] = []
        """Mods whose page could not be read in the last poll."""
        self._loop = tasks.loop(minutes=interval_minutes)(self._tick)

    @property
    def next_poll(self) -> float | None:
        when = self._loop.next_iteration
        return when.timestamp() if when else None

    def start(self) -> None:
        self._loop.start()

    def stop(self) -> None:
        self._loop.cancel()

    async def _tick(self) -> None:
        await self.client.wait_until_ready()
        try:
            await self.run_once()
        except Exception:
            log.exception("Poll failed")

    async def run_once(self) -> None:
        ids = await self.store.all_mod_ids()
        try:
            details = await workshop.fetch_details(self.session, ids) if ids else {}
        except workshop.WorkshopError as exc:
            await self._workshop_failed(exc)
        else:
            await self._workshop_recovered()
            self.unreadable = [i for i in ids if i not in details]
            updated = 0
            for mod_id in ids:
                if mod_id in details and await self._handle_mod(details[mod_id]):
                    updated += 1
            self.last_success = time.time()
            # One line per poll, so a quiet log still shows the bot is checking and what it watches.
            log.info(
                "Checked %d mod(s): %d with a new version, %d unreadable, %d missing on the Workshop",
                len(ids),
                updated,
                len(self.unreadable),
                sum(1 for d in details.values() if not d.found),
            )
        self.heartbeat.parent.mkdir(parents=True, exist_ok=True)
        # The healthcheck reads the current interval, so a long backoff does not look like a hang.
        self.heartbeat.write_text(str(self.interval_minutes))

    async def _workshop_failed(self, exc: workshop.WorkshopError) -> None:
        now = time.time()
        self.failures += 1
        self.last_error = str(exc)
        if self.failing_since is None:
            self.failing_since = now
        self._set_interval(backoff_minutes(self.base_interval, self.failures))
        log.warning(
            "Skipping this poll (%d failure(s) in a row, next try in %d min): %s",
            self.failures,
            self.interval_minutes,
            exc,
        )
        if not self.outage_notified and now - self.failing_since >= OUTAGE_NOTICE_SECONDS:
            self.outage_notified = True
            await self._broadcast(workshop_down_message(int(self.failing_since)))

    async def _workshop_recovered(self) -> None:
        if not self.failures:
            return
        log.info("Workshop answered again after %d failed poll(s)", self.failures)
        if self.outage_notified:
            await self._broadcast(workshop_back_message())
        self.failures = 0
        self.failing_since = None
        self.outage_notified = False
        self._set_interval(self.base_interval)

    def _set_interval(self, minutes: int) -> None:
        if minutes != self.interval_minutes:
            self.interval_minutes = minutes
            self._loop.change_interval(minutes=minutes)

    async def _broadcast(self, content: str) -> None:
        for guild_id, channel_id in await self.store.notification_channels():
            try:
                await self._send(channel_id, guild_id, content=content)
            except Exception:
                log.exception("Could not post Workshop status to guild %s", guild_id)

    async def _handle_mod(self, details: workshop.ModDetails) -> bool:
        """Notifies the servers watching the mod if needed. True if the mod has a new version."""
        subs = await self.store.subscriptions(details.id)

        if not details.found:
            for sub in subs:
                if sub.missing:
                    continue
                try:
                    await self._send(sub.channel_id, sub.guild_id, content=missing_message(sub.title, details.id))
                except Exception:
                    log.exception("Could not warn guild %s about missing mod %s", sub.guild_id, details.id)
                    return False
            await self.store.set_missing(details.id, True)
            return False

        # Reforger mods are versioned: any change of the current version is an update,
        # including a rollback when the author deletes the newest version.
        due = [s for s in subs if details.version != s.version]
        if not due:
            if any(s.missing for s in subs):
                await self.store.set_missing(details.id, False)
            return False

        log.info(
            "Mod %s (%s) is now at version %s, notifying %d guild(s)", details.id, details.title, details.version, len(due)
        )
        for sub in due:
            sources = await self.store.sources(sub.guild_id, details.id)
            required_by = await self.store.required_by(sub.guild_id, details.id)
            embed = build_update_embed(details, sub.version, sources, sub.file_size, required_by)
            try:
                await self._send(
                    sub.channel_id,
                    sub.guild_id,
                    content=sub.notify_message,
                    embed=embed,
                    allowed_mentions=UPDATE_MENTIONS,
                )
            except Exception:
                # Transient failure: leave the stored version alone so the next poll retries.
                log.exception("Could not notify guild %s about mod %s", sub.guild_id, details.id)
                continue
            await self.store.record_update(
                sub.guild_id, details.id, details.title, details.version, details.file_size or None
            )
        await self._refresh_dependencies(details, [s.guild_id for s in due])
        return True

    async def _refresh_dependencies(self, details: workshop.ModDetails, guild_ids: list[int]) -> None:
        """A new version can add dependencies; watch them in every server that watches the updated mod."""
        if not details.dependencies:
            return
        for guild_id in guild_ids:
            try:
                result = await watch_dependencies(self.store, self.session, guild_id, [details])
                if result.added:
                    log.info("Mod %s now requires %d new mod(s) for guild %s", details.id, len(result.added), guild_id)
                    channel_id = await self.store.get_channel(guild_id)
                    await self._send(channel_id, guild_id, content=dependencies_message(details.title, result.added))
            except Exception:
                log.exception("Could not refresh dependencies of mod %s for guild %s", details.id, guild_id)

    async def _send(self, channel_id: int | None, guild_id: int, **kwargs) -> None:
        """Permanent problems (no channel set, channel gone, no permission) are logged and swallowed;
        anything else propagates so the caller can retry on the next poll."""
        if channel_id is None:
            log.info("No notification channel set for guild %s, skipping message", guild_id)
            return
        channel = self.client.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.client.fetch_channel(channel_id)
            except (discord.NotFound, discord.Forbidden):
                log.warning("Channel %s is not accessible", channel_id)
                return
        try:
            await channel.send(**kwargs)
        except discord.Forbidden:
            log.warning("Missing permission to post in channel %s", channel_id)
