import logging

import aiohttp
import discord
from discord import app_commands

from . import REPO_URL
from .commands import WatchGroup, invite_url
from .config import Config
from .poller import Poller
from .store import Store

log = logging.getLogger("bot")


class Tree(app_commands.CommandTree):
    async def on_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
        # A failed check was answered by the check itself; everything else is a bug worth a traceback.
        if isinstance(error, app_commands.CheckFailure):
            return
        await super().on_error(interaction, error)


class WatchBot(discord.Client):
    def __init__(self, config: Config):
        # Messages carry Workshop-controlled titles; nothing pings unless a send allows it explicitly.
        super().__init__(intents=discord.Intents.default(), allowed_mentions=discord.AllowedMentions.none())
        self.config = config
        self.tree = Tree(self)
        self.store: Store | None = None
        self.session: aiohttp.ClientSession | None = None
        self.poller: Poller | None = None

    async def setup_hook(self) -> None:
        self.store = await Store.open(self.config.db_path)
        self.session = aiohttp.ClientSession(
            headers={"User-Agent": f"reforger-workshop-watcher (+{REPO_URL})"}
        )
        self.poller = Poller(
            self, self.store, self.session, self.config.poll_interval_minutes, self.config.heartbeat_path
        )
        self.tree.add_command(WatchGroup(self.store, self.session, self.poller))
        synced = await self.tree.sync()
        for cmd in synced:
            subcommands = [o.name for o in cmd.options if isinstance(o, app_commands.AppCommandGroup)]
            log.info("Synced global command /%s %s", cmd.name, " ".join(subcommands))
        self.poller.start()

    async def on_ready(self) -> None:
        log.info("Logged in as %s, in %d guilds", self.user, len(self.guilds))
        if not self.guilds:
            log.info("Not in any server yet. Invite link: %s", invite_url(self.application_id))

    async def on_guild_join(self, guild: discord.Guild) -> None:
        log.info("Joined guild %s (%s)", guild.name, guild.id)

    async def on_guild_remove(self, guild: discord.Guild) -> None:
        log.info("Left guild %s (%s)", guild.name, guild.id)

    async def close(self) -> None:
        if self.poller:
            self.poller.stop()
        if self.session:
            await self.session.close()
        if self.store:
            await self.store.close()
        await super().close()


def main() -> None:
    config = Config.from_env()
    logging.basicConfig(level=config.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    WatchBot(config).run(config.token, log_handler=None)


if __name__ == "__main__":
    main()
