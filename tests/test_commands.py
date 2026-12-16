import asyncio

import discord
from discord import app_commands

from bot import workshop
from bot.commands import build_status_embed, channel_health, permission_hint, ping_hint, unpingable_roles
from bot.poller import Poller
from bot.store import Store, WatchedMod
from helpers import details


class FakeChannel:
    def __init__(self, channel_id, perms):
        self.mention = f"<#{channel_id}>"
        self.perms = perms

    def permissions_for(self, member):
        return self.perms


class FakeGuild:
    me = object()

    def __init__(self, channels):
        self.channels = channels

    def get_channel(self, channel_id):
        return self.channels.get(channel_id)


ALL_PERMS = discord.Permissions(view_channel=True, send_messages=True, embed_links=True)


def test_channel_health():
    guild = FakeGuild({1: FakeChannel(1, ALL_PERMS), 2: FakeChannel(2, discord.Permissions(view_channel=True))})
    assert channel_health(guild, None)[0] is False
    assert channel_health(guild, 1) == (True, "✅ <#1>")
    assert channel_health(guild, 2) == (False, "⚠️ <#2>: I am missing Send Messages, Embed Links")
    ok, text = channel_health(guild, 3)
    assert not ok and "no longer exists" in text


def test_status_embed_reports_problems(tmp_path, monkeypatch):
    async def scenario():
        state = {"down": True}

        async def fake_details(session, ids):
            if state["down"]:
                raise workshop.WorkshopError("Workshop returned HTTP 503")
            return {i: details(i) for i in ids}

        monkeypatch.setattr(workshop, "fetch_details", fake_details)
        store = await Store.open(tmp_path / "db.sqlite")
        await store.add_mod(10, "A", "Cool Mod", "1.0.0")
        poller = Poller(None, store, None, 10, tmp_path / "hb")
        guild = FakeGuild({99: FakeChannel(99, ALL_PERMS)})

        await poller.run_once()
        embed = build_status_embed(poller, guild, 99, 1, [WatchedMod("B", "Gone Mod")])
        fields = {f.name: f.value for f in embed.fields}
        assert embed.colour == discord.Colour.orange()
        assert fields["Last successful check"] == "None since the bot started"
        assert "HTTP 503" in fields["Workshop"]
        assert fields["Notification channel"] == "✅ <#99>"
        assert "Gone Mod" in fields["Removed or hidden on the Workshop (1)"]

        state["down"] = False
        await poller.run_once()
        embed = build_status_embed(poller, guild, 99, 1, [])
        fields = {f.name: f.value for f in embed.fields}
        assert embed.colour == discord.Colour.green()
        assert fields["Last successful check"].startswith("<t:")
        assert fields["Workshop"] == "✅ Answering"
        assert fields["Next check"] == "Not scheduled"  # loop is not running in tests
        await store.close()

    asyncio.run(scenario())


def test_missing_mods_lists_only_flagged(tmp_path):
    async def scenario():
        store = await Store.open(tmp_path / "db.sqlite")
        await store.add_mod(10, "A", "Here", "1.0.0")
        await store.add_mod(10, "B", "Gone", "2.0.0")
        await store.add_mod(20, "B", "Gone", "2.0.0")
        await store.set_missing("B", True)
        assert await store.missing_mods(10) == [WatchedMod("B", "Gone", "2.0.0")]
        await store.close()

    asyncio.run(scenario())


def test_permission_hint_names_missing_permissions_and_role():
    class Role:
        name = "reforger-workshop-watcher"

    class Guild:
        self_role = Role()

    text = permission_hint(FakeChannel(5, ALL_PERMS), Guild(), ["Embed Links"])
    assert "**Embed Links**" in text and "View Channel" not in text
    assert "**reforger-workshop-watcher** role" in text and "<#5>" in text


class FakeRole:
    def __init__(self, name, mentionable):
        self.name = name
        self.mentionable = mentionable


class FakeMember:
    def __init__(self, perms):
        self.guild_permissions = perms


class RoleGuild:
    def __init__(self, roles, perms):
        self.roles = roles
        self.me = FakeMember(perms)

    def get_role(self, role_id):
        return self.roles.get(role_id)


def test_unpingable_roles():
    roles = {1: FakeRole("Modders", False), 2: FakeRole("Open", True)}
    guild = RoleGuild(roles, discord.Permissions.none())
    assert unpingable_roles(guild, None) == []
    assert unpingable_roles(guild, "<@&1> <@&2> <@&1> <@&3> hi") == ["Modders"]
    # A channel's overrides decide, not the server-wide permission.
    channel = FakeChannel(5, discord.Permissions(mention_everyone=True))
    assert unpingable_roles(guild, "<@&1>", channel) == []
    assert unpingable_roles(RoleGuild(roles, discord.Permissions(mention_everyone=True)), "<@&1>") == []


def test_message_is_stored(tmp_path):
    async def scenario():
        store = await Store.open(tmp_path / "db.sqlite")
        await store.set_channel(10, 99)
        assert await store.get_message(10) is None
        await store.set_message(10, "<@&1> new update")
        await store.set_message(11, "only a message")
        assert await store.get_message(10) == "<@&1> new update"
        assert await store.get_channel(10) == 99
        assert await store.get_channel(11) is None
        await store.set_message(10, None)
        assert await store.get_message(10) is None
        await store.close()

    asyncio.run(scenario())


def test_ping_hint_stays_short_with_many_long_role_names():
    roles = [f"{i:02d}" + "x" * 98 for i in range(22)]  # as many as fit in a 500-character message
    hint = ping_hint(roles)
    assert "and 17 more" in hint and roles[4] in hint and roles[5] not in hint
    assert len(hint) + 500 + 60 < 2000  # with the echoed message, the reply fits one Discord message


class FakeResponse:
    def __init__(self, done=False):
        self.sent = []
        self.done = done

    def is_done(self):
        return self.done

    async def send_message(self, content, **kwargs):
        self.sent.append(content)


class FakeInteraction:
    def __init__(self, guilds, guild_id=10):
        self.guild_id = guild_id
        self.response = FakeResponse()
        self.client = type("Client", (), {"application_id": 123, "get_guild": lambda _, gid: guilds.get(gid)})()


def test_commands_explain_a_missing_bot_scope():
    from bot.commands import WatchGroup

    group = WatchGroup(None, None, None)
    outside = FakeInteraction({})
    assert asyncio.run(group.interaction_check(outside)) is False
    assert "not a member of this server" in outside.response.sent[0]
    assert "scope=bot+applications.commands" in outside.response.sent[0]
    assert "permissions=19456" in outside.response.sent[0]

    inside = FakeInteraction({10: object()})
    assert asyncio.run(group.interaction_check(inside)) is True
    assert inside.response.sent == []


def test_unresolvable_channel_gets_a_reply():
    from bot.commands import WatchGroup

    group = WatchGroup(None, None, None)
    interaction = FakeInteraction({10: object()})
    transformer = app_commands.transformers.BaseChannelTransformer(discord.TextChannel)
    error = app_commands.TransformerError("mod-updates", discord.AppCommandOptionType.channel, transformer)
    asyncio.run(group.on_error(interaction, error))
    assert "can't see that channel" in interaction.response.sent[0]

    quiet = FakeInteraction({10: object()})
    asyncio.run(group.on_error(quiet, app_commands.CheckFailure("answered")))
    assert quiet.response.sent == []
