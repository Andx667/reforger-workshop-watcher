import asyncio
import logging

import discord

from bot import workshop
from bot.poller import OUTAGE_NOTICE_SECONDS, Poller
from bot.store import Store
from helpers import FakeChannel, FakeClient, details

MOD = "AAAAAAAAAAAAAAAA"


def serve(monkeypatch, state):
    """fetch_details returns state["details"] for every id, or raises state["error"]."""

    async def fake_details(session, ids):
        if state.get("error"):
            raise state["error"]
        return {i: state["details"] for i in ids if i not in state.get("unreadable", ())}

    monkeypatch.setattr(workshop, "fetch_details", fake_details)


async def setup(tmp_path, channels, version="1.0.0", size=None):
    store = await Store.open(tmp_path / "db.sqlite")
    await store.set_channel(10, 99)
    await store.add_mod(10, MOD, "Cool Mod", version, size)
    return store, Poller(FakeClient(channels), store, None, 10, tmp_path / "hb")


def test_notifies_once_per_version(tmp_path, monkeypatch):
    async def scenario():
        channel = FakeChannel()
        state = {"details": details(MOD, "1.0.0", changelog="notes")}
        serve(monkeypatch, state)
        store, poller = await setup(tmp_path, {99: channel})

        await poller.run_once()
        assert channel.sent == []  # baseline, nothing new

        state["details"] = details(MOD, "1.1.0", changelog="notes")
        await poller.run_once()
        await poller.run_once()
        assert len(channel.sent) == 1
        embed = channel.sent[0]["embed"]
        assert embed.description == "notes"
        assert embed.fields[0].value == "1.0.0 → 1.1.0"
        assert channel.sent[0]["content"] is None

        await store.set_message(10, "<@&5> update!")
        state["details"] = details(MOD, "1.0.0")  # the author deleted 1.1.0
        await poller.run_once()
        assert channel.sent[1]["content"] == "<@&5> update!"
        assert channel.sent[1]["embed"].fields[0].value == "1.1.0 → 1.0.0"
        assert channel.sent[1]["allowed_mentions"].everyone is False
        assert (tmp_path / "hb").exists()
        await store.close()

    asyncio.run(scenario())


def test_update_shows_size_change(tmp_path, monkeypatch):
    async def scenario():
        channel = FakeChannel()
        serve(monkeypatch, {"details": details(MOD, "2.0.0", size=int(1.5 * 1024**3))})
        store, poller = await setup(tmp_path, {99: channel}, size=300 * 1024**2)

        await poller.run_once()
        fields = {f.name: f.value for f in channel.sent[0]["embed"].fields}
        assert fields["Size"] == "1.5 GB (+1.2 GB)"
        assert (await store.subscriptions(MOD))[0].file_size == int(1.5 * 1024**3)
        await store.close()

    asyncio.run(scenario())


def test_transient_failure_retries(tmp_path, monkeypatch):
    async def scenario():
        channel = FakeChannel(fail=RuntimeError("boom"))
        serve(monkeypatch, {"details": details(MOD, "2.0.0")})
        store, poller = await setup(tmp_path, {99: channel})

        await poller.run_once()
        assert (await store.subscriptions(MOD))[0].version == "1.0.0"  # not advanced

        channel.fail = None
        await poller.run_once()
        assert len(channel.sent) == 1
        assert (await store.subscriptions(MOD))[0].version == "2.0.0"
        await store.close()

    asyncio.run(scenario())


def test_forbidden_is_swallowed_and_advances(tmp_path, monkeypatch):
    async def scenario():
        class Resp:
            status = 403
            reason = "Forbidden"

        serve(monkeypatch, {"details": details(MOD, "2.0.0")})
        store, poller = await setup(tmp_path, {99: FakeChannel(fail=discord.Forbidden(Resp(), "no"))})
        await poller.run_once()
        assert (await store.subscriptions(MOD))[0].version == "2.0.0"
        await store.close()

    asyncio.run(scenario())


def test_missing_mod_warns_once_and_recovers(tmp_path, monkeypatch):
    async def scenario():
        channel = FakeChannel()
        state = {"details": details(MOD, found=False)}
        serve(monkeypatch, state)
        store, poller = await setup(tmp_path, {99: channel})

        await poller.run_once()
        await poller.run_once()
        assert len(channel.sent) == 1
        assert "can no longer be found" in channel.sent[0]["content"]
        assert [m.mod_id for m in await store.missing_mods(10)] == [MOD]

        state["details"] = details(MOD, "1.0.0")
        await poller.run_once()
        assert await store.missing_mods(10) == []
        await store.close()

    asyncio.run(scenario())


def test_unreadable_page_is_skipped(tmp_path, monkeypatch):
    async def scenario():
        channel = FakeChannel()
        serve(monkeypatch, {"details": details(MOD, "2.0.0"), "unreadable": {MOD}})
        store, poller = await setup(tmp_path, {99: channel})
        await poller.run_once()
        assert channel.sent == [] and poller.failures == 0
        assert poller.unreadable == [MOD]
        assert (await store.subscriptions(MOD))[0].version == "1.0.0"
        await store.close()

    asyncio.run(scenario())


def test_update_names_source_lists(tmp_path, monkeypatch):
    async def scenario():
        channel = FakeChannel()
        serve(monkeypatch, {"details": details(MOD, "2.0.0")})
        store, poller = await setup(tmp_path, {99: channel})
        await store.add_source(10, MOD, "Server B")
        await store.add_source(10, MOD, "Server A")
        await store.add_source(10, MOD, "Server A")

        await poller.run_once()
        fields = {f.name: f.value for f in channel.sent[0]["embed"].fields}
        assert fields["Lists"] == "Server A, Server B"
        await store.remove_mod(10, MOD)
        assert await store.sources(10, MOD) == []
        await store.close()

    asyncio.run(scenario())


def test_workshop_outage_backs_off_and_notifies_once(tmp_path, monkeypatch):
    async def scenario():
        watching, idle = FakeChannel(), FakeChannel()
        state = {"details": details(MOD, "1.0.0"), "error": workshop.WorkshopError("Workshop returned HTTP 503")}
        serve(monkeypatch, state)
        store, poller = await setup(tmp_path, {99: watching, 98: idle})
        await store.set_channel(20, 98)  # watches nothing, so gets no notices

        intervals = []
        for _ in range(5):
            await poller.run_once()
            intervals.append(poller.interval_minutes)
        assert intervals == [10, 20, 40, 60, 60]
        assert (tmp_path / "hb").read_text() == "60"
        assert watching.sent == []  # not down long enough yet

        poller.failing_since -= OUTAGE_NOTICE_SECONDS
        await poller.run_once()
        await poller.run_once()
        assert len(watching.sent) == 1
        assert "has not answered" in watching.sent[0]["content"]

        state["error"] = None
        await poller.run_once()
        assert len(watching.sent) == 2
        assert "answering again" in watching.sent[1]["content"]
        assert poller.interval_minutes == 10
        assert (tmp_path / "hb").read_text() == "10"
        assert idle.sent == []
        await store.close()

    asyncio.run(scenario())


def test_short_outage_is_silent(tmp_path, monkeypatch):
    async def scenario():
        channel = FakeChannel()
        state = {"details": details(MOD, "1.0.0"), "error": workshop.WorkshopError("timeout")}
        serve(monkeypatch, state)
        store, poller = await setup(tmp_path, {99: channel})
        await poller.run_once()
        state["error"] = None
        await poller.run_once()
        assert channel.sent == []
        assert poller.failures == 0 and poller.interval_minutes == 10
        await store.close()

    asyncio.run(scenario())


def test_update_watches_new_dependencies(tmp_path, monkeypatch):
    async def scenario():
        channel = FakeChannel()
        state = {"details": details(MOD, "1.0.0")}
        serve(monkeypatch, state)
        pages = []

        async def fake_fetch_mod(session, mod_id, cache_buster=None):
            pages.append(mod_id)
            return details(mod_id, "0.5.0", title=f"Mod {mod_id}")

        monkeypatch.setattr(workshop, "fetch_mod", fake_fetch_mod)
        store, poller = await setup(tmp_path, {99: channel})

        state["details"] = details(MOD, "2.0.0", deps=["BBBBBBBBBBBBBBBB"])
        await poller.run_once()
        assert await store.guild_mod_ids(10) == {MOD, "BBBBBBBBBBBBBBBB"}
        assert len(channel.sent) == 2
        assert "now requires 1 more mod" in channel.sent[1]["content"]
        assert await store.required_by(10, "BBBBBBBBBBBBBBBB") == ["Cool Mod"]

        # Another version with the same dependency: no page request, no extra message.
        state["details"] = details(MOD, "2.1.0", deps=["BBBBBBBBBBBBBBBB"])
        pages.clear()
        await poller.run_once()
        assert pages == []
        assert len(channel.sent) == 3
        await store.close()

    asyncio.run(scenario())


def test_logs_a_summary_of_every_poll(tmp_path, monkeypatch, caplog):
    async def scenario():
        state = {"details": details(MOD, "1.1.0")}
        serve(monkeypatch, state)
        store, poller = await setup(tmp_path, {99: FakeChannel()})
        with caplog.at_level(logging.INFO, logger="bot.poller"):
            await poller.run_once()
            await poller.run_once()
        summaries = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Checked ")]
        assert summaries == [
            "Checked 1 mod(s): 1 with a new version, 0 unreadable, 0 missing on the Workshop",
            "Checked 1 mod(s): 0 with a new version, 0 unreadable, 0 missing on the Workshop",
        ]
        await store.close()

    asyncio.run(scenario())
