import asyncio

import pytest

from bot import workshop
from bot.modlist import ModListError, parse_mod_list
from bot.notifier import build_update_embed, describe_size, format_size
from helpers import details, page

# conftest replaces fetch_mod; keep the real one for the HTTP-level tests.
REAL_FETCH_MOD = workshop.fetch_mod

ASSET = {
    "id": "595F2BF2F44836FB",
    "name": "RHS - Status Quo",
    "blocked": False,
    "private": False,
    "currentVersionNumber": "0.17.5281",
    "currentVersionSize": 204512992,
    "updatedAt": "2026-11-05T18:33:01.000Z",
    "gameVersion": "1.9.0.37",
    "author": {"username": "Red Hammer Studios"},
    "previews": [
        {
            "url": "https://cdn.example/full.jpg",
            "thumbnails": {"image/jpeg": [{"url": "https://cdn.example/576.jpg"}, {"url": "https://cdn.example/288.jpg"}]},
        }
    ],
    "dependencies": [],
    "versions": [
        {"version": "0.17.5281", "gameVersion": "1.9.0.37", "createdAt": "2026-11-05T18:28:49.000Z"},
        {"version": "0.16.5237", "gameVersion": "1.8.0.1", "createdAt": "2026-10-05T18:34:29.000Z"},
    ],
}
DETAIL = {
    "changelog": "[Added] Magazine repacking\r\n[Fixed] Strobes",
    "dependencies": [
        {"version": "0.17.5281", "asset": {"id": "1337C0DE5DABBEEF", "name": "RHS - Content Pack 01"}},
        {"version": "0.17.5281", "asset": {"id": "badc0dedabbeda5e", "name": "RHS - Content Pack 02"}},
        {"version": "0.17.5281", "asset": {"id": "1337C0DE5DABBEEF", "name": "duplicate"}},
    ],
}


def test_parse_mod_id_variants():
    assert workshop.parse_mod_id("5965550F24A0C152") == "5965550F24A0C152"
    assert workshop.parse_mod_id(" 5965550f24a0c152 ") == "5965550F24A0C152"
    assert workshop.parse_mod_id("https://reforger.armaplatform.com/workshop/5965550F24A0C152-WhereAmI") == "5965550F24A0C152"
    assert workshop.parse_mod_id("https://reforger.armaplatform.com/workshop/5965550F24A0C152") == "5965550F24A0C152"
    assert workshop.parse_mod_id("https://reforger.armaplatform.com/workshop/5965550F24A0C152?x=1") == "5965550F24A0C152"
    assert workshop.parse_mod_id("463939057") is None  # a Steam Workshop id
    assert workshop.parse_mod_id("5965550F24A0C1520") is None
    assert workshop.parse_mod_id("hello") is None


def test_parse_page_reads_current_version():
    d = workshop.parse_page(page(ASSET, DETAIL), "595F2BF2F44836FB")
    assert d.found and d.title == "RHS - Status Quo"
    assert d.version == "0.17.5281"
    assert d.time_updated == 1793903329  # when the current version was published
    assert d.file_size == 204512992
    assert d.game_version == "1.9.0.37"
    assert d.author == "Red Hammer Studios"
    assert d.preview_url == "https://cdn.example/576.jpg"
    assert d.changelog == "[Added] Magazine repacking\n[Fixed] Strobes"
    assert [(x.id, x.name) for x in d.dependencies] == [
        ("1337C0DE5DABBEEF", "RHS - Content Pack 01"),
        ("BADC0DEDABBEDA5E", "RHS - Content Pack 02"),
    ]


def test_blocked_mod_counts_as_missing():
    d = workshop.parse_page(page({**ASSET, "blocked": True}, DETAIL), "595F2BF2F44836FB")
    assert not d.found


@pytest.mark.parametrize(
    "html",
    ["<html>no data</html>", page(None), '<script id="__NEXT_DATA__">{not json</script>', page({"name": "x"})],
)
def test_unknown_layout_raises(html):
    with pytest.raises(workshop.WorkshopError):
        workshop.parse_page(html, "595F2BF2F44836FB")


class FakeResponse:
    def __init__(self, status, text=""):
        self.status = status
        self._text = text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def text(self):
        return self._text


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def get(self, url, params=None, **kwargs):
        self.requests.append((url, params))
        return FakeResponse(*self.responses.pop(0))


def test_fetch_mod_busts_the_cdn_cache_and_handles_statuses(monkeypatch):
    monkeypatch.setattr(workshop, "fetch_mod", REAL_FETCH_MOD)
    session = FakeSession([(200, page(ASSET, DETAIL)), (404, ""), (429, ""), (502, "")])

    async def scenario():
        d = await workshop.fetch_mod(session, "595f2bf2f44836fb", cache_buster="123")
        assert d.found and d.version == "0.17.5281"
        assert session.requests[0] == ("https://reforger.armaplatform.com/workshop/595F2BF2F44836FB", {"_": "123"})
        assert not (await workshop.fetch_mod(session, "F00DF00DF00DF00D")).found
        with pytest.raises(workshop.WorkshopError, match="rate limiting"):
            await workshop.fetch_mod(session, "F00DF00DF00DF00D")
        with pytest.raises(workshop.WorkshopError, match="HTTP 502"):
            await workshop.fetch_mod(session, "F00DF00DF00DF00D")

    asyncio.run(scenario())


def test_fetch_details_skips_single_failures_but_gives_up_on_outage(monkeypatch):
    calls = []
    failing = {"B"}

    async def fake_fetch_mod(session, mod_id, cache_buster=None):
        calls.append((mod_id, cache_buster))
        if mod_id in failing or "*" in failing:
            raise workshop.WorkshopError("HTTP 502")
        return details(mod_id)

    monkeypatch.setattr(workshop, "fetch_mod", fake_fetch_mod)

    result = asyncio.run(workshop.fetch_details(None, ["A", "B", "C"]))
    assert sorted(result) == ["A", "C"]
    assert len({c[1] for c in calls}) == 1  # one cache buster per poll

    failing.add("*")
    calls.clear()
    with pytest.raises(workshop.WorkshopError, match="3 requests in a row"):
        asyncio.run(workshop.fetch_details(None, ["A", "B", "C", "D", "E"]))
    assert len(calls) == 3  # stops early instead of hammering a site that is down

    with pytest.raises(workshop.WorkshopError):
        asyncio.run(workshop.fetch_details(None, ["A"]))  # a single mod that fails is an outage too


def test_gate_spaces_requests(monkeypatch):
    now = [1000.0]
    slept = []

    async def fake_sleep(seconds):
        slept.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(workshop.asyncio, "sleep", fake_sleep)
    gate = workshop.RequestGate(interval=1, clock=lambda: now[0])

    async def scenario():
        await gate.wait()
        now[0] += 0.25
        await gate.wait()
        await gate.wait()

    asyncio.run(scenario())
    assert slept == [0.75, 1]


def test_parse_server_config():
    text = """{
      "bindPort": 2001,
      "game": {"name": "My Server", "mods": [
        {"modId": "5965550F24A0C152", "name": "Where Am I", "version": "1.2.0"},
        {"modId": "595f2bf2f44836fb", "name": "RHS"},
        {"modId": "5965550F24A0C152", "name": "dup"},
        {"name": "broken entry"}
      ]}
    }"""
    mods, invalid = parse_mod_list(text)
    assert [(m.id, m.name) for m in mods] == [("5965550F24A0C152", "Where Am I"), ("595F2BF2F44836FB", "RHS")]
    assert invalid == ["broken entry"]


def test_parse_plain_lists():
    mods, invalid = parse_mod_list(
        '["5965550F24A0C152", "https://reforger.armaplatform.com/workshop/595F2BF2F44836FB-RHS", 5, "nope"]'
    )
    assert [m.id for m in mods] == ["5965550F24A0C152", "595F2BF2F44836FB"]
    assert invalid == ["5", "nope"]
    mods, _ = parse_mod_list('{"mods": [{"id": "5965550F24A0C152"}]}')
    assert [m.id for m in mods] == ["5965550F24A0C152"]


@pytest.mark.parametrize("text", ["not json", '{"game": {}}', '"just a string"'])
def test_parse_bad_mod_lists(text):
    with pytest.raises(ModListError):
        parse_mod_list(text)


def test_describe_size():
    assert format_size(512) == "512 B"
    assert format_size(1536) == "1.5 KB"
    assert format_size(3 * 1024**3) == "3.0 GB"
    assert describe_size(100 * 1024**2, None) == "100.0 MB"
    assert describe_size(100 * 1024**2, 100 * 1024**2) == "100.0 MB"
    assert describe_size(90 * 1024**2, 100 * 1024**2) == "90.0 MB (-10.0 MB)"


def test_update_embed():
    d = workshop.parse_page(page(ASSET, DETAIL), "595F2BF2F44836FB")
    embed = build_update_embed(d, "0.16.5237", ["Main server"], 200 * 1024**2, ["RHS Patch"])
    fields = {f.name: f.value for f in embed.fields}
    assert embed.title == "Mod updated: RHS - Status Quo"
    assert embed.url == "https://reforger.armaplatform.com/workshop/595F2BF2F44836FB"
    assert embed.description.startswith("[Added] Magazine repacking")
    assert fields["Version"] == "0.16.5237 → 0.17.5281"
    assert fields["Size"] == "195.0 MB (-5.0 MB)"
    assert fields["Game version"] == "1.9.0.37"
    assert fields["List"] == "Main server"
    assert fields["Required by"] == "RHS Patch"
    assert embed.thumbnail.url == "https://cdn.example/576.jpg"
    assert embed.footer.text == "Mod ID 595F2BF2F44836FB · by Red Hammer Studios"
