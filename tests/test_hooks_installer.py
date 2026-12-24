"""Hook registration: merges that never touch a user's own hooks, and a clean uninstall."""

from __future__ import annotations

import json
import sys

import pytest

from aaw_core.host import hooks_installer as hi


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(hi, "home", lambda: tmp_path)
    monkeypatch.setenv("SHELL", "/bin/zsh")
    return tmp_path


def test_hook_command_runs_this_interpreter():
    cmd = hi.hook_command("on_stop")
    assert cmd == f'"{sys.executable}" -m aaw_core.hooks.on_stop'
    assert hi.MARKER in cmd


def test_merge_replaces_our_entry_and_keeps_the_users(home):
    hooks = {"Stop": [{"hooks": [{"type": "command", "command": "echo mine"}]},
                      {"hooks": [{"type": "command", "command": "python -m aaw_core.hooks.on_stop"}]}]}
    hi.merge_hook(hooks, "Stop", "on_stop", timeout=30)
    assert len(hooks["Stop"]) == 2
    assert hooks["Stop"][0]["hooks"][0]["command"] == "echo mine"
    assert hooks["Stop"][1]["hooks"][0] == {"type": "command", "command": hi.hook_command("on_stop"), "timeout": 30}
    hi.merge_hook(hooks, "PreToolUse", "on_pre_tool", matcher="*", timeout=360)
    assert hooks["PreToolUse"][0]["matcher"] == "*"


def test_claude_settings_merge_preserves_other_keys_and_is_idempotent(home):
    path = home / ".claude" / "settings.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"theme": "dark", "hooks": {"Stop": [{"hooks": [{"command": "echo mine"}]}]}}), encoding="utf-8")
    hi.update_claude_hooks()
    hi.update_claude_hooks()
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["theme"] == "dark"
    assert [h["hooks"][0]["command"] for h in data["hooks"]["Stop"]] == ["echo mine", hi.hook_command("on_stop")]
    assert data["hooks"]["PreToolUse"][0]["hooks"][0]["timeout"] == hi.PRE_TOOL_TIMEOUT
    assert "matcher" not in data["hooks"]["SessionStart"][0]  # every source: clear, startup, resume


def test_claude_on_windows_gets_exec_form_and_replaces_the_shell_form(home, monkeypatch):
    """Claude Code on Windows without Git Bash runs a hook's command in PowerShell, which
    cannot run '"python.exe" -m ...'. Exec form names the program and its arguments apart."""
    path = home / ".claude" / "settings.json"
    path.parent.mkdir()
    old = {"hooks": [{"type": "command", "command": hi.hook_command("on_stop"), "timeout": 30}]}
    mine = {"hooks": [{"type": "command", "command": "echo mine"}]}
    path.write_text(json.dumps({"hooks": {"Stop": [mine, old]}}), encoding="utf-8")
    monkeypatch.setattr(hi.compat, "WINDOWS", True)
    hi.update_claude_hooks()
    hi.update_claude_hooks()
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["hooks"]["Stop"] == [mine, {"hooks": [
        {"type": "command", "command": sys.executable, "args": ["-m", "aaw_core.hooks.on_stop"], "timeout": 30}]}]
    for groups in data["hooks"].values():
        for group in groups:
            for h in group["hooks"]:
                assert h["command"] == "echo mine" or (h["command"] == sys.executable and h["args"][0] == "-m")
    assert hi._strip_merged_hooks(path)
    assert json.loads(path.read_text(encoding="utf-8"))["hooks"] == {"Stop": [mine]}


def test_claude_off_windows_keeps_the_shell_form(home, monkeypatch):
    monkeypatch.setattr(hi.compat, "WINDOWS", False)
    hi.update_claude_hooks()
    data = json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8"))
    hooks = [h for groups in data["hooks"].values() for g in groups for h in g["hooks"]]
    assert hooks and all("args" not in h and hi.MARKER in h["command"] for h in hooks)


def test_gemini_on_windows_gets_the_powershell_call_operator(home, monkeypatch):
    path = home / ".gemini" / "settings.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"hooks": {"AfterAgent": [{"hooks": [{"type": "command", "command": hi.hook_command("on_stop")}]}]}}),
                    encoding="utf-8")
    monkeypatch.setattr(hi.compat, "WINDOWS", True)
    hi.update_gemini_hooks()
    data = json.loads(path.read_text(encoding="utf-8"))
    commands = [h["command"] for groups in data["hooks"].values() for g in groups for h in g["hooks"]]
    assert len(data["hooks"]["AfterAgent"]) == 1  # the old entry was replaced, not doubled
    assert commands and all(c.startswith('& "') and hi.MARKER in c for c in commands)
    monkeypatch.setattr(hi.compat, "WINDOWS", False)
    hi.update_gemini_hooks()
    data = json.loads(path.read_text(encoding="utf-8"))
    assert all(h["command"].startswith('"') for groups in data["hooks"].values() for g in groups for h in g["hooks"])


def test_the_forms_table_changes_only_windows(monkeypatch):
    monkeypatch.setattr(hi.compat, "WINDOWS", False)
    assert {hi.hook_form(a) for a in ("claude", "codex", "gemini", "grok", "cursor", "scoot", "copilot", "antigravity")} == {"shell"}
    monkeypatch.setattr(hi.compat, "WINDOWS", True)
    assert (hi.hook_form("claude"), hi.hook_form("gemini"), hi.hook_form("codex")) == ("exec", "powershell", "shell")


def test_exec_form_entry_is_replaced_by_the_shell_form_and_back(home):
    hooks: dict = {}
    hi.merge_hook(hooks, "Stop", "on_stop", timeout=30, form="exec")
    hi.merge_hook(hooks, "Stop", "on_stop", timeout=30)
    assert hooks["Stop"] == [{"hooks": [{"type": "command", "command": hi.hook_command("on_stop"), "timeout": 30}]}]
    hi.merge_hook(hooks, "Stop", "on_stop", timeout=30, form="exec")
    assert len(hooks["Stop"]) == 1 and hooks["Stop"][0]["hooks"][0]["args"] == ["-m", "aaw_core.hooks.on_stop"]
    assert hi.is_ours(hooks["Stop"][0])
    assert not hi.is_ours({"hooks": [{"command": "python", "args": ["-m", "mytool"]}]})


def test_corrupt_settings_are_backed_up_not_clobbered(home, capsys):
    path = home / ".claude" / "settings.json"
    path.parent.mkdir()
    path.write_text("{not json", encoding="utf-8")
    hi.update_claude_hooks()
    assert (home / ".claude" / "settings.json.corrupt.bak").read_text(encoding="utf-8") == "{not json"
    assert "hooks" in json.loads(path.read_text(encoding="utf-8"))
    assert "backed up" in capsys.readouterr().err


def test_codex_hooks_and_feature_flag(home):
    hi.update_codex_hooks()
    cfg = (home / ".codex" / "config.toml").read_text(encoding="utf-8")
    assert "[features]\nhooks = true" in cfg
    (home / ".codex" / "config.toml").write_text("[features]\ncodex_hooks = true\n", encoding="utf-8")
    hi.update_codex_hooks()
    assert (home / ".codex" / "config.toml").read_text(encoding="utf-8") == hi.CODEX_UPDATE_LINE + "\n[features]\nhooks = true\n"
    data = json.loads((home / ".codex" / "hooks.json").read_text(encoding="utf-8"))
    assert data["hooks"]["PreToolUse"][0]["matcher"] == "*"


def test_codex_update_check_is_turned_off_and_restored_on_uninstall(home):
    cfg = home / ".codex" / "config.toml"
    cfg.parent.mkdir()
    cfg.write_text('model = "gpt-6-sol"\n\n[features]\nhooks = true\n', encoding="utf-8")
    hi.update_codex_hooks()
    text = cfg.read_text(encoding="utf-8")
    # top level: before the first table, so Codex reads it as a root key
    assert text.startswith(hi.CODEX_UPDATE_LINE + "\n" + 'model = "gpt-6-sol"\n')
    hi.update_codex_hooks()
    assert cfg.read_text(encoding="utf-8") == text  # idempotent
    hi.remove_all()
    assert cfg.read_text(encoding="utf-8") == 'model = "gpt-6-sol"\n\n[features]\nhooks = true\n'
    # the user's own setting of the key, either value, is left alone and survives uninstall
    cfg.write_text("check_for_update_on_startup = true\n", encoding="utf-8")
    hi.update_codex_hooks()
    assert cfg.read_text(encoding="utf-8").startswith("check_for_update_on_startup = true\n")
    hi.remove_all()
    assert cfg.read_text(encoding="utf-8").startswith("check_for_update_on_startup = true\n")
    assert hi.with_codex_update_check_off("") == hi.CODEX_UPDATE_LINE + "\n"


def test_scoot_keeps_its_file_shape(home):
    path = home / ".config" / "scoot" / "hooks.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"Stop": [{"hooks": [{"command": "echo mine"}]}]}), encoding="utf-8")  # flat
    hi.update_scoot_hooks()
    data = json.loads(path.read_text(encoding="utf-8"))
    assert "hooks" not in data and len(data["Stop"]) == 2
    path.write_text(json.dumps({"hooks": {}, "other": 1}), encoding="utf-8")  # nested
    hi.update_scoot_hooks()
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["other"] == 1 and "Stop" in data["hooks"]


def test_owned_files_and_remove_all(home, monkeypatch):
    monkeypatch.setattr(hi, "is_installed", lambda agent: True)
    hi.install_all(log=lambda m: None)
    grok = home / ".grok" / "hooks" / "aaw-core.json"
    cursor = home / ".cursor" / "hooks.json"
    assert json.loads(grok.read_text(encoding="utf-8"))["hooks"]["PreToolUse"][0]["env"] == {"AAW_AGENT": "grok"}
    assert json.loads(cursor.read_text(encoding="utf-8"))["version"] == 1
    # Cursor's file is merged, not owned: a second install keeps one entry per event, and
    # another tool's entry (the commercial host's) stays next to ours
    data = json.loads(cursor.read_text(encoding="utf-8"))
    data["hooks"]["stop"].insert(0, {"command": "bash /their/hooks/on_stop.py", "type": "command", "timeout": 30})
    cursor.write_text(json.dumps(data), encoding="utf-8")
    hi.update_cursor_hooks()
    stop = json.loads(cursor.read_text(encoding="utf-8"))["hooks"]["stop"]
    assert [e["command"] for e in stop] == ["bash /their/hooks/on_stop.py", hi.hook_command("on_stop")]
    theirs_removed = json.loads(cursor.read_text(encoding="utf-8"))
    theirs_removed["hooks"]["stop"] = [e for e in stop if hi.MARKER in e["command"]]
    cursor.write_text(json.dumps(theirs_removed), encoding="utf-8")
    # a user hook next to ours survives the uninstall; a file that was only ours goes away
    claude = home / ".claude" / "settings.json"
    data = json.loads(claude.read_text(encoding="utf-8"))
    data["hooks"]["Stop"].insert(0, {"hooks": [{"command": "echo mine"}]})
    claude.write_text(json.dumps(data), encoding="utf-8")
    touched = hi.remove_all()
    assert str(claude) in touched and str(grok) in touched and str(cursor) in touched
    assert not grok.exists() and not cursor.exists()
    left = json.loads(claude.read_text(encoding="utf-8"))
    assert left["hooks"] == {"Stop": [{"hooks": [{"command": "echo mine"}]}]}
    assert not (home / ".codex" / "hooks.json").exists()  # only our hooks were in it
    assert hi.remove_all() == []


def test_foreign_owned_file_is_not_deleted(home):
    cursor = home / ".cursor" / "hooks.json"
    cursor.parent.mkdir()
    cursor.write_text(json.dumps({"version": 1, "hooks": {"stop": [{"command": "echo theirs"}]}}), encoding="utf-8")
    assert hi.remove_all() == []
    assert cursor.exists()


def test_shell_integration_round_trip(home):
    rc = home / ".zshrc"
    rc.write_text("export A=1", encoding="utf-8")  # no trailing newline
    assert hi.shell_integration_status() is False
    assert hi.add_shell_integration() is True
    assert hi.add_shell_integration() is False
    text = rc.read_text(encoding="utf-8")
    assert text.startswith("export A=1\n\n") and hi.SHELL_LINE in text and hi.SHELL_COMMENT in text
    assert hi.shell_integration_status() is True
    assert hi.remove_shell_integration() is True
    assert rc.read_text(encoding="utf-8") == "export A=1\n\n"
    assert hi.remove_shell_integration() is False


def test_extend_path_prepends_existing_user_bins(home, monkeypatch):
    (home / ".local" / "bin").mkdir(parents=True)
    monkeypatch.setenv("PATH", "/usr/bin")
    hi.extend_path()
    import os
    assert os.environ["PATH"].split(os.pathsep)[0] == str(home / ".local" / "bin")
    assert os.environ["PATH"].endswith("/usr/bin")


def test_gemini_hook_timeouts_are_in_milliseconds(home):
    """Gemini CLI counts a hook's timeout in milliseconds. Written in seconds, its hooks had
    30 ms and 360 ms: Gemini reported them as failed at every turn (seen 2026-11-21), and
    the phone's answer to a tool card had no time to arrive."""
    hi.update_gemini_hooks()
    hooks = json.loads((home / ".gemini" / "settings.json").read_text(encoding="utf-8"))["hooks"]
    timeouts = {event: group[0]["hooks"][0]["timeout"] for event, group in hooks.items()}
    assert timeouts == {"BeforeTool": hi.PRE_TOOL_TIMEOUT * 1000, "AfterAgent": 30_000, "SessionEnd": 30_000}
    hi.update_codex_hooks()  # the others stay in seconds
    codex = json.loads((home / ".codex" / "hooks.json").read_text(encoding="utf-8"))["hooks"]
    assert codex["Stop"][0]["hooks"][0]["timeout"] == 30


def test_gemini_grok_and_cursor_are_told_in_their_instructions(home, monkeypatch):
    """They have no hook of ours that can add context, so `aaw peers on` writes the words
    where each reads global instructions, and `aaw peers off` takes them away."""
    monkeypatch.setattr(hi, "is_installed", lambda agent: agent in ("gemini", "grok"))
    gemini, grok, cursor = (hi.peer_instruction_files()[a] for a in ("gemini", "grok", "cursor"))
    gemini.parent.mkdir(parents=True)
    gemini.write_text("# My rules\n\nAnswer in English.\n", encoding="utf-8")
    touched = hi.write_peer_instructions(True, log=lambda m: None)
    assert touched == [str(gemini), str(grok)] and not cursor.exists()  # Cursor is not installed here
    text = gemini.read_text(encoding="utf-8")
    assert text.startswith("# My rules\n\nAnswer in English.\n\n" + hi.PEER_BEGIN)
    assert "aaw tell <session>" in text and text.endswith(hi.PEER_END + "\n")
    told = grok.read_text(encoding="utf-8")
    assert told.startswith(hi.PEER_BEGIN) and "only in a session started by Agents At Work" in told
    # Naming the variable sent an agent to print it before every answer (Grok Build, 2026-12-23),
    # a command the reading list cannot let through.
    assert "AAW_PROJECT" not in told and "Do not run a command to look at the environment" in told
    assert hi.write_peer_instructions(True, log=lambda m: None) == []  # nothing to do twice
    assert gemini.read_text(encoding="utf-8") == text
    assert hi.write_peer_instructions(False, log=lambda m: None) == [str(gemini), str(grok)]
    assert gemini.read_text(encoding="utf-8") == "# My rules\n\nAnswer in English.\n" and not grok.exists()


def test_antigravity_alone_gets_the_block_in_the_file_it_shares_with_gemini(home, monkeypatch):
    """Antigravity CLI reads ~/.gemini/GEMINI.md too: a computer with `agy` and no Gemini
    CLI still has to be told (it was not, in 0.1.39)."""
    monkeypatch.setattr(hi, "is_installed", lambda agent: agent == "antigravity")
    gemini = hi.peer_instruction_files()["gemini"]
    logged = []
    assert hi.write_peer_instructions(True, log=logged.append) == [str(gemini)]
    assert "aaw tell <session>" in gemini.read_text(encoding="utf-8")
    assert logged == [f"instructions: {gemini} (antigravity, written)"]
    assert hi.write_peer_instructions(False, log=lambda m: None) == [str(gemini)] and not gemini.exists()


def test_the_instruction_files_we_own_come_and_go_whole(home, monkeypatch):
    monkeypatch.setattr(hi, "is_installed", lambda agent: True)
    gemini, grok, cursor = (hi.peer_instruction_files()[a] for a in ("gemini", "grok", "cursor"))
    hi.write_peer_instructions(True, log=lambda m: None)
    assert cursor.read_text(encoding="utf-8").startswith("---\ndescription:") and "alwaysApply: true" in cursor.read_text(encoding="utf-8")
    assert gemini.read_text(encoding="utf-8").startswith(hi.PEER_BEGIN)  # there was no GEMINI.md: ours alone
    cursor.with_name("mine.mdc").write_text("my own rule", encoding="utf-8")
    hi.remove_all()
    assert not gemini.exists() and not grok.exists() and not cursor.exists()
    assert cursor.with_name("mine.mdc").read_text(encoding="utf-8") == "my own rule"
    # A file at our path that is not ours is left alone.
    grok.parent.mkdir(parents=True, exist_ok=True)
    grok.write_text("someone else's rule", encoding="utf-8")
    hi.write_peer_instructions(False, log=lambda m: None)
    assert grok.read_text(encoding="utf-8") == "someone else's rule"


def test_the_block_is_taken_out_of_the_middle_of_a_file():
    block = f"{hi.PEER_BEGIN}\nx\n{hi.PEER_END}"
    assert hi.without_peer_block(f"above\n\n{block}\n\nbelow\n") == "above\n\nbelow\n"
    assert hi.without_peer_block(f"{block}\n") == "" and hi.without_peer_block("plain\n") == "plain\n"
    assert hi.without_peer_block(f"above\n{hi.PEER_BEGIN}\ncut off") == "above\n"

