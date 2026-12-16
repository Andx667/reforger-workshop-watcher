import json

from bot import workshop


def details(mod_id="AAAAAAAAAAAAAAAA", version="1.0.0", found=True, title="Cool Mod", size=0, deps=(), changelog=""):
    return workshop.ModDetails(
        mod_id,
        title,
        version,
        found,
        time_updated=1_700_000_000,
        file_size=size,
        changelog=changelog,
        dependencies=tuple(workshop.Dependency(d, f"Mod {d}") for d in deps),
    )


def page(asset: dict | None, detail: dict | None = None) -> str:
    """A Workshop page as the site renders it: the data sits in the __NEXT_DATA__ script."""
    props = {"pageProps": {"pathId": "x", "asset": asset, "assetVersionDetail": detail or {}}}
    data = json.dumps({"props": props, "page": "/workshop/[id]"})
    return f'<html><body><div id="__next"></div><script id="__NEXT_DATA__" type="application/json">{data}</script></body></html>'


class FakeChannel:
    def __init__(self, fail=None):
        self.sent = []
        self.fail = fail

    async def send(self, **kwargs):
        if self.fail:
            raise self.fail
        self.sent.append(kwargs)


class FakeClient:
    def __init__(self, channels):
        self.channels = channels

    async def wait_until_ready(self):
        pass

    def get_channel(self, channel_id):
        return self.channels.get(channel_id)
