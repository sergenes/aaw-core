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
def _never_the_real_state_dir(tmp_path_factory, monkeypatch):
    """No test reads or writes the developer's own ~/.aaw. A test that built Settings on a
    temporary folder still reached the real one through load_settings() (found 2026-12-14:
    `aaw link` re-reads the settings after saving the relay, and printed this machine's real
    pairing payload). A test that sets AAW_STATE_DIR itself overrides this one."""
    monkeypatch.setenv("AAW_STATE_DIR", str(tmp_path_factory.mktemp("aaw-state")))


@pytest.fixture(autouse=True)
def _never_the_real_claude_history(tmp_path_factory, monkeypatch):
    """No test reads the developer's own Claude history (the daemon checks it to confirm
    that Claude took a prompt). An empty config folder has none, which reads as "cannot
    tell", so a typed prompt counts as delivered as before."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path_factory.mktemp("claude-config")))
