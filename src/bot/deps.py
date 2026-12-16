from dataclasses import dataclass, field

import aiohttp

from . import workshop
from .store import Store

# Upper bound on Workshop pages read while following dependencies of one request.
MAX_DEPENDENCY_LOOKUPS = 300


@dataclass
class DependencyResult:
    added: list[workshop.ModDetails] = field(default_factory=list)
    """Dependencies that were not watched before and are now."""
    not_found: list[workshop.Dependency] = field(default_factory=list)
    """Dependencies the Workshop does not have (removed, hidden or blocked)."""
    unreadable: list[workshop.Dependency] = field(default_factory=list)
    """Dependencies whose page could not be read (or the lookup limit was hit), so they are not watched."""


async def watch_dependencies(
    store: Store,
    session: aiohttp.ClientSession,
    guild_id: int,
    roots: list[workshop.ModDetails],
    max_lookups: int = MAX_DEPENDENCY_LOOKUPS,
) -> DependencyResult:
    """Watch every (transitive) dependency of the roots, with the current version as baseline.

    Each page lists the dependencies of the mod's current version, so only dependencies that are
    not watched yet need a page request. Dependencies that are already watched are not followed
    further: their own dependencies were handled when they were added or last updated."""
    result = DependencyResult()
    watched = await store.guild_mod_ids(guild_id)
    seen = {r.id for r in roots}
    queue = list(roots)
    lookups = 0
    while queue:
        mod = queue.pop(0)
        for dep in mod.dependencies:
            if dep.id in watched:
                await store.add_dependency(guild_id, dep.id, mod.id)
                continue
            if dep.id in seen:
                continue
            seen.add(dep.id)
            if lookups >= max_lookups:
                result.unreadable.append(dep)
                continue
            lookups += 1
            try:
                details = await workshop.fetch_mod(session, dep.id)
            except workshop.WorkshopError:
                result.unreadable.append(dep)
                continue
            if not details.found:
                result.not_found.append(dep)
                continue
            await store.add_mod(guild_id, dep.id, details.title, details.version, details.file_size or None)
            await store.add_dependency(guild_id, dep.id, mod.id)
            watched.add(dep.id)
            result.added.append(details)
            queue.append(details)
    return result


def describe_result(result: DependencyResult, limit: int = 1500) -> str:
    """Lines for a command reply; empty when there is nothing to say."""
    lines = []
    if result.added:
        names = ", ".join(f"**{d.title}**" for d in result.added)
        if len(names) > limit:
            names = names[:limit].rsplit(", ", 1)[0] + ", …"
        lines.append(f"Also watching {len(result.added)} required mod(s): {names}")
    if result.not_found:
        names = ", ".join(f"{d.name} (`{d.id}`)" for d in result.not_found[:10])
        lines.append(f"Required but not available on the Workshop: {names}")
    if result.unreadable:
        lines.append(
            f"Could not read the Workshop page of {len(result.unreadable)} required mod(s), "
            "run `/watch deps` later to try again."
        )
    return "\n".join(lines)
