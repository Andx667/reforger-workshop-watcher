import re
from pathlib import Path

import aiohttp
import discord
from discord import app_commands

from . import REPO_URL, workshop
from .deps import describe_result, watch_dependencies
from .modlist import ModListError, parse_mod_list
from .poller import Poller
from .store import Store, WatchedMod


MAX_LIST_BYTES = 2_000_000
MAX_MESSAGE_LENGTH = 500
ROLE_MENTION = re.compile(r"<@&(\d+)>")
REQUIRED_PERMISSIONS = {"view_channel": "View Channel", "send_messages": "Send Messages", "embed_links": "Embed Links"}


def missing_permissions(channel: discord.abc.GuildChannel, member: discord.Member) -> list[str]:
    perms = channel.permissions_for(member)
    return [label for name, label in REQUIRED_PERMISSIONS.items() if not getattr(perms, name)]


def permission_hint(channel: discord.abc.GuildChannel, guild: discord.Guild, missing: list[str]) -> str:
    """Bots cannot ask for channel permissions themselves, so tell the admin exactly what to change."""
    role = guild.self_role
    who = f"the **{role.name}** role" if role else guild.me.mention
    return (
        f"I am missing **{', '.join(missing)}** in {channel.mention}.\n"
        f"Open the channel settings → Permissions → add {who} and allow {', '.join(missing)}, "
        "then run this command again."
    )


def unpingable_roles(
    guild: discord.Guild, text: str | None, channel: discord.abc.GuildChannel | None = None
) -> list[str]:
    """Roles mentioned in text that the bot can name but not ping: the role is not mentionable
    and the bot lacks the Mention @everyone, @here, and All Roles permission."""
    if not text:
        return []
    perms = channel.permissions_for(guild.me) if channel else guild.me.guild_permissions
    if perms.mention_everyone:
        return []
    names = []
    for role_id in dict.fromkeys(int(i) for i in ROLE_MENTION.findall(text)):
        role = guild.get_role(role_id)
        if role is not None and not role.mentionable:
            names.append(role.name)
    return names


def ping_hint(roles: list[str], shown: int = 5) -> str:
    # Role names are up to 100 characters; list only a few so the reply stays within Discord's limits.
    names = ", ".join(roles[:shown])
    if len(roles) > shown:
        names += f" and {len(roles) - shown} more"
    return (
        f"⚠️ I can't ping **{names}**. In Server Settings → Roles, turn on "
        "*Allow anyone to @mention this role*, or give me the *Mention @everyone, @here, and All Roles* permission."
    )


def channel_health(guild: discord.Guild, channel_id: int | None) -> tuple[bool, str]:
    """Whether update notifications can be delivered, and a line saying why (not)."""
    if channel_id is None:
        return False, "⚠️ Not set, use `/watch channel`"
    channel = guild.get_channel(channel_id)
    if channel is None:
        return False, f"⚠️ <#{channel_id}> no longer exists or I can't see it"
    missing = missing_permissions(channel, guild.me)
    if missing:
        return False, f"⚠️ {channel.mention}: I am missing {', '.join(missing)}"
    return True, f"✅ {channel.mention}"


def build_status_embed(
    poller: Poller,
    guild: discord.Guild,
    channel_id: int | None,
    mod_count: int,
    missing: list[WatchedMod],
    notify_message: str | None = None,
) -> discord.Embed:
    channel_ok, channel_text = channel_health(guild, channel_id)
    channel = guild.get_channel(channel_id) if channel_id is not None else None
    unpingable = unpingable_roles(guild, notify_message, channel)
    healthy = channel_ok and not poller.failures and not missing and not unpingable
    embed = discord.Embed(
        title="Watcher status", colour=discord.Colour.green() if healthy else discord.Colour.orange()
    )
    embed.add_field(
        name="Last successful check",
        value=f"<t:{int(poller.last_success)}:R>" if poller.last_success else "None since the bot started",
    )
    next_poll = poller.next_poll
    embed.add_field(
        name="Next check",
        value=f"<t:{int(next_poll)}:R>, every {poller.interval_minutes} min" if next_poll else "Not scheduled",
    )
    if poller.failures:
        workshop_text = (
            f"⚠️ Failing since <t:{int(poller.failing_since)}:R> ({poller.failures} attempt(s) in a row), "
            f"retrying with a longer interval\n`{poller.last_error}`"
        )
    else:
        workshop_text = "✅ Answering"
        if poller.unreadable:
            workshop_text += f", but {len(poller.unreadable)} mod page(s) could not be read in the last check"
    embed.add_field(name="Workshop", value=workshop_text[:1024], inline=False)
    embed.add_field(name="Notification channel", value=channel_text, inline=False)
    if notify_message:
        message_text = notify_message if not unpingable else f"{notify_message}\n{ping_hint(unpingable)}"
        embed.add_field(name="Update message", value=message_text[:1024], inline=False)
    embed.add_field(name="Watched mods", value=str(mod_count))
    if missing:
        lines = "\n".join(f"- [{m.title}]({workshop.workshop_url(m.mod_id)}) (`{m.mod_id}`)" for m in missing)
        if len(lines) > 1024:
            lines = lines[:1020].rsplit("\n", 1)[0] + "\n…"
        embed.add_field(name=f"Removed or hidden on the Workshop ({len(missing)})", value=lines, inline=False)
    embed.set_footer(text=f"Source, issues and docs: {REPO_URL}")
    return embed


# View Channel + Send Messages + Embed Links
INVITE_PERMISSIONS = discord.Permissions(view_channel=True, send_messages=True, embed_links=True)


def invite_url(client_id: int) -> str:
    return discord.utils.oauth_url(
        client_id, permissions=INVITE_PERMISSIONS, scopes=("bot", "applications.commands")
    )


def not_a_member_message(client_id: int) -> str:
    """Commands can be installed without the bot joining the server (an invite with only the
    applications.commands scope). The bot then knows nothing about the server's channels."""
    return (
        "I am not a member of this server, so I can't see its channels or post updates. "
        "The invite link probably only had the `applications.commands` scope. "
        f"Invite me again with this link, which adds the `bot` scope:\n<{invite_url(client_id)}>"
    )


def _list_name(filename: str) -> str:
    return Path(filename).stem[:100] or "mod list"


class WatchGroup(app_commands.Group):
    def __init__(self, store: Store, session: aiohttp.ClientSession, poller: Poller):
        super().__init__(
            name="watch",
            description="Manage the watched Reforger Workshop mods",
            guild_only=True,
            default_permissions=discord.Permissions(manage_guild=True),
        )
        self.store = store
        self.session = session
        self.poller = poller

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        # Runs before the arguments are converted, so a channel option can't fail first.
        if interaction.client.get_guild(interaction.guild_id) is None:
            await interaction.response.send_message(
                not_a_member_message(interaction.client.application_id), ephemeral=True
            )
            return False
        return True

    async def on_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
        if isinstance(error, app_commands.TransformerError) and error.type == discord.AppCommandOptionType.channel:
            text = "I can't see that channel. Check that I have *View Channel* there, then try again."
        elif isinstance(error, app_commands.CheckFailure):
            return  # interaction_check already answered
        else:
            text = "Something went wrong, the error is in the bot's log."
        if interaction.response.is_done():
            await interaction.followup.send(text, ephemeral=True)
        else:
            await interaction.response.send_message(text, ephemeral=True)

    @app_commands.command(description="Start watching a Reforger Workshop mod (link or ID)")
    @app_commands.describe(mod="Workshop link or 16-digit mod ID", dependencies="Also watch the mod's dependencies (default: yes)")
    async def add(self, interaction: discord.Interaction, mod: str, dependencies: bool = True):
        await interaction.response.defer(ephemeral=True)
        mod_id = workshop.parse_mod_id(mod)
        if mod_id is None:
            await interaction.followup.send("That is not a Reforger Workshop link or mod ID (16 hex digits).")
            return
        try:
            details = await workshop.fetch_mod(self.session, mod_id)
        except workshop.WorkshopError:
            await interaction.followup.send("The Workshop did not answer, try again in a minute.")
            return
        if not details.found:
            await interaction.followup.send(f"No Workshop mod with ID `{mod_id}` found.")
            return
        # Baseline is the current version, so adding a mod never triggers a notification.
        added = await self.store.add_mod(
            interaction.guild_id, mod_id, details.title, details.version, details.file_size or None
        )
        if not added:
            await interaction.followup.send(f"Already watching **{details.title}**.")
            return
        message = f"Now watching **{details.title}** {details.version} ({workshop.workshop_url(mod_id)})."
        if dependencies:
            message += await self._add_dependencies(interaction.guild_id, [details])
        if await self.store.get_channel(interaction.guild_id) is None:
            message += "\nNo notification channel is set yet, use `/watch channel`."
        await interaction.followup.send(message)

    @app_commands.command(name="import", description="Watch all mods of a JSON mod list, e.g. a server config.json")
    @app_commands.describe(
        file="JSON file: a server config.json, or a list of mods or mod IDs",
        name="Name shown in update notifications for mods from this list (default: the file name)",
        dependencies="Also watch dependencies missing from the list (default: yes)",
    )
    async def import_(
        self,
        interaction: discord.Interaction,
        file: discord.Attachment,
        name: app_commands.Range[str, 1, 100] | None = None,
        dependencies: bool = True,
    ):
        await interaction.response.defer(ephemeral=True)
        if file.size > MAX_LIST_BYTES:
            await interaction.followup.send("That file is too large for a mod list.")
            return
        text = (await file.read()).decode("utf-8-sig", errors="replace")
        try:
            listed, invalid = parse_mod_list(text)
        except ModListError as exc:
            await interaction.followup.send(str(exc))
            return
        if not listed:
            await interaction.followup.send("No mod IDs found in that file.")
            return
        source = (name or "").strip() or _list_name(file.filename)
        try:
            details = await workshop.fetch_details(self.session, [m.id for m in listed])
        except workshop.WorkshopError:
            await interaction.followup.send("The Workshop did not answer, try again in a minute.")
            return
        added, existing, missing, unreadable = 0, 0, [], []
        for mod in listed:
            d = details.get(mod.id)
            if d is None:
                unreadable.append(mod)
                continue
            if not d.found:
                missing.append(mod)
                continue
            if await self.store.add_mod(interaction.guild_id, mod.id, d.title, d.version, d.file_size or None):
                added += 1
            else:
                existing += 1
            await self.store.add_source(interaction.guild_id, mod.id, source)
        message = f"Imported **{source}**: {added} new mods, {existing} were already watched."
        if missing:
            message += "\nNot found on the Workshop: " + _names(missing)
        if unreadable:
            message += "\nCould not read the Workshop page of: " + _names(unreadable) + ". Run the import again later."
        if invalid:
            message += f"\nSkipped {len(invalid)} entr{'y' if len(invalid) == 1 else 'ies'} without a valid mod ID."
        if dependencies:
            roots = [d for d in details.values() if d.found]
            message += await self._add_dependencies(interaction.guild_id, roots)
        if await self.store.get_channel(interaction.guild_id) is None:
            message += "\nNo notification channel is set yet, use `/watch channel`."
        await interaction.followup.send(message[:2000])

    @app_commands.command(description="Re-check the dependencies of all watched mods and watch missing ones")
    async def deps(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        ids = sorted(await self.store.guild_mod_ids(interaction.guild_id))
        if not ids:
            await interaction.followup.send("No mods watched yet. Use `/watch add`.")
            return
        try:
            details = await workshop.fetch_details(self.session, ids)
        except workshop.WorkshopError:
            await interaction.followup.send("The Workshop did not answer, try again in a minute.")
            return
        roots = [d for d in details.values() if d.found]
        extra = await self._add_dependencies(interaction.guild_id, roots)
        unread = len(ids) - len(details)
        if unread:
            extra += f"\nCould not read the Workshop page of {unread} watched mod(s), their dependencies were not checked."
        await interaction.followup.send(f"Checked {len(ids)} mods." + (extra or "\nAll dependencies are watched."))

    async def _add_dependencies(self, guild_id: int, roots: list[workshop.ModDetails]) -> str:
        """Watch the dependencies of the roots; returns text to append to the reply."""
        text = describe_result(await watch_dependencies(self.store, self.session, guild_id, roots))
        return f"\n{text}" if text else ""

    @app_commands.command(description="Stop watching a Reforger Workshop mod")
    @app_commands.describe(mod="Mod to remove")
    async def remove(self, interaction: discord.Interaction, mod: str):
        mod_id = workshop.parse_mod_id(mod)
        removed = mod_id is not None and await self.store.remove_mod(interaction.guild_id, mod_id)
        text = f"Stopped watching `{mod_id}`." if removed else "That mod is not on the watch list."
        await interaction.response.send_message(text, ephemeral=True)

    @remove.autocomplete("mod")
    async def remove_autocomplete(self, interaction: discord.Interaction, current: str):
        mods = await self.store.list_mods(interaction.guild_id)
        needle = current.lower()
        return [
            app_commands.Choice(name=f"{m.title} ({m.mod_id})"[:100], value=m.mod_id)
            for m in mods
            if needle in m.title.lower() or needle in m.mod_id.lower()
        ][:25]

    @app_commands.command(name="list", description="Show the watched mods")
    async def list_(self, interaction: discord.Interaction):
        mods = await self.store.list_mods(interaction.guild_id)
        channel_id = await self.store.get_channel(interaction.guild_id)
        if not mods:
            await interaction.response.send_message("No mods watched yet. Use `/watch add`.", ephemeral=True)
            return
        lines = [f"- [{m.title}]({workshop.workshop_url(m.mod_id)}) {m.version} (`{m.mod_id}`)" for m in mods]
        description = "\n".join(lines)
        if len(description) > 3900:
            description = description[:3900].rsplit("\n", 1)[0] + "\n…"
        embed = discord.Embed(title=f"Watching {len(mods)} mods", description=description)
        embed.add_field(name="Notification channel", value="not set" if channel_id is None else f"<#{channel_id}>")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(description="Set the channel for update notifications")
    @app_commands.describe(channel="Channel to post in")
    async def channel(self, interaction: discord.Interaction, channel: discord.TextChannel):
        missing = missing_permissions(channel, interaction.guild.me)
        if missing:
            await interaction.response.send_message(permission_hint(channel, interaction.guild, missing), ephemeral=True)
            return
        await self.store.set_channel(interaction.guild_id, channel.id)
        await interaction.response.send_message(f"Updates will be posted in {channel.mention}.", ephemeral=True)

    @app_commands.command(description="Set text posted with each update, e.g. a role to ping")
    @app_commands.describe(text="Text above each update notification, e.g. @Modders. Leave empty to remove it")
    async def message(
        self,
        interaction: discord.Interaction,
        text: app_commands.Range[str, 1, MAX_MESSAGE_LENGTH] | None = None,
    ):
        text = text.strip() if text else None
        await self.store.set_message(interaction.guild_id, text or None)
        if not text:
            await interaction.response.send_message("Updates will be posted without a message.", ephemeral=True)
            return
        reply = f"Updates will be posted with this message:\n{text}"
        channel_id = await self.store.get_channel(interaction.guild_id)
        channel = interaction.guild.get_channel(channel_id) if channel_id is not None else None
        unpingable = unpingable_roles(interaction.guild, text, channel)
        if unpingable:
            reply += f"\n{ping_hint(unpingable)}"
        # Echo the text without pinging anyone.
        await interaction.response.send_message(
            reply, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
        )

    @app_commands.command(description="Check that updates can be detected and delivered")
    async def status(self, interaction: discord.Interaction):
        mods = await self.store.list_mods(interaction.guild_id)
        missing = await self.store.missing_mods(interaction.guild_id)
        channel_id = await self.store.get_channel(interaction.guild_id)
        notify_message = await self.store.get_message(interaction.guild_id)
        embed = build_status_embed(self.poller, interaction.guild, channel_id, len(mods), missing, notify_message)
        await interaction.response.send_message(embed=embed, ephemeral=True)


def _names(mods, shown: int = 10) -> str:
    text = ", ".join(f"{m.name} (`{m.id}`)" if m.name else f"`{m.id}`" for m in mods[:shown])
    return text + (f" and {len(mods) - shown} more" if len(mods) > shown else "")
