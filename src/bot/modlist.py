"""Mod lists for /watch import.

Accepted JSON shapes:
- an Arma Reforger server config: {"game": {"mods": [{"modId": "...", "name": "...", "version": "..."}, ...]}}
- an object with a "mods" list: {"mods": [...]}
- a bare list of mod objects, of ids, or of Workshop links

Mod objects may use the key "modId" (as the server config does) or "id". Other keys are ignored.
"""

import json
from dataclasses import dataclass

from .workshop import parse_mod_id


class ModListError(ValueError):
    pass


@dataclass(frozen=True)
class ListedMod:
    id: str
    name: str | None = None


def _entries(data) -> list:
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        game = data.get("game")
        if isinstance(game, dict) and isinstance(game.get("mods"), list):
            return game["mods"]
        if isinstance(data.get("mods"), list):
            return data["mods"]
    raise ModListError('No mod list found. Expected a server config with "game.mods", a "mods" list, or a list.')


def parse_mod_list(text: str) -> tuple[list[ListedMod], list[str]]:
    """The mods of a JSON mod list in file order, without duplicates, and the entries that are not mods."""
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise ModListError(f"That file is not valid JSON: {exc}") from exc
    mods: dict[str, ListedMod] = {}
    invalid: list[str] = []
    for entry in _entries(data):
        if isinstance(entry, str):
            raw, name = entry, None
        elif isinstance(entry, dict):
            raw = entry.get("modId") or entry.get("id") or ""
            name = entry.get("name") if isinstance(entry.get("name"), str) else None
        else:
            invalid.append(str(entry)[:40])
            continue
        mod_id = parse_mod_id(str(raw))
        if mod_id is None:
            invalid.append(name or str(raw)[:40] or "(entry without id)")
            continue
        mods.setdefault(mod_id, ListedMod(mod_id, name))
    return list(mods.values()), invalid
