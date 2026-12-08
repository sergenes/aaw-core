import pytest


@pytest.fixture(autouse=True)
def no_update_check(monkeypatch):
    """No test asks PyPI for the newest scoot; the tests of that check switch it back on
    and fake the answer."""
    monkeypatch.setenv("AAW_NO_UPDATE_CHECK", "1")


@pytest.fixture(autouse=True)
def _one_person_computer(monkeypatch):
    """Every test runs on a computer with one person's account, whatever this machine has:
    the computer's name gets the account after it only on a shared computer."""
    from aaw_core import config
    monkeypatch.setattr(config, "people_accounts", lambda: ["someone"])


@pytest.fixture(autouse=True)
def _protocol_1_unless_asked(monkeypatch):
    """The tests that read the settings from the environment speak protocol 1 with their
    test phone, the protocol of every released phone before 2.20, which must keep working
    for a computer that sets `"protocol": 1`. The protocol 2 tests (test_level2.py,
    test_sealed.py) build their settings and transports at level 2 themselves."""
    monkeypatch.setenv("AAW_PROTOCOL", "1")
