"""The computer's name, with the account when several people share the computer."""

from __future__ import annotations

from aaw_core import config


def _accounts(monkeypatch, names):
    monkeypatch.setattr(config, "people_accounts", lambda: names)
    monkeypatch.setattr(config, "machine_name", lambda: "Serge's m1 MacBook Pro")
    monkeypatch.setattr("getpass.getuser", lambda: "testing")


def test_one_person_keeps_the_plain_name(monkeypatch):
    _accounts(monkeypatch, ["sergenes"])
    assert config.default_computer_name() == "Serge's m1 MacBook Pro"


def test_accounts_unreadable_reads_as_one_person(monkeypatch):
    _accounts(monkeypatch, [])
    assert config.default_computer_name() == "Serge's m1 MacBook Pro"


def test_a_shared_computer_names_the_account(monkeypatch):
    # Two accounts on one Mac showed as two "Serge's m1 MacBook Pro" on the phone (2026-12-06).
    _accounts(monkeypatch, ["sergenes", "testing"])
    assert config.default_computer_name() == "Serge's m1 MacBook Pro · testing"


def test_people_accounts_on_macos(monkeypatch):
    monkeypatch.undo()  # the real function, not the conftest stand-in
    class Out:
        stdout = "_mbsetupuser 248\ndaemon 1\nnobody -2\nroot 0\nsergenes 501\ntesting 502\n_hidden 600\n"

    monkeypatch.setattr(config.sys, "platform", "darwin")
    monkeypatch.setattr(config.subprocess, "run", lambda *a, **k: Out())
    assert config.people_accounts() == ["sergenes", "testing"]
