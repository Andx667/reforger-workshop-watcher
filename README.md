<p align="center">
  <img src="assets/logo.png" alt="Reforger Workshop Watcher logo">
</p>

# reforger-workshop-watcher

[![Build](https://github.com/Andx667/reforger-workshop-watcher/actions/workflows/build.yml/badge.svg)](https://github.com/Andx667/reforger-workshop-watcher/actions/workflows/build.yml)
![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue?logo=python&logoColor=white)
[![discord.py](https://img.shields.io/badge/discord.py-2.x-5865F2?logo=discord&logoColor=white)](https://github.com/Rapptz/discord.py)

A Discord bot that posts a message when a watched [Arma Reforger Workshop](https://reforger.armaplatform.com/workshop) mod gets a new version. The sister project of [arma-workshop-watch](https://github.com/Andx667/arma-workshop-watcher), which does the same for Arma 3 mods on the Steam Workshop.

Each notification has the mod title, thumbnail, the version change (`1.2.0 → 1.3.0`), the game version it was built for, its size (and how much it changed), and the changelog the author wrote for the new version.

Follow this link https://discord.com/oauth2/authorize?client_id=1582716756659675208 to install the bot on your server directly.

## Commands

All commands need the *Manage Server* permission by default (adjustable in Server Settings → Integrations).

| Command | What it does |
| --- | --- |
| `/watch channel <#channel>` | Where updates are posted (one channel per server) |
| `/watch import <file> [name]` | Attach a JSON mod list and watch every mod in it (see below). Update notifications then name the list(s) the mod came from: `name`, or the file name. Dependencies missing from the list are added too, unless `dependencies:False` |
| `/watch add <link or id>` | Start watching a mod. Its current version is the baseline, so no message is sent for it. Its dependencies are watched too, unless `dependencies:False` |
| `/watch deps` | Re-check the dependencies of every watched mod and watch any that are missing |
| `/watch remove <mod>` | Stop watching (autocompletes) |
| `/watch list` | Show watched mods and their current version |
| `/watch message [text]` | Text posted above every update notification, e.g. `@Modders` to ping a role. Run without text to remove it |
| `/watch status` | Check that the bot is working: last and next check, whether the Workshop is answering, whether the notification channel still exists and has the needed permissions, and which mods are removed or hidden |

A mod is identified by its 16-digit ID (e.g. `5965550F24A0C152`) or its Workshop link. If a mod is removed, hidden or blocked, the bot posts one warning and keeps watching.

### Mod lists for `/watch import`

Any of these JSON shapes work:

```jsonc
// An Arma Reforger dedicated server config.json: game.mods is read, everything else ignored
{ "game": { "mods": [ { "modId": "5965550F24A0C152", "name": "Where Am I", "version": "1.2.0" } ] } }

// An object with a mods list ("modId" or "id")
{ "mods": [ { "id": "5965550F24A0C152" } ] }

// A plain list of IDs or Workshop links
[ "5965550F24A0C152", "https://reforger.armaplatform.com/workshop/595F2BF2F44836FB-RHS-Status-Quo" ]
```

A `version` pinned in a server config is ignored: the bot always reports the newest version on the Workshop.

## How it works

The Reforger Workshop has no documented public API. Every mod page embeds the mod's data as JSON (`__NEXT_DATA__`): current version, size, preview images, the changelog and the dependencies of the current version. Every `POLL_INTERVAL_MINUTES` the bot reads the page of each watched mod, one request per second, and posts when the current version differs from the one it saw last. This includes a rollback, when an author deletes the newest version.

The site sits behind a CDN that serves pages up to several hours old. Each poll adds a query parameter the CDN has not seen (`?_=<time>`), so pages come fresh from the site and updates show up on the next poll.

Dependencies come from the same page, so following them only costs a request for dependencies that are not watched yet. When a watched mod gets a version that requires a mod that isn't watched yet, the bot starts watching it and says so in the channel. Update notifications for a dependency name the mods that require it.

If a single mod page cannot be read, that mod is skipped for this poll (`/watch status` counts them). If three requests in a row fail, the Workshop counts as down: the bot retries with a growing interval (doubling up to 60 minutes) and goes back to normal as soon as it answers. After an hour of failures it posts one notice in each notification channel, and another when the Workshop is back.

Since this reads web pages rather than an API, a redesign of the Workshop site can break it. The bot then reports the Workshop as failing in `/watch status` and in the outage notice, rather than posting wrong updates.

State lives in SQLite at `$DATA_DIR/bot.db`.

## Configuration

| Variable | Default | |
| --- | --- | --- |
| `DISCORD_TOKEN` | required | Bot token |
| `POLL_INTERVAL_MINUTES` | `10` | With one request per second, a poll of 300 mods takes about 5 minutes |
| `DATA_DIR` | `/data` | Must be persistent |
| `LOG_LEVEL` | `INFO` | |

## Discord setup

1. Create an application at the [Developer Portal](https://discord.com/developers/applications), add a bot, copy its token. Use a separate application from the Arma 3 bot, since both register a `/watch` command.
2. No privileged intents are needed.
3. Invite with scopes `bot` and `applications.commands`, and the permissions View Channel, Send Messages, Embed Links. If a channel overrides these, `/watch channel` says which ones are missing and where to allow them.
   To ping a role with `/watch message`, either turn on *Allow anyone to @mention this role* for it, or also give the bot *Mention @everyone, @here, and All Roles*. The bot never pings `@everyone` or `@here`.

## Deploy on CapRover

CI publishes `ghcr.io/andx667/reforger-workshop-watcher:latest` on every push to `main`.

1. After the first CI run, open the package on GitHub (Packages → reforger-workshop-watcher → Package settings) and set the visibility to **public**, or add GHCR credentials under CapRover → Cluster → Docker Registry.
2. In CapRover create an app. Don't enable HTTP; the bot has no web interface.
3. App Configs: add the `DISCORD_TOKEN` environment variable. Add a **persistent directory** with path in app `/data`. Keep the instance count at 1.
4. Deployment tab → *Deploy via ImageName*: `ghcr.io/andx667/reforger-workshop-watcher:latest`.
5. Optional auto-redeploy: in the app's Deployment tab enable *Method 3: Deploy via webhook*, copy the URL, and store it as the repository secret `CAPROVER_WEBHOOK_URL`. CI then redeploys after each successful image build.

## Local development

```
pip install -e ".[dev]"
pytest
DISCORD_TOKEN=... DATA_DIR=./data python -m bot
```

Or `cp .env.example .env` and `docker compose up --build`.

## License

[MIT](LICENSE)
