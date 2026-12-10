"""GitHub Copilot CLI: its hooks file, its permission request, its session record, and
its screens (captured from 1.0.123 on 2026-12-09)."""

from __future__ import annotations

import json
import sys

import pytest

from aaw_core.hooks import on_pre_tool, on_stop_claude, on_stop_copilot
from aaw_core.host import detect, sessions, tmux
from aaw_core.host import hooks_installer as hi

RULE = "─" * 110
INPUT = f""" /home/me/project [⎇ main]                                                    Session: 0.21 AIC used
{RULE}
❯
{RULE}"""
IDLE = f"""
 ● Sleep six seconds and write probe file · 6s

 done.

{INPUT}
 ← open sidebar · Interactive · Manual Approval · / commands · tab next tab Copilot Fusion → mai-code-2-flash
"""
WORKING = f"""
 ❯ Write a 600 word essay about rivers. No tools.                                                      09:45

{INPUT}
 ◎ Working · 139 B ctrl+c interrupt                                         Copilot Fusion → mai-code-2-flash
"""
PERMISSION = """
 ❯ Run the shell command: sleep 6 && echo done-probe > p.txt . Then say done.                          09:44 ┃
                                                                                                             ┃
 ! Sleep six seconds and write probe file · awaiting approval                                                ┃
                                                                                                             ┃
╭────────────────────────────────────────────────────────────────────────────────────────────────────────────╮
│ Sleep six seconds and write probe file                                                                     │
│ ────────────────────────────────────────────────────────────────────────────────────────────────────────── │
│ ╭────────────────────────────────────────────────────────────────────────────────────────────────────────╮ │
│ │ sleep 6 && echo done-probe > p.txt                                                                     │ │
│ ╰────────────────────────────────────────────────────────────────────────────────────────────────────────╯ │
│                                                                                                            │
│ Do you want to run this command?                                                                           │
│                                                                                                            │
│ ❯ 1. Yes                                                                                                   │
│   2. Yes, and don't ask again for `sleep` in this repo (/home/me/project)                                  │
│   3. No, and tell Copilot what to do differently (Esc to stop)                                             │
│                                                                                                            │
│ ↑/↓ to navigate · enter to select · esc to cancel                                                          │
╰────────────────────────────────────────────────────────────────────────────────────────────────────────────╯
"""
TRUST = """
 ● No Copilot instructions found for this repository. Run /init to generate them.                            ┃
                                                                                                             ┃
╭────────────────────────────────────────────────────────────────────────────────────────────────────────────╮
│ Confirm folder trust                                                                                       │
│ ────────────────────────────────────────────────────────────────────────────────────────────────────────── │
│ ╭────────────────────────────────────────────────────────────────────────────────────────────────────────╮ │
│ │ /home/me/project                                                                                       │ │
│ ╰────────────────────────────────────────────────────────────────────────────────────────────────────────╯ │
│                                                                                                            │
│ Copilot can read files in this folder and, with your permission, edit them or run code and shell commands. │
│ It will remember your permissions for the rest of this session.                                            │
│                                                                                                            │
│ Do you trust the files in this folder?                                                                     │
│                                                                                                            │
│ ❯ 1. Yes                                                                                                   │
│   2. Yes, and remember this folder for future sessions                                                     │
│   3. No (Esc)                                                                                              │
│                                                                                                            │
│ ↑/↓ to navigate · enter to select · esc to cancel                                                          │
╰────────────────────────────────────────────────────────────────────────────────────────────────────────────╯
"""
MODEL_PICKER = """
 [Current]  Sessions   Issues   Pull requests   Gists

────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

   Copilot Fusion chooses models and workflows based on your task. Learn more

   Optimize for
     Standard — Prioritizes versatile models for efficient everyday coding.
     High — Prioritizes capable models for challenging tasks and deeper reasoning.

────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
 Session only. Copilot Fusion chooses a model; it does not change Autopilot or Assisted Permissions. Use `/config
 model` for future sessions.

                         Tier                                                                                         ┃
 ❯ Copilot Fusion ✓      ← Standard →                                                                                 ┃
                                                                                                                      ┃
                         Status                                                                                       ┃
   Local and self-hosted                                                                                              ┃
   llama3.2:latest       Discovered                                                                                   ┃
   qwen2.5:latest        Discovered                                                                                   ┃
                                                                                                                      ┃
   Unavailable models                                                                                                 ┃
   gpt-6.2-sol                                                                                                        ┃

 ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
 ❯  Search models…
 ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
 ↑/↓ to navigate · ←/→ routing profile · shift+tab group: recommended · ctrl+r rescan providers · ctrl+x → a add ·
 ctrl+x → m manage · enter to select · esc to cancel
"""


# ── the agent is known ───────────────────────────────────────────────────────


def test_copilot_is_an_agent_and_starts_plain():
    assert "copilot" in sessions.AGENTS
    assert sessions.AGENT_BINARIES["copilot"] == "copilot"
    assert tmux.agent_command("copilot", None) == "copilot"
    assert tmux.resumes_conversation("copilot", "/home/me/project") is False


# ── the hooks file ───────────────────────────────────────────────────────────


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(hi, "home", lambda: tmp_path)
    monkeypatch.delenv("COPILOT_HOME", raising=False)
    return tmp_path


def test_the_hooks_file_is_ours_and_names_python_without_a_shell(home):
    path = hi.update_copilot_hooks()
    assert path == home / ".copilot" / "hooks" / "aaw-core.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["version"] == 1
    assert set(data["hooks"]) == {"PermissionRequest", "PostToolUse", "Stop", "SessionEnd", "UserPromptSubmit",
                                  "SessionStart", "Notification"}
    ask = data["hooks"]["PermissionRequest"][0]
    assert ask == {"type": "command", "exec": sys.executable, "args": ["-m", "aaw_core.hooks.on_pre_tool"],
                   "timeoutSec": hi.PRE_TOOL_TIMEOUT}
    # No PreToolUse: that one fires for every tool, also those Copilot would not ask about.
    assert "PreToolUse" not in data["hooks"]
    for entries in data["hooks"].values():
        assert all("bash" not in e and "powershell" not in e and "command" not in e for e in entries)


def test_the_hooks_file_follows_copilot_home(home, tmp_path, monkeypatch):
    monkeypatch.setenv("COPILOT_HOME", str(tmp_path / "elsewhere"))
    assert hi.update_copilot_hooks() == tmp_path / "elsewhere" / "hooks" / "aaw-core.json"


def test_uninstall_removes_our_file_and_leaves_another(home):
    ours = hi.update_copilot_hooks()
    theirs = ours.with_name("mine.json")
    theirs.write_text('{"version": 1, "hooks": {}}', encoding="utf-8")
    assert str(ours) in hi.remove_all()
    assert not ours.exists() and theirs.exists()


def test_a_file_of_that_name_that_is_not_ours_stays(home):
    path = hi.copilot_hooks_file()
    path.parent.mkdir(parents=True)
    path.write_text('{"version": 1, "hooks": {"Stop": [{"bash": "echo mine"}]}}', encoding="utf-8")
    assert str(path) not in hi.remove_all()
    assert path.exists()


def test_install_all_writes_it_only_when_copilot_is_installed(home, monkeypatch):
    monkeypatch.setattr(hi, "is_installed", lambda agent: agent == "copilot")
    assert "copilot" in hi.install_all(log=lambda _m: None)
    assert hi.copilot_hooks_file().exists()
    assert hi.detected_agents() == ["copilot"]


# ── the permission request ───────────────────────────────────────────────────


def test_a_permission_request_becomes_the_card_the_phone_knows():
    shell = on_pre_tool.normalize_payload("copilot", {
        "hookName": "permissionRequest", "sessionId": "s", "cwd": "/home/me/project", "toolName": "bash",
        "toolInput": {"command": "echo two > b.txt"}, "permissionSuggestions": []})
    assert (shell["tool_name"], shell["tool_input"]) == ("Bash", {"command": "echo two > b.txt"})
    assert on_pre_tool.build_question(shell["tool_name"], shell["tool_input"]) == "Run: echo two > b.txt"
    edit = on_pre_tool.normalize_payload("copilot", {"toolName": "edit", "toolInput": {"file_path": "/home/me/project/b.txt",
                                                                                      "diff": "+three"}})
    assert on_pre_tool.build_question(edit["tool_name"], edit["tool_input"]) == "Edit: /home/me/project/b.txt"
    fetch = on_pre_tool.normalize_payload("copilot", {"toolName": "web_fetch", "toolInput": {"url": "https://example.com/a"}})
    assert on_pre_tool.build_question(fetch["tool_name"], fetch["tool_input"]) == "Fetch: https://example.com/a"
    other = on_pre_tool.normalize_payload("copilot", {"toolName": "github-mcp-server-create_issue"})
    assert on_pre_tool.build_question(other["tool_name"], other["tool_input"]) == "Allow github-mcp-server-create_issue?"


def test_the_answers_are_in_copilots_words():
    assert on_pre_tool.approve_output("copilot") == ('{"behavior": "allow"}', 0)
    out, code = on_pre_tool.block_output("copilot")
    assert (json.loads(out), code) == ({"behavior": "deny", "message": "Denied from mobile app."}, 0)


# ── the session record ───────────────────────────────────────────────────────


def record(tmp_path, events) -> str:
    path = tmp_path / "session-state" / "abc" / "events.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps({"type": t, "data": d, "id": "x"}) + "\n" for t, d in events), encoding="utf-8")
    return str(path)


TURN = [
    ("session.start", {"sessionId": "abc", "copilotVersion": "1.0.123"}),
    ("session.model_change", {"newModel": "auto"}),
    ("user.message", {"content": "first"}),
    ("assistant.message", {"content": "the first answer", "model": "gpt-old", "toolRequests": []}),
    ("user.message", {"content": "create a.txt, then say done"}),
    ("assistant.message", {"content": "", "model": "mai-code-2-flash", "toolRequests": [{"name": "bash"}]}),
    ("tool.execution_complete", {"success": True}),
    ("assistant.message", {"content": "I will check it.", "model": "mai-code-2-flash", "toolRequests": [{"name": "view"}]}),
    ("assistant.message", {"content": "done", "model": "mai-code-2-flash", "toolRequests": [], "phase": "final_answer"}),
    ("assistant.turn_end", {"turnId": "3"}),
    ("hook.start", {"hookType": "agentStop"}),
]


def test_the_answer_is_the_newest_turns_last_text(tmp_path):
    path = record(tmp_path, TURN)
    assert on_stop_copilot.run({"hook_event_name": "Stop", "transcript_path": path}) == ("done", "", False, "")


def test_a_turn_that_said_nothing_does_not_repeat_the_one_before(tmp_path, monkeypatch):
    monkeypatch.setattr(on_stop_copilot, "ANSWER_WAIT_S", 0)
    path = record(tmp_path, TURN[:4] + [("user.message", {"content": "again"}),
                                        ("assistant.message", {"content": "", "toolRequests": [{"name": "bash"}]})])
    assert on_stop_copilot.response_from_transcript(path) == ""
    assert on_stop_copilot.response_from_transcript(str(tmp_path / "none.jsonl")) == ""


def test_a_line_still_being_written_is_skipped(tmp_path):
    path = record(tmp_path, TURN)
    with open(path, "a", encoding="utf-8") as f:
        f.write('{"type": "assistant.message", "data": {"content": "half')
    assert on_stop_copilot.response_from_transcript(path) == "done"


def test_session_end_is_final_and_carries_no_answer(tmp_path):
    path = record(tmp_path, TURN)
    assert on_stop_copilot.run({"hook_event_name": "SessionEnd", "reason": "complete", "transcript_path": path}) == \
        ("", "", True, "")


def test_the_model_is_the_one_that_wrote_the_newest_answer(tmp_path, monkeypatch):
    path = record(tmp_path, TURN)
    assert on_stop_claude.active_model({"transcript_path": path}, "copilot") == "mai-code-2-flash"
    # The other hooks name only the session: the record is found under Copilot's folder.
    monkeypatch.setenv("COPILOT_HOME", str(tmp_path))
    assert on_stop_copilot.session_model({"session_id": "abc"}) == "mai-code-2-flash"
    assert on_stop_copilot.session_model({"session_id": "../abc"}) == ""
    assert on_stop_copilot.session_model({"session_id": "new-session"}) == ""
    assert "copilot" in on_stop_claude.MODEL_AGENTS


# ── its screens ──────────────────────────────────────────────────────────────


def test_idle_and_working_are_told_apart_by_the_footer():
    assert detect.detect_idle_prompt(IDLE, "copilot") is True
    assert detect.detect_idle_prompt(WORKING, "copilot") is False
    assert detect.detect_idle_prompt(PERMISSION, "copilot") is False
    assert detect.detect_idle_prompt(TRUST, "copilot") is False


def test_a_turn_is_stopped_with_ctrl_c_and_only_while_it_runs():
    assert detect.interrupt_key(WORKING, "copilot") == "C-c"
    assert detect.interrupt_key(IDLE, "copilot") is None
    # An answer that quotes the legend is not a running turn.
    quoted = IDLE.replace(" done.", " Press ctrl+c interrupt to stop.")
    assert detect.interrupt_key(quoted, "copilot") is None


def test_its_own_permission_dialog_becomes_a_card_with_the_command():
    card = detect.detect_agent_menu(PERMISSION, "copilot")
    assert card is not None
    assert card["question"].split("\n") == ["Do you want to run this command?", "Sleep six seconds and write probe file",
                                            "sleep 6 && echo done-probe > p.txt"]
    assert card["options"] == ["Yes", "Yes, and don't ask again for `sleep` in this repo (/home/me/project)",
                               "No, and tell Copilot what to do differently (Esc to stop)"]
    assert (card["cursor"], card["arrows"], card["kind"]) == (0, True, "permission")
    assert detect.detect_agent_menu(IDLE, "copilot") is None
    assert detect.detect_agent_menu(WORKING, "copilot") is None


def test_the_trust_dialog_has_its_own_reader():
    trust = detect.detect_trust_dialog(TRUST, "copilot")
    assert trust is not None
    assert trust["options"] == ["Yes", "Yes, and remember this folder for future sessions", "No"]
    assert trust["keys"]["Yes"] == ["Enter"]
    assert trust["keys"]["No"] == ["Down", "Down", "Enter"]
    moved = TRUST.replace("│ ❯ 1. Yes ", "│   1. Yes ").replace("│   3. No (Esc)", "│ ❯ 3. No (Esc)")
    assert detect.detect_trust_dialog(moved, "copilot")["keys"]["Yes"] == ["Up", "Up", "Enter"]
    # The numbered-question reader leaves it to this one.
    assert detect.detect_agent_menu(TRUST, "copilot") is None
    assert detect.detect_trust_dialog(PERMISSION, "copilot") is None


def test_the_model_picker_becomes_a_card_of_the_models_that_can_be_chosen():
    card = detect.detect_agent_menu(MODEL_PICKER, "copilot")
    assert card is not None
    assert card["question"] == "Choose the model"
    # Group titles and the models the plan does not include are not rows the cursor stops on.
    assert card["options"] == ["Copilot Fusion ✓ · Standard", "llama3.2:latest · Discovered", "qwen2.5:latest · Discovered"]
    assert (card["cursor"], card["arrows"], card["menu"]) == (0, True, True)
    # The cursor on another row is the same menu: the arrows around the tier move with it.
    moved = MODEL_PICKER.replace(" ❯ Copilot Fusion ✓      ← Standard →", "   Copilot Fusion ✓      Standard    ") \
        .replace("   llama3.2:latest ", " ❯ llama3.2:latest ")
    again = detect.detect_agent_menu(moved, "copilot")
    assert (again["cursor"], again["hash"], again["options"]) == (1, card["hash"], card["options"])
    # One wide line of footer, as in a 200 column session.
    wide = MODEL_PICKER.replace(" add ·\n ctrl+x", " add · ctrl+x")
    assert detect.detect_agent_menu(wide, "copilot")["options"] == card["options"]
    assert detect.detect_idle_prompt(MODEL_PICKER, "copilot") is False
    assert detect.detect_idle_prompt(wide, "copilot") is False


def test_a_plan_with_one_model_still_gets_its_card():
    only = "\n".join(ln for ln in MODEL_PICKER.split("\n") if "Discovered" not in ln and "self-hosted" not in ln)
    assert detect.detect_agent_menu(only, "copilot")["options"] == ["Copilot Fusion ✓ · Standard"]


# On a light terminal Copilot shades its input field: a band above and below, no "❯".
BAND_TOP = "╻" + "▄" * 100
BAND_BOTTOM = "╹" + "▀" * 100
LIGHT_IDLE = f"""
 ● Model changed to: GitHub Copilot • Copilot Fusion for this session

 ~/site [⎇ main]
{BAND_TOP}
┃
{BAND_BOTTOM}
 ← open sidebar · Interactive · Manual Approval · / commands · ? help · tab next tab
"""


def test_a_light_terminal_draws_the_input_field_as_a_band():
    assert detect.detect_idle_prompt(LIGHT_IDLE, "copilot") is True
    typed = LIGHT_IDLE.replace("\n┃\n", "\n┃ hello there\n")
    assert detect.detect_idle_prompt(typed, "copilot") is True
    working = LIGHT_IDLE.replace(" ← open sidebar · Interactive", " ◉ Working ctrl+c interrupt · Interactive")
    assert detect.detect_idle_prompt(working, "copilot") is False
    assert detect.interrupt_key(working, "copilot") == "C-c"


def test_the_model_picker_on_a_light_terminal():
    rule = " " + "─" * 118
    light = (MODEL_PICKER.replace(rule + "\n ❯  Search models…\n" + rule,
                                  " " + "▄" * 118 + "\n  ❯  Search models…\n " + "▀" * 118))
    assert light != MODEL_PICKER
    card = detect.detect_agent_menu(light, "copilot")
    assert card["options"] == detect.detect_agent_menu(MODEL_PICKER, "copilot")["options"]
    assert detect.detect_idle_prompt(light, "copilot") is False
    # Text in the search field does not hide the list.
    assert detect.detect_agent_menu(light.replace("Search models…", "qwen"), "copilot")["cursor"] == 0


# ── its own question (the ask_user tool), and a session without a model (1.0.124) ──

QUESTION = f"""
 ❯ Ask me which color the button should be.

 ○ Asking user Which color should the button be?

{RULE}
 Copilot needs information.
 Which color should the button be?

 Button color:
   Red
 ❯ Blue
   Green
   Other (type your answer)

 ↑/↓ select · enter accept · ctrl+d decline · esc cancel
{RULE}
"""


def test_its_own_question_becomes_a_card_of_the_answers():
    card = detect.detect_agent_menu(QUESTION, "copilot")
    assert card is not None
    assert card["question"] == "Which color should the button be?\nButton color:"
    # The row for an answer in the user's own words is not one a card can carry.
    assert card["options"] == ["Red", "Blue", "Green"]
    assert (card["cursor"], card["arrows"], card["menu"], card["kind"]) == (1, True, True, "choice")
    assert detect.detect_idle_prompt(QUESTION, "copilot") is False
    # The cursor moved on the computer, and the row it left keeps its mark: the same card.
    moved = QUESTION.replace(" ❯ Blue", " ✓ Blue").replace("   Green", " ❯ Green")
    again = detect.detect_agent_menu(moved, "copilot")
    assert (again["cursor"], again["hash"], again["options"]) == (2, card["hash"], card["options"])
    # Other agents do not draw it, and the model picker's reader still goes first.
    assert detect.detect_agent_menu(QUESTION, "codex") is None
    assert detect.detect_agent_menu(MODEL_PICKER, "copilot")["question"] == "Choose the model"


NO_MODEL = f"""
 ● MCP Servers reloaded: 1 server connected

 ✗ No model is selected for this session. Choose a model with /model.

 /home/me/project                                                  Run on: This computer
{RULE}
❯ Add a test for the parser
{RULE}
 Interactive · Manual Approval · @ files/sessions · # issues
"""


class _Feed:
    def __init__(self):
        self.notifications, self.events = [], []

    def write_notification(self, message, level):
        self.notifications.append((level, message))

    def write_event(self, kind, payload, via=None):
        self.events.append((kind, payload))


def test_a_prompt_refused_for_want_of_a_model_is_said_and_the_picker_opens(monkeypatch):
    import time

    from aaw_core import daemon

    assert detect.copilot_has_no_model(NO_MODEL)
    assert not detect.copilot_has_no_model(IDLE)
    # Once a model was picked the old line is history.
    assert not detect.copilot_has_no_model(NO_MODEL.replace(" /home/me/project", " ● Model changed to: GitHub Copilot • Copilot Fusion\n /home/me/project"))

    keys, typed = [], []
    monkeypatch.setattr(tmux, "send_keys", lambda session, *k: keys.append((session, k)) or True)
    monkeypatch.setattr(tmux, "send_text", lambda text, session, agent="claude": typed.append((text, session, agent)) or True)
    monkeypatch.setattr(time, "sleep", lambda s: None)
    feed = _Feed()
    watch = {"text": "Add a test for the parser", "ts": time.monotonic()}
    daemon.watch_for_copilot_without_model(feed, "project-copilot", "copilot", NO_MODEL, watch)
    assert watch == {}
    assert feed.notifications == [("error", daemon.COPILOT_NO_MODEL_NOTICE)]
    assert feed.events[0][1]["content"] == daemon.COPILOT_NO_MODEL_NOTICE
    # The prompt left in the input is removed before the picker is asked for.
    assert keys == [("project-copilot", ("C-u",))] and typed == [("/model", "project-copilot", "copilot")]
    daemon.watch_for_copilot_without_model(feed, "project-copilot", "copilot", NO_MODEL, watch)  # said once
    assert len(feed.notifications) == 1

    # Not Copilot, no prompt of ours, or too long ago: nothing.
    for agent, watch in (("codex", {"text": "x", "ts": time.monotonic()}), ("copilot", {}),
                         ("copilot", {"text": "x", "ts": time.monotonic() - 999})):
        daemon.watch_for_copilot_without_model(feed, "s", agent, NO_MODEL, watch)
    assert len(feed.notifications) == 1 and len(typed) == 1


# Copilot 1.0.124 on Windows, an account whose policy does not allow the CLI (2026-12-09).
MODELS_FAILED = f"""
 Copilot v1.0.124 uses AI.            Getting started
 Check for mistakes.                  Use the tabs above to explore your sessions and pull requests

 ! Failed to load models: access denied by Copilot policy. (Request ID: FCD7:37259A:511A05:5AE7FA:6B1A0FB9)

   Check your Copilot CLI policy setting. https://github.com/settings/copilot/features

 ~\\ai_projects
{RULE}
❯
{RULE}
 ← open sidebar · Interactive · Manual Approval · / commands · ? help
"""
MODELS_FAILED_SAID = ("Failed to load models: access denied by Copilot policy. "
                      "Check your Copilot CLI policy setting. https://github.com/settings/copilot/features")


def test_copilot_that_cannot_load_its_models_is_said_in_the_conversation(monkeypatch):
    import time

    from aaw_core import daemon

    assert detect.copilot_models_failed(MODELS_FAILED) == MODELS_FAILED_SAID
    assert detect.copilot_models_failed(IDLE) == "" and detect.copilot_models_failed(NO_MODEL) == ""
    # An answer, or a model picked, after it: the line is history.
    assert detect.copilot_models_failed(MODELS_FAILED.replace(" ~\\ai_projects", " ● Here is the plan.\n ~\\ai_projects")) == ""
    assert detect.copilot_models_failed(MODELS_FAILED.replace(" ~\\ai_projects", " Model changed to: X\n ~\\ai_projects")) == ""

    keys = []
    monkeypatch.setattr(tmux, "send_keys", lambda session, *k: keys.append(k) or True)
    monkeypatch.setattr(tmux, "send_text", lambda *a, **kw: keys.append(a) or True)
    feed = _Feed()
    # Just sent: a turn may still be starting, so nothing is said yet.
    watch = {"text": "hello", "ts": time.monotonic()}
    daemon.watch_for_copilot_without_model(feed, "p-copilot", "copilot", MODELS_FAILED, watch)
    assert feed.notifications == [] and watch
    watch["ts"] = time.monotonic() - daemon.COPILOT_SETTLE_S - 1
    daemon.watch_for_copilot_without_model(feed, "p-copilot", "copilot", MODELS_FAILED, watch)
    notice = daemon.COPILOT_MODELS_FAILED_NOTICE.format(said=MODELS_FAILED_SAID)
    assert watch == {} and feed.notifications == [("error", notice)]
    assert feed.events[0][1] == {"role": "assistant", "content": notice, "agent": "copilot"}
    assert keys == []  # its screen is left alone: there is no model to pick
    daemon.watch_for_copilot_without_model(feed, "p-copilot", "copilot", MODELS_FAILED, watch)  # said once per message
    assert len(feed.notifications) == 1
