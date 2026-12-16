from datetime import datetime, timezone

import discord

from .workshop import ModDetails, workshop_url

MAX_NOTE = 1500


def format_size(num_bytes: int) -> str:
    value = float(num_bytes)
    for unit in ("B", "KB", "MB"):
        if abs(value) < 1024:
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


def describe_size(size: int, previous: int | None) -> str:
    """Current size, plus the change when the previous size is known and differs."""
    text = format_size(size)
    if previous and previous != size:
        delta = size - previous
        text += f" ({'+' if delta > 0 else '-'}{format_size(abs(delta))})"
    return text


def build_update_embed(
    details: ModDetails,
    previous_version: str | None = None,
    sources: list[str] | None = None,
    previous_size: int | None = None,
    required_by: list[str] | None = None,
) -> discord.Embed:
    note = details.changelog
    if len(note) > MAX_NOTE:
        note = note[: MAX_NOTE - 1].rstrip() + "…"
    embed = discord.Embed(
        title=f"Mod updated: {details.title}",
        url=workshop_url(details.id),
        description=note or None,
        colour=discord.Colour.blurple(),
        timestamp=datetime.fromtimestamp(details.time_updated, tz=timezone.utc) if details.time_updated else None,
    )
    version = f"{previous_version} → {details.version}" if previous_version else details.version
    embed.add_field(name="Version", value=version[:1024])
    if details.file_size:
        embed.add_field(name="Size", value=describe_size(details.file_size, previous_size))
    if details.game_version:
        embed.add_field(name="Game version", value=details.game_version)
    if sources:
        embed.add_field(name="List" if len(sources) == 1 else "Lists", value=", ".join(sources)[:1024], inline=False)
    if required_by:
        embed.add_field(name="Required by", value=", ".join(required_by)[:1024], inline=False)
    if details.preview_url:
        embed.set_thumbnail(url=details.preview_url)
    embed.set_footer(text=f"Mod ID {details.id}" + (f" · by {details.author}" if details.author else ""))
    return embed


def missing_message(title: str, mod_id: str) -> str:
    return (
        f"⚠️ Workshop mod **{title}** (`{mod_id}`) can no longer be found. It was removed, hidden or blocked. "
        "I keep watching it; use `/watch remove` to stop."
    )


def dependencies_message(title: str, added: list[ModDetails]) -> str:
    names = ", ".join(f"[{d.title}](<{workshop_url(d.id)}>)" for d in added)
    if len(names) > 1700:
        names = names[:1700].rsplit(", ", 1)[0] + ", …"
    return f"ℹ️ **{title}** now requires {len(added)} more mod(s), I am watching them too: {names}"


def workshop_down_message(since: int) -> str:
    return (
        f"⚠️ The Reforger Workshop has not answered since <t:{since}:R>, so I can't check for mod updates. "
        "I keep retrying and will post here when it works again."
    )


def workshop_back_message() -> str:
    return "✅ The Reforger Workshop is answering again. Updates that happened in the meantime follow now."
