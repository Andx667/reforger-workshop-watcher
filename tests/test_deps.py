import asyncio

from bot import workshop
from bot.deps import describe_result, watch_dependencies
from bot.store import Store
from helpers import details


def fake_pages(monkeypatch, graph, missing=(), unreadable=(), calls=None):
    """graph maps a mod id to the ids it depends on."""

    async def fake_fetch_mod(session, mod_id, cache_buster=None):
        if calls is not None:
            calls.append(mod_id)
        if mod_id in unreadable:
            raise workshop.WorkshopError("HTTP 502")
        if mod_id in missing:
            return workshop.not_found(mod_id)
        return details(mod_id, "1.0.0", title=f"Mod {mod_id}", deps=graph.get(mod_id, ()))

    monkeypatch.setattr(workshop, "fetch_mod", fake_fetch_mod)


def root(mod_id, deps):
    return details(mod_id, "1.0.0", title=f"Mod {mod_id}", deps=deps)


def test_follows_transitive_dependencies_and_cycles(tmp_path, monkeypatch):
    async def scenario():
        calls = []
        # A -> B -> C -> A (cycle), A -> D (missing), B -> E (unreadable)
        fake_pages(monkeypatch, {"B": ["C", "E"], "C": ["A"]}, missing={"D"}, unreadable={"E"}, calls=calls)
        store = await Store.open(tmp_path / "db.sqlite")
        await store.add_mod(10, "A", "Mod A", "1.0.0")
        result = await watch_dependencies(store, None, 10, [root("A", ["B", "D"])])

        assert [d.id for d in result.added] == ["B", "C"]
        assert [d.id for d in result.not_found] == ["D"]
        assert [d.id for d in result.unreadable] == ["E"]
        assert sorted(calls) == ["B", "C", "D", "E"]  # each page read once, the root not at all
        assert await store.guild_mod_ids(10) == {"A", "B", "C"}
        assert await store.required_by(10, "B") == ["Mod A"]
        assert await store.required_by(10, "A") == ["Mod C"]
        assert await store.guild_mod_ids(20) == set()  # other servers untouched

        text = describe_result(result)
        assert "**Mod B**" in text and "Mod D (`D`)" in text and "1 required mod(s)" in text
        await store.close()

    asyncio.run(scenario())


def test_watched_dependencies_need_no_requests(tmp_path, monkeypatch):
    async def scenario():
        calls = []
        fake_pages(monkeypatch, {}, calls=calls)
        store = await Store.open(tmp_path / "db.sqlite")
        await store.add_mod(10, "A", "Mod A", "1.0.0")
        await store.add_mod(10, "B", "Mod B", "1.0.0")
        result = await watch_dependencies(store, None, 10, [root("A", ["B"])])
        assert calls == []
        assert describe_result(result) == ""
        assert await store.required_by(10, "B") == ["Mod A"]

        await store.remove_mod(10, "A")
        assert await store.required_by(10, "B") == []
        await store.close()

    asyncio.run(scenario())


def test_lookup_limit(tmp_path, monkeypatch):
    async def scenario():
        fake_pages(monkeypatch, {})
        store = await Store.open(tmp_path / "db.sqlite")
        result = await watch_dependencies(store, None, 10, [root("A", ["B", "C", "D"])], max_lookups=2)
        assert [d.id for d in result.added] == ["B", "C"]
        assert [d.id for d in result.unreadable] == ["D"]
        assert "/watch deps" in describe_result(result)
        await store.close()

    asyncio.run(scenario())
