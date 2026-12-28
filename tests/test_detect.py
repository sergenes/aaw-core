"""The pane-scraping detectors, against synthetic panes shaped like the real widgets."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from aaw_core.host import detect

PERM_PANE = """\
⏺ Write(test999.md)
  ╭──────────────────────────────╮
  │ Do you want to create test999.md? │
  ╰──────────────────────────────╯
  ❯ 1. Yes
    2. Yes, and don't ask again for edits in this session
    3. No
"""

PLAN_MENU_PANE = """\
  Here is the plan:
  1. Refactor the auth module
  2. Add tests
  3. Update docs

  Ready to code?
  ❯ 1. Yes, and use auto mode
    2. Yes, manually approve edits
    3. Tell Claude what to change
"""

NUMBERED_LIST_PANE = """\
⏺ Three options:
  1. Yes we could do A
  2. No we should do B
❯ tell me more
"""

AQ_PANE = """\
  ☐ Color

  Pick your favorite
  color:

  ❯ 1. Red
       Red
    2. Blue                    ┌──────────────┐
       Blue                    │ preview text │
    3. Type something.         └──────────────┘
  ──────────────────────────────
    4. Chat about this

  Enter to select · ↑/↓ to navigate · Esc to cancel
"""

MULTI_PANE = """\
  ← ☐ Symptom ✔ Submit →

  Which apply?
  ❯ 1. [ ] Slow
    2. [x] Crashes
    3. Type something.
    4. Chat about this

  Enter to select · ↑/↓ to navigate · Esc to cancel
"""

# A real capture, Claude Code 2.1.303 (2026-10-20), single-select with descriptions.
AQ_REAL_PANE = """\
❯ Use the AskUserQuestion tool once to ask me which color I prefer, with the options Red, Blue and Green. Do nothing
  else and do not use any other tool.

────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
 ☐ Color

Which color do you prefer?

❯ 1. Red
     Choose red
  2. Blue
     Choose blue
  3. Green
     Choose green
  4. Type something.
────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
  5. Chat about this

Enter to select · ↑/↓ to navigate · Esc to cancel
"""

# Claude Code 2.1.303's /model picker in an 80x24 pane on a headless Linux box, captured
# live: two visible rows, ↓ on the last one (more below, cursor not on it), ✔ on the current
# choice, no "Enter to select" footer.
MODEL_PICKER_PANE = """\
✻ Churned for 9s · done 5:53 PM
▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔
   Select model
   Switch between Claude models. Your pick becomes the default for new
   sessions. For other/previous model names, specify with --model.

   ❯ 1. Default (recommended) ✔  Opus 5.5 · Best for everyday, complex tasks
   ↓ 2. Opus                     Opus 5.5 · Best for everyday, complex tasks
      … +3 models

   ◐ Medium effort (default) ←/→ to adjust

   Use /fast to turn on Fast mode (Opus 5.5).

   Enter to set as default · s to use this session only · Esc to cancel
"""

# Claude Code 2.1.309, 200x50, captured live 2026-10-23: /model typed while a turn had a
# background shell running. The agent's last ⏺ line is above the user's own "❯ /model"
# line, so it is history, not this menu's question.
MODEL_PICKER_MIDTURN_PANE = """\
 ▐▛███▛█   Claude Code v2.1.309
 ▝▝   ▝▝   ~/ai_projects/aaw-repro

  Updated to latest. Got 4 features, 28 bugfixes, and 13 other changes.
  code.claude.com/docs/en/changelog for details


❯ use the Bash tool to run: sleep 25 && date

⏺ The shell blocks sleep in the foreground, so I'll run the command in the background instead.

⏺ Bash(sleep 25 && date)
  ⎿  Running in the background (↓ to manage)
  ⎿  Allowed by auto mode classifier

⏺ The command is running in the background, because this shell doesn't allow sleep in the foreground. I'll get a notification when it finishes in about 25 seconds and will show you the date it prints
  then.

✻ Brewed for 9s · done 11:12 AM · 1 shell still running

❯ /model

────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
  Select model
  Switch between Claude models. Your pick becomes the default for new sessions. For other/previous model names, specify with --model.

    1.  Default (recommended)  Opus 5.5 · Best for everyday, complex tasks
  ❯ 2.  Opus 5.5 ✔             For complex work and everyday tasks
    3.  Fable 5.1              For your toughest challenges
    4.  Sonnet 5.5             Most efficient for simpler tasks
    5.  Haiku 5.5              Fastest for quick answers
    6.  Haiku 4.5              Fastest for quick answers
    7.  Sonnet 5               Efficient for routine tasks
    8.  Opus 5                 Best for everyday, complex tasks
    9.  Fable 5                Most capable for your hardest and longest-running tasks
  ↓ 10. Opus 4.8               Best for everyday, complex tasks
     … +3 models

  ◐ Medium effort (default) ←/→ to adjust

  Use /fast to turn on Fast mode (Opus 5.5).

  Enter to set as default · s to use this session only · Esc to cancel
"""

# Claude Code 2.1.309, 200x50, captured live 2026-10-23: a Bash tool approval.
BASH_APPROVAL_PANE = """\
 ▐▛███▛█   Claude Code v2.1.309
 ▝▝   ▝▝   ~/ai_projects/aaw-repro


❯ use the Bash tool to run: touch hello.txt

⏺ Bash(touch hello.txt)
  ⎿  Waiting…

────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
 Bash command
 Tip: auto mode handles these prompts for you — choose "switch to auto mode" below
 Create empty hello.txt file
╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌
 touch hello.txt
╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌
 Do you want to proceed?
 ❯ 1. Yes
   2. Yes, and always allow access to /Users/sergenes/ai_projects/aaw-repro from this project
   3. Yes, and switch to auto mode · auto mode handles these prompts for you
   4. No

 Esc to cancel · Tab to amend
"""

AQ_SCROLLING_PANE = """\
Which city?

     1. Austin
   ❯ 2. Boston
     3. Chicago
   ↓ 4. Denver
Enter to select · ↑↓ to navigate · Esc to cancel
"""

CURSOR_SHELL_PANE = """\
Run this command?
Not in allowlist: cd, printf, python3
 -> Run (once) (y)
    Add Shell(...) to allowlist? (tab)
    Run Everything (shift+tab)
    Skip & tell the agent what to do instead (esc or n)
"""

CURSOR_FETCH_PANE = """\
Web Fetch: https://example.com/page
Allow this web fetch?
 -> Fetch (y)
    Run Everything (shift+tab)
    Skip (esc or n)
"""


def test_permission_prompt_with_tool_call_question():
    perm = detect.detect_permission_prompt(PERM_PANE)
    assert perm is not None
    assert perm["question"] == "Write(test999.md)"
    assert perm["options"] == ["Yes", "Yes, and don't ask again for edits in this session", "No"]
    assert perm["structure"] == "opts=3;nums=1,2,3"
    assert len(perm["hash"]) == 32
    assert detect.is_yes_no_shaped(perm["options"])


def test_plan_menu_is_detected_by_cursor_only_and_is_not_yes_no_shaped():
    perm = detect.detect_permission_prompt(PLAN_MENU_PANE)
    assert perm is not None  # the earlier "1. 2. 3." plan steps are a separate, ignored group
    assert perm["options"][0] == "Yes, and use auto mode"
    assert not detect.is_yes_no_shaped(perm["options"])  # so auto-approve must not send "1"


def test_numbered_list_followed_by_input_is_not_a_prompt():
    assert detect.detect_permission_prompt(NUMBERED_LIST_PANE) is None
    assert detect.detect_permission_prompt("just prose\n") is None


def test_ask_user_question_single_select_with_preview_panel():
    aq = detect.detect_ask_user_question(AQ_PANE)
    assert aq is not None
    assert aq["question"] == "Pick your favorite color:"  # wrapped question is re-joined
    assert aq["options"] == ["Red", "Blue"]  # preview panel stripped, meta rows dropped
    assert detect.detect_multiselect_prompt(AQ_PANE) is None  # no Submit tab
    assert detect.detect_ask_user_question("no footer here") is None


def test_permission_detector_leaves_ask_user_question_pickers_alone():
    # The picker is a numbered menu with a ❯ cursor too, so the permission detector used to
    # claim it first (its meta rows as options, nearby prose as the question) and the
    # phone showed the wrong question text. Reproduced on Claude Code 2.1.303.
    for pane in (AQ_PANE, MULTI_PANE, AQ_REAL_PANE):
        assert detect.detect_permission_prompt(pane) is None
    aq = detect.detect_ask_user_question(AQ_REAL_PANE)
    assert aq is not None
    assert aq["question"] == "Which color do you prefer?"
    assert aq["options"] == ["Red", "Blue", "Green"]
    # The footer can scroll out of a short capture; the meta rows still give it away.
    no_footer = AQ_REAL_PANE.split("\nEnter to select")[0]
    assert detect.detect_permission_prompt(no_footer) is None
    # Real permission menus and the plan menu are untouched.
    assert detect.detect_permission_prompt(PERM_PANE) is not None
    assert detect.detect_permission_prompt(PLAN_MENU_PANE) is not None


def test_scrolling_menus_count_their_edge_rows():
    """A scrolling menu marks its first or last visible row with ↑ or ↓ in the cursor
    column. The /model picker on a headless box (80x24, two visible rows, ↓ on row 2) was
    one option to the detector, so no menu: /model from the phone showed nothing."""
    perm = detect.detect_permission_prompt(MODEL_PICKER_PANE)
    assert perm is not None
    assert [o.split(" · ")[0] for o in perm["options"]] == ["Default (recommended)", "Opus"]
    assert "✔" not in perm["options"][0]  # the current-choice mark is not part of the name
    assert perm["cursor"] == 0
    assert perm["question"] == "Select model"  # the menu's own title, the card's text
    assert perm["menu"] is True
    aq = detect.detect_ask_user_question(AQ_SCROLLING_PANE)
    assert aq is not None
    assert aq["options"] == ["Austin", "Boston", "Chicago", "Denver"]
    # A plain permission menu reports the cursor too; the plan menu has it on row 1.
    assert detect.detect_permission_prompt(PERM_PANE)["cursor"] == 0


def test_multiselect_is_left_to_the_chat_about_this_fallback():
    assert detect.detect_ask_user_question(MULTI_PANE) is None  # checkbox rows: no phone UI
    ms = detect.detect_multiselect_prompt(MULTI_PANE)
    assert ms is not None
    assert ms["label"] == "Symptom" and ms["down_presses"] == 3


def test_cursor_native_prompt_variants_and_session_keys():
    shell = detect.detect_cursor_native_prompt(CURSOR_SHELL_PANE)
    assert shell is not None
    assert shell["question"].startswith("Run this command? Not in allowlist")
    assert shell["options"] == ["Yes", "Yes for this session", "No"]
    assert shell["session_key"] == "Tab"  # "(tab)" offered
    fetch = detect.detect_cursor_native_prompt(CURSOR_FETCH_PANE)
    assert fetch is not None
    assert "https://example.com/page" in fetch["question"]
    assert fetch["session_key"] == "BTab"  # only "(shift+tab)" offered
    assert detect.detect_cursor_native_prompt("Run this command?\n(y) only, no esc option") is None
    assert detect.CURSOR_NATIVE_ANSWER_KEYS == {"Yes": "y", "No": "n"}


def test_idle_detectors():
    assert detect.detect_idle_prompt("some output\n────────\n❯ \n")
    assert not detect.detect_idle_prompt("⠋ Thinking\n❯ \n")  # spinner: busy
    assert not detect.detect_idle_prompt("no prompt at all")


def test_idle_prompt_claude_2x_turn_is_busy():
    # Claude Code 2.x mid-turn (real 2.1.284 capture): new spinner glyphs, the ❯ composer
    # visible, and "esc to interrupt" in the shortcut row. This pane once read as idle and
    # killed the phone's working indicator seconds into the turn.
    mid_turn = (
        "❯ Please run the shell command sleep 45 and then write a summary.\n"
        "· Pouncing… (2s · thinking)\n"
        "────────\n"
        "❯ \n"
        "────────\n"
        "  ⏸ manual mode on · esc to interrupt · ← 1 agent\n")
    assert not detect.detect_idle_prompt(mid_turn)
    # The real idle prompt: the shortcut row shows "? for shortcuts" instead, and the
    # finished-turn line ("✻ ... · done ...") must not read as a spinner.
    idle = (
        "✻ Sautéed for 4m 26s · done Sunday 10:34 PM\n"
        "────────\n"
        "❯ \n"
        "────────\n"
        "  ⏸ manual mode on · ? for shortcuts · ← 1 agent\n")
    assert detect.detect_idle_prompt(idle)
    assert detect.detect_gemini_idle(" >   Type your message or @path/to/file")
    assert not detect.detect_gemini_idle("✦ generating")
    assert detect.detect_cursor_idle("...\n-> Add a follow-up")
    assert not detect.detect_cursor_idle("still working")


def test_cursor_error_prefers_chat_message():
    pane = ("Error: usage limit\n"
            "chatMessage: *You have hit your usage limit.\n"
            "It resets on Monday.*\n"
            "spendLimits: ...\n")
    assert detect.detect_cursor_error(pane) == "You have hit your usage limit. It resets on Monday."
    assert detect.detect_cursor_error("Error: something terse\n") == "something terse"
    assert detect.detect_cursor_error("all good") == ""


def test_claude_retry_banner():
    retry = detect.detect_claude_retry("✻ Connection dropped (ECONNRESET) · Retrying in 10s · attempt 6/10\n"
                                       "──────────\n❯ \n──────────\n")
    assert retry == {"message": "Connection dropped (ECONNRESET)", "attempt": 6, "total": 10}
    assert detect.detect_claude_retry("Retrying later") is None
    assert detect.CLAUDE_RETRY_ALERT_ATTEMPT == 3


def test_gemini_response_extraction():
    pane = ("✦ Here is the answer.\n"
            "  It has two lines.\n"
            "─────────────────────\n"
            " >   Type your message or @path/to/file\n")
    assert detect.extract_gemini_response(pane) == "Here is the answer.\nIt has two lines."
    assert detect.extract_gemini_response("no diamond") == ""


def test_pane_input_is_empty_distinguishes_input_box_from_dialogs():
    assert detect.pane_input_is_empty("output\n────────────\n❯ \n") is True
    assert detect.pane_input_is_empty("output\n────────────\n❯ half typed\n") is False
    assert detect.pane_input_is_empty(AQ_PANE) is None  # the dialog's "❯ 1. Red" is not an input box
    assert detect.pane_input_is_empty("nothing") is None


def test_last_logged_assistant_message(tmp_path):
    log = tmp_path / "p.jsonl"
    assert detect.last_logged_assistant_message(log) == ""
    log.write_text("\n".join([
        json.dumps({"type": "message", "role": "user", "content": "q"}),
        json.dumps({"type": "message", "role": "assistant", "content": "first"}),
        "broken",
        json.dumps({"type": "message", "role": "assistant", "content": "last"}),
    ]), encoding="utf-8")
    assert detect.last_logged_assistant_message(log) == "last"


def test_codex_update_dialog_owns_the_keyboard():
    # Seen 2026-09-05 on a brew-installed Codex; a phone message typed into it picked
    # "Update now" and ran brew upgrade.
    pane = ("Update available: 0.141.0 -> 0.153.4\n  1. Update now (runs brew upgrade --cask codex)\n"
            "  2. Skip\n  3. Skip until next version\nPress enter to continue\n")
    assert detect.detect_codex_update_dialog(pane)
    assert detect.dialog_is_open(pane, "codex")
    assert not detect.dialog_is_open(pane, "claude")  # Claude never draws it
    assert not detect.detect_codex_update_dialog("› Ask Codex to do anything\n")


def test_dialog_is_open():
    assert detect.dialog_is_open(PERM_PANE, "claude")
    assert detect.dialog_is_open(AQ_PANE, "claude")
    assert detect.dialog_is_open(MULTI_PANE, "claude")
    assert detect.dialog_is_open(CURSOR_SHELL_PANE, "cursor")
    assert not detect.dialog_is_open(CURSOR_SHELL_PANE, "claude")  # the Cursor widget is cursor-only
    assert not detect.dialog_is_open("output\n────\n❯ \n", "claude")


def _claude_folder(project) -> str:
    """The name Claude Code gives a folder's history: the separators, "_", "." and, on
    Windows, the drive's ":" each become "-"."""
    name = str(project)
    for ch in "/\\:_.$":
        name = name.replace(ch, "-")
    return name


def test_has_claude_history_encodes_the_path_like_claude(tmp_path, monkeypatch):
    monkeypatch.setattr("aaw_core.host.detect.Path.home", lambda: tmp_path)
    project = tmp_path / "ai_projects" / "x.y"
    hist = tmp_path / ".claude" / "projects" / _claude_folder(project)
    assert not detect.has_claude_history(project)
    hist.mkdir(parents=True)
    assert not detect.has_claude_history(project)  # a folder with no transcript does not count
    (hist / "s.jsonl").write_text("{}", encoding="utf-8")
    assert detect.has_claude_history(project)


def test_strip_ansi():
    assert detect.strip_ansi("\x1b[31mred\x1b[0m \x1b[?25hcursor") == "red cursor"


TRUST_PANE = """
 Accessing workspace:
 /home/scoot/dev/aaw-test
 Quick safety check: Is this a project you created or one you trust? (Like your
 own code, a well-known open source project, or work from your team). If not,
 take a moment to review what's in this folder first.
 Claude Code'll be able to read, edit, and execute files here.
 Security guide
 ❯ No, exit
   Yes, I trust this folder
 Enter to confirm · Esc to cancel
"""


def test_claude_trust_dialog_is_a_dialog_not_an_idle_prompt():
    d = detect.detect_claude_trust_dialog(TRUST_PANE)
    assert d["folder"] == "/home/scoot/dev/aaw-test"
    assert d["options"] == ["Yes, I trust this folder", "No, exit"]
    assert d["question"].endswith(": /home/scoot/dev/aaw-test")
    assert detect.detect_idle_prompt(TRUST_PANE) is False
    assert detect.detect_permission_prompt(TRUST_PANE) is None
    assert detect.dialog_is_open(TRUST_PANE, "claude") is True
    assert detect.dialog_is_open(TRUST_PANE, "codex") is False
    assert detect.detect_claude_trust_dialog("❯ \n") is None
    assert detect.is_yes_no_shaped(d["options"])


def test_resumes_conversation_matches_agent_command(tmp_path, monkeypatch):
    from aaw_core.host import tmux

    monkeypatch.setattr("aaw_core.host.detect.Path.home", lambda: tmp_path)
    project = tmp_path / "proj"
    project.mkdir()
    assert not tmux.resumes_conversation("claude", project)
    assert tmux.agent_command("claude", project) == "claude"
    hist = tmp_path / ".claude" / "projects" / _claude_folder(project)
    hist.mkdir(parents=True)
    (hist / "s.jsonl").write_text("{}", encoding="utf-8")
    assert tmux.resumes_conversation("claude", project)
    assert tmux.agent_command("claude", project) == "claude --continue"
    for agent in ("codex", "gemini", "grok", "cursor"):
        assert not tmux.resumes_conversation(agent, project)  # always a fresh conversation
    assert not tmux.resumes_conversation("claude", None)


@pytest.mark.unix_only
def test_create_session_pause_holds_in_zsh_not_just_bash(tmp_path, monkeypatch):
    """A crashing agent must leave its error on screen. `read -p` is a bash-ism that in zsh
    returns at once, so the pane would exit and the crash vanish (seen live: a broken codex
    binary). The launch command must use a portable pause instead."""
    from aaw_core.host import tmux

    captured = {}

    def fake_run(args, **kwargs):
        captured["args"] = args
        captured["cmd"] = args[-1]  # the full command string is the last arg
        return subprocess.CompletedProcess(args, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(tmux, "tmux_run", fake_run)
    ok, err = tmux.create_session("aaw-p", str(tmp_path), "codex", "p")
    assert ok and err == ""
    # A detached session defaults to 80x24 and Claude Code folds its pickers to fit
    # ("… +9 models" on a headless box); an explicit size gives them room.
    args = captured["args"]
    assert args[args.index("-x") + 1] == "200" and args[args.index("-y") + 1] == "50"
    cmd = captured["cmd"]
    assert "read -p" not in cmd           # the bash-ism is gone
    assert "printf 'Press Enter" in cmd   # a portable prompt
    assert "read -r" in cmd               # a bare read that blocks in bash and zsh
    assert tmux.SESSION_ENDED_SENTINEL in cmd


def test_a_menu_the_user_opened_is_titled_by_its_header_not_the_last_tool_line():
    """2026-10-23: /model opened mid-turn reached the phone titled with the agent's last
    tool line (its git commit) and labeled a permission prompt."""
    perm = detect.detect_permission_prompt(MODEL_PICKER_MIDTURN_PANE)
    assert perm is not None and perm["menu"] is True
    assert perm["question"] == "Select model"
    assert len(perm["options"]) == 10 and perm["options"][0].startswith("Default (recommended)")
    assert perm["cursor"] == 1  # ❯ on the current model, row 2
    assert not detect.is_yes_no_shaped(perm["options"])


def test_a_tool_approval_keeps_its_tool_line_and_is_not_a_menu():
    perm = detect.detect_permission_prompt(BASH_APPROVAL_PANE)
    assert perm is not None and perm["menu"] is False
    assert perm["question"] == "Bash(touch hello.txt)"
    assert perm["options"][0] == "Yes" and perm["options"][-1] == "No"
    for pane in (PERM_PANE, PLAN_MENU_PANE):  # the older shapes are approvals too
        assert detect.detect_permission_prompt(pane)["menu"] is False


MCP_ONE_PANE = """
  New MCP server found in this project: a

  MCP servers may execute code or access system resources. All tool calls require approval.

    Use this MCP server
    Use this and all future MCP servers in this project
  ❯ Continue without using this MCP server

  Enter to confirm · Esc to cancel
"""

MCP_MANY_PANE = """
  2 new MCP servers found in this project
  Select any you wish to enable.

  MCP servers may execute code or access system resources. All tool calls require approval.

  ❯ [ ] fetch
    [✔] sequential-thinking
       Enable selected

 Space to select · Esc to reject all
"""


def test_a_single_mcp_server_is_a_menu_for_the_phone():
    d = detect.detect_claude_mcp_dialog(MCP_ONE_PANE)
    assert d["mode"] == "menu" and d["cursor"] == 2 and len(d["options"]) == 3
    assert detect.mcp_menu_keys(d, d["options"][0]) == ["Up", "Up", "Enter"]
    assert detect.mcp_menu_keys(d, d["options"][2]) == ["Enter"]
    assert detect.mcp_menu_keys(d, "nonsense") is None


def test_several_mcp_servers_are_enable_or_skip_all():
    d = detect.detect_claude_mcp_dialog(MCP_MANY_PANE)
    assert d["options"] == ["Enable all", "Skip all"] and "fetch, sequential-thinking" in d["question"]
    assert d["rows"] == [("fetch", False), ("sequential-thinking", True)] and d["cursor"] == 0
    done = detect.detect_claude_mcp_dialog(MCP_MANY_PANE.replace("  ❯ [ ] fetch", "    [ ] fetch")
                                           .replace("       Enable selected", "  ❯    Enable selected"))
    assert done["cursor"] == 2


def test_a_scrolled_mcp_checklist_says_how_many_are_out_of_view():
    d = detect.detect_claude_mcp_dialog(MCP_MANY_PANE.replace("2 new MCP", "8 new MCP"))
    assert d["count"] == 8 and "and 6 more" in d["question"]


def test_mcp_dialogs_are_dialogs_not_an_idle_prompt():
    for pane in (MCP_ONE_PANE, MCP_MANY_PANE):
        assert detect.detect_idle_prompt(pane) is False
        assert detect.dialog_is_open(pane, "claude") is True
        assert detect.dialog_is_open(pane, "codex") is False
    assert detect.detect_claude_mcp_dialog("❯ \n") is None


def test_idle_prompt_narrow_pane_mid_turn_is_busy():
    # Real 2.1.325 captures, 2026-11-14: at 32 columns the shortcut row is cut before
    # "interrupt", and the daemon wrote idle two seconds into a 20-second turn.
    cut_hint = (
        "✢ Photosynthesizing… (17s · ↓ 2\n"
        "39 tokens)\n"
        "────────────────────────────────\n"
        "❯ \n"
        "────────────────────────────────\n"
        "  ⏸ manual mode on · esc to i…\n")
    assert not detect.detect_idle_prompt(cut_hint)
    # Auto mode's longer label can push the hint out entirely: the status line still tells.
    no_hint = (
        "✢ Photosynthesizing… (17s · ↓ 239 tokens)\n"
        "────────\n"
        "❯ \n"
        "────────\n"
        "  ⏵⏵ auto mode on (shift+tab to cyc…\n")
    assert not detect.detect_idle_prompt(no_hint)
    # The same narrow pane at rest: a finished-turn line and a cut row with no hint in it.
    idle = (
        "✻ Baked for 17m 15s · done 11:21 AM\n"
        "────────\n"
        "❯ \n"
        "────────\n"
        "  ⏵⏵ auto mode on (shift+tab to cycle) · ← 1 agent · h…\n")
    assert detect.detect_idle_prompt(idle)
    # An ellipsis after "esc" that is not the hint ("escape…") does not hold idle back.
    assert detect.detect_idle_prompt("see escape…\n────────\n❯ \n")


# ── Cursor's transcript folder ──────────────────────────────────────────────────

def _cursor_transcript(home, folder: str, workspace: str | None, name: str = "t1") -> str:
    base = home / ".cursor" / "projects" / folder
    path = base / "agent-transcripts" / name / f"{name}.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("{}\n", encoding="utf-8")
    if workspace is not None:
        (base / ".workspace-trusted").write_text(json.dumps({"workspacePath": workspace}), encoding="utf-8")
    return str(path)


def test_cursor_transcript_for_a_plain_path(tmp_path, monkeypatch):
    monkeypatch.setattr(detect.Path, "home", lambda: tmp_path)
    expected = _cursor_transcript(tmp_path, "Users-x-proj", None)
    assert detect.cursor_latest_transcript("/Users/x/proj") == expected


def test_cursor_transcript_when_a_component_starts_with_a_dash(tmp_path, monkeypatch):
    """Cursor writes one "-" for "/-": the old guess, one "-" per character, looked for
    "tmp-c--Users-x-proj" and found nothing, so the turn's answer never reached the feed."""
    monkeypatch.setattr(detect.Path, "home", lambda: tmp_path)
    expected = _cursor_transcript(tmp_path, "tmp-c-Users-x-proj", None)
    assert detect.cursor_latest_transcript("/tmp/c/-Users-x/proj") == expected


def test_cursor_transcript_found_by_the_recorded_workspace(tmp_path, monkeypatch):
    """Whatever Cursor names the folder, the workspace path it recorded inside decides."""
    monkeypatch.setattr(detect.Path, "home", lambda: tmp_path)
    project = tmp_path / "work" / "proj"
    project.mkdir(parents=True)
    expected = _cursor_transcript(tmp_path, "some-name-1a2b3c4", str(project))
    _cursor_transcript(tmp_path, "other-project", str(tmp_path / "elsewhere"))
    assert detect.cursor_latest_transcript(str(project)) == expected


def test_cursor_transcript_skips_a_folder_recorded_for_another_path(tmp_path, monkeypatch):
    """"/a/b" and "/a-b" give the same folder name; the recorded workspace tells them apart."""
    monkeypatch.setattr(detect.Path, "home", lambda: tmp_path)
    _cursor_transcript(tmp_path, "a-b", "/a-b")
    assert detect.cursor_latest_transcript("/a/b") is None


def test_a_pane_whose_agent_ended_is_not_at_the_idle_prompt():
    """2026-11-28: a killed Claude left its last frame drawn, and the ❯ in it read as the
    idle prompt for days. The start script's ended line under it says the agent is gone."""
    frame = "⏺ All done.\n\n────\n❯ \n────\n  ? for shortcuts\n"
    assert detect.detect_idle_prompt(frame)
    ended = frame + "--- session ended ---\nPress Enter to close \n"
    assert detect.session_ended(ended)
    assert not detect.detect_idle_prompt(ended)
    # the line quoted inside an answer, with the agent still running, is not the end
    quoted = "⏺ The script prints --- session ended --- when it exits.\n\n" + frame
    assert not detect.session_ended(quoted)
    assert detect.detect_idle_prompt(quoted)


def test_views_that_swallow_typed_text_are_closed_first():
    """Captured 2026-12-06: Claude Code's transcript view and Codex's /diff pager."""
    claude = ("❯ Reply with just the word ONE.\n\n⏺ ONE\n✻ Worked for 2s · done 12:38 PM\n"
              + "─" * 60 + "\n  Showing detailed transcript · ctrl+o to toggle · ctrl+e to show all\n")
    assert detect.blocking_view_key(claude, "claude") == "C-o"
    assert detect.blocking_view_key(claude, "codex") is None
    codex = ("~\n~\n" + "─" * 60 + "\n ↑/↓ to scroll · pgup/pgdn to page · home/end to jump\n q close\n")
    assert detect.blocking_view_key(codex, "codex") == "q"
    idle_codex = "› Ask Codex to do anything\n  GPT-6-Luna medium · ~/proj\n  ← for agents · ? for shortcuts\n"
    assert detect.blocking_view_key(idle_codex, "codex") is None
    # an answer that merely mentions the words is not the view
    assert detect.blocking_view_key("⏺ Press q close to quit the pager.\n❯ \n", "codex") is None


def _menu_screen(name: str) -> str:
    return (Path(__file__).parent / "fixtures" / "menus" / f"{name}.txt").read_text(encoding="utf-8")


def test_codex_menus_become_cards():
    """Captured 2026-12-06 from Codex 0.162.1: /model, then its reasoning level."""
    m = detect.detect_agent_menu(_menu_screen("codex-open"), "codex")
    assert m["question"] == "Select Model and Effort" and m["menu"] and m["arrows"]
    assert m["options"][0] == "GPT-6.2-Sol · Fast, go-to model for coding and everyday work."
    assert len(m["options"]) == 8 and m["cursor"] == 6 and m["options"][6].startswith("GPT-6-Luna (current)")
    level = detect.detect_agent_menu(_menu_screen("codex-second"), "codex")
    assert level["question"] == "Select Reasoning Level for GPT-5.6-Sol"
    assert level["options"][0].startswith("Low (default)") and level["cursor"] == 0
    assert detect.detect_agent_menu(_menu_screen("codex-typed"), "codex") is None
    # moving the cursor is the same menu
    moved = _menu_screen("codex-open").replace("› 7.", "  7.").replace("  2. GPT-6.2-Astra", "› 2. GPT-6.2-Astra")
    assert detect.detect_agent_menu(moved, "codex")["hash"] == m["hash"]


def test_codex_approvals_on_the_screen_are_questions_not_menus():
    """An approval on Codex's screen is one the hook did not decide (a sandbox escalation,
    2026-12-06): it is a screen question, sent once no hook card waits (the daemon checks)."""
    approval = ("  Would you like to run the following command?\n\n  $ rm -rf build\n\n"
                "› 1. Yes, proceed (y)\n  2. Yes, and don't ask again for this command (p)\n"
                "  3. No, and tell Codex what to do differently (esc)\n\n  Press enter to confirm or esc to cancel\n")
    q = detect.detect_agent_menu(approval, "codex")
    assert q["screen"] and q["kind"] == "permission" and q["question"].startswith("Would you like to run")


def test_gemini_menus_become_cards():
    m = detect.detect_agent_menu(_menu_screen("gemini-open"), "gemini")
    assert m["question"] == "Select Model" and m["options"] == ["Auto", "Manual"] and m["cursor"] == 0
    assert detect.detect_agent_menu(_menu_screen("gemini-down"), "gemini")["cursor"] == 1
    assert detect.detect_agent_menu(_menu_screen("gemini-typed"), "gemini") is None
    assert detect.detect_agent_menu(_menu_screen("gemini-open"), "codex") is None
    approval = ("│ Allow execution of: 'ls'?   │\n│ ● 1. Allow once │\n│   2. Allow for this session │\n"
                "│   3. No, suggest changes (esc) │\n│ (Press Esc to close) │\n")
    q = detect.detect_agent_menu(approval, "gemini")  # not a menu: a screen question
    assert q["screen"] and q["question"] == "Allow execution of: 'ls'?" and q["options"][0] == "Allow once"


def test_grok_build_pickers_become_cards_and_command_lists_do_not():
    m = detect.detect_agent_menu(_menu_screen("grok-open"), "grok")
    assert m["question"] == "/model: choose one" and m["cursor"] == 0
    assert m["options"][0].startswith("Grok 4.7 (current)")
    assert detect.detect_agent_menu(_menu_screen("grok-open"), "cursor") == m  # cursor-agent is Grok Build too
    assert detect.detect_agent_menu(_menu_screen("grok-typed"), "grok") is None  # "/" commands while typing
    assert detect.detect_agent_menu(_menu_screen("grok-closed"), "grok") is None


def test_menus_of_other_agents_are_answered_with_arrows():
    from aaw_core import daemon
    assert daemon.answer_keys(1, 6, arrows=True) == ["Up"] * 5 + ["Enter"]
    assert daemon.answer_keys(7, 6, arrows=True) == ["Down", "Enter"]
    assert daemon.answer_keys(0, 0, arrows=True) == ["Enter"]
    assert daemon.answer_keys(1, None, arrows=True) == ["Down", "Enter"]


def test_each_agent_at_its_prompt_is_idle():
    """2026-12-06: after picking a model Codex, Gemini and Grok Build stayed "working":
    no hook reports a command that runs no turn, and only Claude's prompt was known."""
    codex_idle = ("• Model changed to gpt-6-luna medium\n\n› Ask Codex to do anything\n\n"
                  "  GPT-6-Luna medium · ~/proj\n  ← for agents · ? for shortcuts\n")
    assert detect.detect_idle_prompt(codex_idle, "codex")
    assert not detect.detect_idle_prompt(_menu_screen("codex-typed"), "codex")  # its command list is open
    codex_busy = "• Working (1s • esc to interrupt)\n› Ask Codex to do anything\n  ? for shortcuts\n"
    assert not detect.detect_idle_prompt(codex_busy, "codex")
    assert detect.detect_idle_prompt(_menu_screen("work-gemini-idle"), "gemini")
    assert detect.detect_idle_prompt(_menu_screen("work-gemini-done"), "gemini")
    assert not detect.detect_idle_prompt(_menu_screen("work-gemini-busy1"), "gemini")
    assert detect.detect_idle_prompt(_menu_screen("grok-closed"), "grok")
    grok_busy = ("   ⠸ Waiting for response… 2.0s   [stop]\n  ╭────╮\n  │ ❯   │\n  ╰────╯\n"
                 "  Shift+Tab:mode  │  Ctrl+c:cancel  │  Ctrl+x:shortcuts   [unified]\n")
    assert not detect.detect_idle_prompt(grok_busy, "grok")
    assert not detect.detect_idle_prompt(_menu_screen("scoot-after"), "scoot")  # left to its hooks


def test_grok_build_2_0_25_menus_are_read_in_a_narrow_and_in_a_wide_terminal():
    """2026-12-24: `/model` sent from a desktop app showed nothing. Grok Build 2.0.25 gives
    each model a description, which wraps to a row of its own at 80 columns (four models
    were read as eight options), and at 200 columns it draws a side column of sessions, so
    every row started with it and no menu was found at all."""
    narrow = detect.detect_agent_menu(_menu_screen("grok25-narrow-open"), "grok")
    assert narrow["question"] == "/model: choose one" and narrow["cursor"] == 0 and narrow["arrows"]
    assert narrow["options"] == [
        "Auto · Balanced quality and speed, recommended for most tasks",
        "Grok 4.7 (current) · SpaceXAI's most powerful model, built for complex coding and knowledge work.",
        "Grok 4.6 · The predecessor to Grok 4.7, built for complex coding and knowledge work.",
        "Composer 2.5 · Cursor's fast and efficient model -- great for everyday use."]
    wide = detect.detect_agent_menu(_menu_screen("grok25-wide-open"), "grok")
    assert wide["options"][:4] == narrow["options"] and len(wide["options"]) == 8 and wide["cursor"] == 0
    assert wide["options"][4].startswith("Claude Opus 5.6 · ")
    # after the model its effort is asked, with the command and the model in the input
    effort = detect.detect_agent_menu(_menu_screen("grok25-wide-effort"), "grok")
    assert effort["question"] == "/model Grok 4.6: choose one"
    assert effort["options"] == ["Low", "Medium", "High", "Extra High"] and effort["cursor"] == 2
    # the earlier look still reads, and a list of commands being typed is still no card
    assert detect.detect_agent_menu(_menu_screen("grok-open"), "grok")["question"] == "/model: choose one"
    assert detect.detect_agent_menu(_menu_screen("grok-typed"), "grok") is None
    assert detect.detect_agent_menu(_menu_screen("grok25-wide-idle"), "grok") is None


def test_grok_builds_side_column_hides_nothing_from_the_other_readers():
    wide_idle = _menu_screen("grok25-wide-idle")
    assert detect.grok_main_column(wide_idle) != wide_idle
    assert all("New Agent" not in row for row in detect.grok_main_column(wide_idle).split("\n"))
    assert detect.grok_main_column(_menu_screen("grok-closed")) == _menu_screen("grok-closed")  # no column: as it is
    assert detect.grok_main_column(_menu_screen("grok25-narrow-open")) == _menu_screen("grok25-narrow-open")
    assert detect.detect_idle_prompt(wide_idle, "grok")
    assert detect.interrupt_key(wide_idle, "grok") is None  # Ctrl+C at rest would quit it
    column = "  Sessions                             │"
    working = "\n".join(column + row for row in (
        ["  ❯ hey", ""] * 5 + ["   ⠸ Waiting for response… 2.0s   [stop]", "  ╭────╮", "  │ ❯   │", "  ╰────╯",
                               "  Shift+Tab:mode  │  Ctrl+c:cancel  │  Ctrl+x:shortcuts   [unified]", ""]))
    assert not detect.detect_idle_prompt(working, "grok") and detect.interrupt_key(working, "grok") == "C-c"
    assert detect.turn_running(working, "grok") and not detect.turn_running(wide_idle, "grok")


def test_a_screen_no_reader_knows_becomes_a_plain_card():
    """The catch for the next change of an agent's look: after a command, a screen that is
    neither the prompt nor a running turn goes out as it is, with the keys to answer it.
    Grok Build's /hooks view lies over the conversation with the input box still under it."""
    card = detect.unread_screen(_menu_screen("grok25-wide-hooks-view"), "grok")
    assert card["unread"] and card["menu"] and not card["arrows"]
    assert card["options"] == ["Enter", "Down", "Up", "Esc (close)"]
    assert card["option_keys"] == [["Enter"], ["Down"], ["Up"], ["Escape"]]
    assert "Esc close" in card["question"] and "New Agent" not in card["question"]
    assert all(len(row) <= 110 for row in card["question"].split("\n"))
    assert detect.unread_screen(_menu_screen("grok25-wide-hooks-view"), "grok")["hash"] == card["hash"]
    # at the prompt, in a turn, and for agents whose prompt is not read here: nothing
    assert detect.unread_screen(_menu_screen("grok25-wide-idle"), "grok") is None
    assert detect.unread_screen(_menu_screen("grok-closed"), "grok") is None
    assert detect.unread_screen(_menu_screen("work-gemini-idle"), "gemini") is None
    assert detect.unread_screen(_menu_screen("work-gemini-busy1"), "gemini") is None
    assert detect.unread_screen(_menu_screen("scoot-open"), "scoot") is None
    assert detect.unread_screen("some old Grok CLI screen\n> \n", "grok") is None  # not Grok Build
    claude_idle = "⏺ Done.\n\n────────────\n❯ \n────────────\n  ? for shortcuts\n"
    assert detect.unread_screen(claude_idle, "claude") is None
    claude_view = "  Settings\n\n   Theme        dark\n   Verbose      off\n\n  Esc to close\n"
    assert detect.unread_screen(claude_view, "claude")["question"].endswith("Esc to close")
    claude_busy = "✻ Thinking… (3s · esc to interrupt)\n\n❯ \n"
    assert detect.unread_screen(claude_busy, "claude") is None


def test_scoots_model_list_is_a_card_answered_by_a_command():
    m = detect.detect_agent_menu(_menu_screen("scoot-open"), "scoot")
    assert m["question"] == "Which model should scoot use?" and m["answer_text"] == "/model {}"
    assert m["options"][0] == "openai/chat-latest (current)" and "ollama/qwen2.5:latest" in m["options"]
    assert not any("more" in o for o in m["options"])
    assert detect.detect_agent_menu(_menu_screen("scoot-after"), "scoot") is None  # set: the list scrolled up
    assert detect.scoot_status_model(_menu_screen("scoot-after")) == "openai/chat-latest"
    assert detect.scoot_status_model("no status bar\n") == ""
    assert detect.scoot_status_model(" ╭o o╮  │  ⏻ openai  │  ⚙ openai/gpt-5.4·m  │  ◈ yolo\n") == "openai/gpt-5.4"


def test_a_quoted_cancel_legend_is_not_a_running_grok_turn():
    """Review, 2026-12-06: "Ctrl+c:cancel" anywhere in the pane sent Ctrl+C, and Ctrl+C at
    an empty prompt quits Grok Build."""
    from pathlib import Path
    rest = (Path(__file__).parent / "fixtures" / "menus" / "grok-closed.txt").read_text(encoding="utf-8")
    quoted = "   The footer shows Ctrl+c:cancel while a turn runs.\n" + rest
    assert detect.interrupt_key(quoted, "grok") is None
    working = rest.rsplit("\n", 2)[0] + "\n  Ctrl+c:cancel  │  Shift+Tab:mode\n"
    assert detect.interrupt_key(working, "grok") == "C-c"




# Gemini CLI 0.72.0 on a folder it never opened (captured 2026-12-05, box width shortened).
GEMINI_TRUST_PANE = """
 ▝▜▄     Gemini CLI v0.72.0
ℹ Skipping project agents due to untrusted folder. To enable, ensure that the project root is trusted.
 ╭──────────────────────────────────────────────────────────────╮
 │                                                              │
 │ Do you trust the files in this folder?                       │
 │                                                              │
 │ Trusting a folder allows Gemini CLI to load its local        │
 │ configurations, including custom commands, hooks, MCP        │
 │                                                              │
 │ ● 1. Trust folder (new-gemini)                               │
 │   2. Trust parent folder (trustlab)                          │
 │   3. Don't trust                                             │
 │                                                              │
 ╰──────────────────────────────────────────────────────────────╯
"""

# Grok Build 1.0.104 on a folder it never opened (captured 2026-12-05).
GROK_TRUST_PANE = """
                                         Do you trust the contents of this directory?
                                 /private/tmp/trustlab/new-grok
                                         Grok Build may run or modify contents in this directory,
                                                  posing security risks.
                                              Yes, proceed                 y
                                              No, quit                     n
"""


def test_gemini_trust_dialog():
    d = detect.detect_trust_dialog(GEMINI_TRUST_PANE, "gemini")
    assert d["options"] == ["Trust folder (new-gemini)", "Trust parent folder (trustlab)", "Don't trust"]
    assert d["folder"] == "new-gemini"
    assert "new-gemini" in d["question"]
    # Row 1 is selected: Enter alone trusts it, two Downs reach "Don't trust".
    assert d["keys"]["Trust folder (new-gemini)"] == ["Enter"]
    assert d["keys"]["Don't trust"] == ["Down", "Down", "Enter"]
    assert detect.dialog_is_open(GEMINI_TRUST_PANE, "gemini") is True
    assert detect.detect_trust_dialog(GEMINI_TRUST_PANE, "claude") is None


def test_gemini_trust_keys_follow_the_selected_row():
    moved = GEMINI_TRUST_PANE.replace("● 1.", "  1.").replace("  2. Trust parent", "● 2. Trust parent")
    d = detect.detect_gemini_trust_dialog(moved)
    assert d["keys"]["Trust folder (new-gemini)"] == ["Up", "Enter"]
    assert d["keys"]["Trust parent folder (trustlab)"] == ["Enter"]


def test_grok_trust_dialog():
    d = detect.detect_trust_dialog(GROK_TRUST_PANE, "grok")
    assert d["options"] == ["Yes, proceed", "No, quit"]
    assert d["folder"] == "/private/tmp/trustlab/new-grok"
    assert d["keys"] == {"Yes, proceed": ["y"], "No, quit": ["n"]}
    # A prompt typed into it would answer it ("say hi" holds a y): it must be held.
    assert detect.dialog_is_open(GROK_TRUST_PANE, "grok") is True


def test_claude_trust_dialog_keys_and_other_agents():
    d = detect.detect_trust_dialog(TRUST_PANE, "claude")
    assert d["keys"] == {"Yes, I trust this folder": ["Down", "Enter"], "No, exit": ["Enter"]}
    for agent in ("codex", "cursor", "scoot"):
        assert detect.detect_trust_dialog(GEMINI_TRUST_PANE, agent) is None
        assert detect.detect_trust_dialog(GROK_TRUST_PANE, agent) is None


def test_gemini_input_ready():
    assert detect.gemini_input_ready(" *   Type your message or @path/to/file") is True
    assert detect.gemini_input_ready(" *   Type your message\n Gemini CLI is restarting to apply the trust changes...") is False
    assert detect.gemini_input_ready(GEMINI_TRUST_PANE) is False


def test_gemini_after_the_restart_the_old_question_is_history():
    # What the daemon reads once a folder is trusted: the question above, in the scrollback.
    after = GEMINI_TRUST_PANE + """
 Gemini CLI is restarting to apply the trust changes...
 ▝▜▄     Gemini CLI v0.72.0
 *   Type your message or @path/to/file
"""
    assert detect.detect_trust_dialog(after, "gemini") is None
    assert detect.dialog_is_open(after, "gemini") is False
    assert detect.gemini_input_ready(after) is True
    restarting = GEMINI_TRUST_PANE + " Gemini CLI is restarting to apply the trust changes...\n"
    assert detect.gemini_input_ready(restarting) is False


def test_a_trust_answer_moves_from_where_the_cursor_is_now():
    """Review, 2026-12-06: the keys were worked out when the card went out, so after the
    cursor moved on the Mac, "Trust folder" from the phone landed on "Trust parent folder"."""
    from aaw_core import daemon
    sent = detect.detect_trust_dialog(GEMINI_TRUST_PANE, "gemini")
    moved = (GEMINI_TRUST_PANE.replace("│ ● 1. Trust folder", "│   1. Trust folder")
             .replace("│   2. Trust parent folder", "│ ● 2. Trust parent folder"))
    assert daemon.trust_answer_keys(moved, "gemini", sent["hash"], "Trust folder (new-gemini)") == ["Up", "Enter"]
    assert daemon.trust_answer_keys(moved, "gemini", sent["hash"], "Don't trust") == ["Down", "Enter"]
    assert daemon.trust_answer_keys(moved, "gemini", sent["hash"], "garbled") == ["Down", "Enter"]  # the safe "no"
    assert daemon.trust_answer_keys("› ready\n", "gemini", sent["hash"], "Trust folder (new-gemini)") == []


def _fixture(name: str) -> str:
    from pathlib import Path
    return (Path(__file__).parent / "fixtures" / "menus" / f"{name}.txt").read_text(encoding="utf-8")


def test_a_question_codex_asks_on_its_own_screen_is_found():
    """2026-12-06: Codex asked to run a command outside its sandbox after the hook had
    approved it; the question was on its screen only, and the session read idle."""
    pane = _fixture("codex-escalation")  # captured from Codex 0.162.1
    q = detect.detect_agent_menu(pane, "codex")
    assert q["screen"] and q["kind"] == "permission" and q["cursor"] == 0
    assert q["question"].split("\n")[0] == "Would you like to run the following command?"
    assert "$ curl -sI https://example.com" in q["question"] and "Reason: Allow curl" in q["question"]
    assert q["options"][0] == "Yes, proceed" and q["options"][2] == "No, and tell Codex what to do differently"
    moved = pane.replace("› 1. Yes, proceed", "  1. Yes, proceed").replace("  2. Yes, and don't", "› 2. Yes, and don't")
    assert detect.detect_agent_menu(moved, "codex")["cursor"] == 1
    assert detect.detect_agent_menu(moved, "codex")["hash"] == q["hash"]  # the cursor is not a new question


def test_what_is_not_a_question_on_the_screen():
    # a numbered list in an answer, with the input box under it
    answer = ("• Three steps:\n  1. Build it\n  2. Test it\n  3. Ship it\n\n› Ask Codex to do anything\n"
              "  GPT-6.2 medium · /w/proj\n  ← for agents · ? for shortcuts\n")
    assert detect.detect_screen_question(answer, "codex") is None
    # no cursor on any row
    plain = "Pick one?\n  1. A\n  2. B\n  Press enter to confirm\n"
    assert detect.detect_screen_question(plain, "codex") is None
    # Claude Code and scoot have their own readers and hooks
    assert detect.detect_screen_question(_fixture("codex-escalation"), "claude") is None
    assert detect.detect_screen_question(_fixture("codex-escalation"), "scoot") is None
    # the trust dialogs stay with their own reader
    assert detect.detect_screen_question(GEMINI_TRUST_PANE, "gemini") is None
    for name in ("work-gemini-idle", "work-gemini-busy1", "work-gemini-done", "grok-closed", "codex-typed"):
        agent = "gemini" if name.startswith("work") else name.split("-")[0]
        assert detect.detect_screen_question(_fixture(name), agent) is None, name


def test_a_boxed_question_with_a_dot_cursor_is_found():
    """Gemini draws its dialogs in a box with "●" on the selected row."""
    pane = (" ╭──────────────────────────────────────╮\n"
            " │ Allow execution of: 'rm -rf build'? │\n"
            " │                                      │\n"
            " │ ● 1. Allow once                      │\n"
            " │   2. Allow always                    │\n"
            " │   3. No, suggest changes (esc)       │\n"
            " ╰──────────────────────────────────────╯\n"
            "   (Use Enter to select)\n")
    q = detect.detect_screen_question(pane, "gemini")
    assert q["question"] == "Allow execution of: 'rm -rf build'?" and q["options"][2] == "No, suggest changes"
    assert q["kind"] == "choice" and q["cursor"] == 0


# ── scoot's own questions (captured from scoot 0.18.0, 2026-12-15) ───────────


def test_scoots_scope_question_is_a_card_answered_with_one_key():
    """The first use of a path outside the session's folder: scoot asks on its screen, and
    a turn started from the phone waited there."""
    found = detect.detect_agent_menu(_menu_screen("scoot-scope"), "scoot")
    assert found["question"] == "list_dir wants /private/etc/ssh, outside the session's folder. Allow it?"
    assert found["options"] == ["Allow this path", "Allow /private/etc/ssh this session",
                                "Allow anywhere this session", "Skip", "Stop the turn"]
    assert found["option_keys"] == [["a"], ["d"], ["A"], ["s"], ["q"]]
    assert found["menu"] and found["kind"] == "choice"  # never auto-approved


def test_scoots_step_limit_is_a_card_answered_with_a_line():
    found = detect.detect_agent_menu(_menu_screen("scoot-steps"), "scoot")
    assert found["question"] == "scoot reached its step limit (2 steps). Continue for another 2 steps?"
    assert found["options"] == ["Continue for 2 more steps", "Stop here"]
    assert found["option_keys"] == [["y", "Enter"], ["n", "Enter"]]


def test_an_answered_scoot_question_is_no_card():
    screen = _menu_screen("scoot-scope").replace("quit [q] ›", "quit [q] › a")
    assert detect.detect_agent_menu(screen, "scoot") is None
    steps = _menu_screen("scoot-steps").replace("steps? [y/N]", "steps? [y/N] y")
    assert detect.detect_agent_menu(steps, "scoot") is None


def test_a_wrapped_scope_menu_is_still_read():
    """A narrow pane wraps the menu line in two."""
    screen = _menu_screen("scoot-scope").replace(
        "allow anywhere this session [A]", "allow anywhere\nthis session [A]")
    assert detect.detect_agent_menu(screen, "scoot")["options"][2] == "Allow anywhere this session"


def test_scoots_questions_are_only_read_for_scoot():
    assert detect.detect_agent_menu(_menu_screen("scoot-steps"), "claude") is None


# Claude Code 2.1.353, captured 2026-12-20: /model typed while a turn runs. No "❯ /model"
# line is printed and the spinner shows one of its other glyphs.
MODEL_PICKER_MID_TURN = """❯ Run the shell command: sleep 45   (foreground, one Bash call), then say done.

⏺ Bash(sleep 45)
  ⎿  Running… (13s)
     (ctrl+b twice to run in background)

✽ Inferring… (16s · ↓ 80 tokens)

──────────────────────────────────────────────────────────────────────────────────────────────────────────────
  Select model
  Your pick is the default for new sessions. For other models, use --model.

    1.  Default (recommended)  Opus 5.5 · For complex work and everyday tasks
    2.  Opus 5.5               For complex work and everyday tasks
  ❯ 3.  Fable 5.2 ✔            For your toughest challenges
    4.  Sonnet 5.5             Most efficient for simpler tasks
    5.  Haiku 5.5              Fastest for quick answers
    ▸   More models

  ◐ Medium effort (default) ←/→ to adjust

  Use /fast to turn on fast mode (Fable 5.2).

  ↑/↓ to navigate · s to use this session only · enter to save · esc to cancel

──────────────────────────────────────────────────────────────────────────────────────────────────────────────
❯ 
──────────────────────────────────────────────────────────────────────────────────────────────────────────────
  ⏵⏵ auto mode on
"""

PERMISSION_UNDER_A_RULE = """❯ Run: python3 -c 'print(1)'

⏺ Bash(python3 -c 'print(1)')
  ⎿  Waiting…

──────────────────────────────────────────────────────────────────────────────────────────────────────────────
 Bash command
 Print 1 with Python

╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌
 python3 -c 'print(1)'
╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌

 Do you want to proceed?
 ❯ 1. Yes
   2. Yes, and don’t ask again for: python3 *
   3. Yes, and switch to auto mode · auto mode handles these prompts for you
   4. No

 tab to amend · ctrl+x r to report unwanted prompt · esc to cancel
"""


def test_a_picker_opened_while_a_turn_runs_is_a_menu_not_an_approval_of_the_running_tool():
    """It was read as a permission prompt titled "Bash(sleep 45)": a wrong card, and with
    auto-approve on the engine would have pressed "1" on the model picker."""
    perm = detect.detect_permission_prompt(MODEL_PICKER_MID_TURN)
    assert perm["menu"] is True and perm["question"] == "Select model"
    assert perm["options"][0] == "Default (recommended) · Opus 5.5 · For complex work and everyday tasks"
    assert perm["cursor"] == 2


def test_a_tool_approval_under_the_same_rule_stays_an_approval():
    perm = detect.detect_permission_prompt(PERMISSION_UNDER_A_RULE)
    assert perm["menu"] is False and perm["question"] == "Bash(python3 -c 'print(1)')"
    assert perm["options"][0] == "Yes" and perm["options"][-1] == "No"


# ── Claude Code's dialogs since 2.1.346: small letters, "Ask · Colors", checkboxes ──
# Real captures: the questions on 2.1.358 (2026-12-27), the trust dialog of 2026-12-23.

ASK_ONE_PANE = """\
────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
  Ask · Colors

  Which color do you prefer?
  ❯ 1. Red
       A warm, bold color
    2. Green
       A natural, calm color
    3. Blue
       A cool, soothing color
    4. Type something else

  ↑/↓ to navigate · enter to select · esc to cancel
"""

ASK_SEVERAL_PANE = """\
────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
  Ask · Colors

  Which colors do you want to select?
    1. [✔] Red
           A warm, bold color
    2. [ ] Green
           A natural, calm color
  ❯ 3. [✔] Blue
           A cool, steady color
    4. [ ] Type something else
       Submit

  ↑/↓ to navigate · space to toggle · esc to cancel
"""

ASK_TABS_PANE = """\
────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
  Ask  Color ✔   Size ✔   Submit

  Which sizes do you want?
    1. [✔] Small
           Include the small size.
    2. [ ] Large
           Include the large size.
    3. [ ] Type something else
  ❯    Next

  ↑/↓ to navigate · enter to confirm · esc to cancel
"""

ASK_REVIEW_PANE = """\
────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
  Ask  Color ✔   Size ✔   Submit

  Color:  Red
  Size:   Small

  ❯ 1. Submit answers
    2. Cancel

  ↑/↓ to navigate · ←/→ to switch · enter to select · esc to cancel
"""

TRUST_SMALL_PANE = """\
────────────────────────────────────────
 Trust this folder?

 /home/aaw/demo/pace

 Files here can run code without asking. Learn more

 ❯ No, exit
   Yes, I trust this folder

 enter to confirm · esc to cancel
"""


def test_the_new_question_dialog_with_one_answer():
    ask = detect.detect_ask_user_question(ASK_ONE_PANE)
    assert ask["question"] == "Which color do you prefer?"
    assert ask["options"] == ["Red", "Green", "Blue"]  # not "Type something else"
    assert detect.ask_dialog_keys(ask, 2) == ["Down", "Down", "Enter"]
    moved = detect.detect_ask_user_question(ASK_ONE_PANE.replace("❯ 1.", "  1.").replace("  3. Blue", "❯ 3. Blue"))
    assert moved["hash"] == ask["hash"]  # an arrow key on the computer is not a new question
    assert detect.ask_dialog_keys(moved, 0) == ["Up", "Up", "Enter"]


def test_the_new_question_dialog_with_several_answers():
    ask = detect.detect_ask_user_question(ASK_SEVERAL_PANE)
    assert ask["options"] == ["✓ Red", "Green", "✓ Blue", "Submit"]
    assert ask["cursor"] == 2
    assert detect.ask_dialog_keys(ask, 1) == ["Up", "Space"]
    assert detect.ask_dialog_keys(ask, 3) == ["Down", "Down", "Enter"]  # over "Type something else"
    unticked = detect.detect_ask_user_question(ASK_SEVERAL_PANE.replace("[✔] Red", "[ ] Red"))
    assert unticked["hash"] != ask["hash"]  # a tick makes a new card


def test_the_new_question_dialog_with_tabs():
    ask = detect.detect_ask_user_question(ASK_TABS_PANE)
    assert ask["question"] == "Which sizes do you want? (choose any, then Next)"
    assert ask["options"] == ["✓ Small", "Large", "Next"]
    assert detect.ask_dialog_keys(ask, 2) == ["Enter"]  # the cursor is there already
    review = detect.detect_ask_user_question(ASK_REVIEW_PANE)
    assert review["question"] == "Send these answers? Color: Red, Size: Small"
    assert review["options"] == ["Submit answers", "Cancel"]


def test_the_new_question_dialog_is_nothing_else():
    for pane in (ASK_ONE_PANE, ASK_SEVERAL_PANE, ASK_TABS_PANE, ASK_REVIEW_PANE):
        assert detect.detect_permission_prompt(pane) is None
        assert detect.detect_multiselect_prompt(pane) is None
        assert not detect.detect_idle_prompt(pane)
        assert detect.dialog_is_open(pane, "claude")
    prose = "Ask · Colors\n  1. Red\n  2. Green\n  press esc to cancel\n"
    assert detect.detect_ask_user_question(prose) is None  # no rule above it


def test_startup_dialogs_in_small_letters():
    trust = detect.detect_claude_trust_dialog(TRUST_SMALL_PANE)
    assert trust["folder"] == "/home/aaw/demo/pace"
    assert not detect.detect_idle_prompt(TRUST_SMALL_PANE)


def test_a_dialogs_footer_in_small_letters_is_not_a_running_turn():
    from aaw_core.host import tmux
    assert tmux._DIALOG_FOOTER.search(" enter to confirm · esc to cancel")
    assert tmux._DIALOG_FOOTER.search("Enter to select · Esc to cancel")
    assert not tmux._DIALOG_FOOTER.search("⠋ Thinking... (esc to cancel, 12s)")  # Gemini CLI
    assert not tmux._DIALOG_FOOTER.search("  ⏸ manual mode on · esc to interrupt")


def test_grok_builds_model_list_is_the_whole_list_on_the_card():
    """Captured 2026-12-27 from Grok Build 2.0.25: the picker shows 8 of its 60 models, and
    the rule above them says 60. The card gets every id `grok models` prints."""
    menu = detect.detect_agent_menu(_menu_screen("grok25-wide-open"), "grok")
    assert menu["total"] == 60 and len(menu["options"]) < 60 and menu["arrows"]
    listing = ("You are logged in with cursor.com.\n\nDefault model: default\n\nAvailable models:\n"
               "  * default (default)\n  - grok-4.7\n  - gpt-5.4-mini\n")
    ids = detect.parse_grok_models(listing)
    assert ids == ["default", "grok-4.7", "gpt-5.4-mini"]
    card = detect.grok_model_menu(menu, ids)
    assert card["options"] == ids and card["menu"] and not card.get("arrows")
    # The answer is typed over the "/model " that opened the list; Enter only if no list follows.
    assert card["option_keys"][2] == ["C-u", "text:/model gpt-5.4-mini ", detect.GROK_ENTER_IF_NO_MENU]
    # Scrolling the list on the computer is not a new card.
    assert detect.grok_model_menu({**menu, "hash": "other"}, ids)["hash"] == card["hash"]
    # A model's own short list (its effort) says its count too, and is whole on screen.
    assert "total" not in detect.detect_agent_menu(_menu_screen("grok25-wide-effort"), "grok")


def test_the_whole_list_is_used_only_when_grok_names_as_many(monkeypatch):
    from aaw_core import daemon
    menu = detect.detect_agent_menu(_menu_screen("grok25-wide-open"), "grok")
    monkeypatch.setattr(daemon, "grok_models", lambda: [f"m{i}" for i in range(60)])
    assert len(daemon.whole_menu(menu)["options"]) == 60
    monkeypatch.setattr(daemon, "grok_models", lambda: ["a", "b"])  # another account, or it failed
    assert daemon.whole_menu(menu) is menu
    assert daemon.whole_menu(None) is None
