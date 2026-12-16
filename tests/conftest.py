import pytest

from bot import workshop


@pytest.fixture(autouse=True)
def fresh_gate(monkeypatch):
    """Each test gets its own unthrottled request gate."""
    gate = workshop.RequestGate(interval=0)
    monkeypatch.setattr(workshop, "gate", gate)
    return gate


@pytest.fixture(autouse=True)
def no_real_requests(monkeypatch):
    """Tests never read the real Workshop; a test that needs pages replaces fetch_mod."""

    async def fake_fetch_mod(session, mod_id, cache_buster=None):
        raise AssertionError(f"unexpected Workshop request for {mod_id}")

    monkeypatch.setattr(workshop, "fetch_mod", fake_fetch_mod)
