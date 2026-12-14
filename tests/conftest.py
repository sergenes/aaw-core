import os

import pytest

WINDOWS = os.name == "nt"


def pytest_configure(config):
    config.addinivalue_line("markers", "unix_only: about macOS and Linux alone (launchd, systemd, tmux, a POSIX shell)")


def pytest_collection_modifyitems(items):
    """On Windows a test marked unix_only is skipped: what it checks does not exist there."""
    if not WINDOWS:
        return
    skip = pytest.mark.skip(reason="about macOS and Linux alone")
    for item in items:
        if item.get_closest_marker("unix_only"):
            item.add_marker(skip)


@pytest.fixture
def assert_mode():
    """Check a path's permission bits. Windows keeps none (a file there reads as 0666
    whatever was asked), and a user's own folders are private to them, so there the
    check passes."""
    def check(path, want: int) -> None:
        if not WINDOWS:
            assert oct(os.stat(path).st_mode & 0o777) == oct(want)
    return check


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
