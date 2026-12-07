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
