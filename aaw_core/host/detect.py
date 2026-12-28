"""Pane-scraping detectors: pure functions of tmux pane text.

Everything the daemon learns by looking at the agent's terminal lives here, so it
can be unit-tested against captured panes without tmux. Fragile by nature: each
detector matches a specific widget's shape and needs re-verification when an agent
changes its rendering.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

_ANSI_RE = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")
SPINNERS = set("⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏⣾⣽⣻⢿⡿⣟⣯⣷")

# Keystroke per answer for Cursor's native widget (single key, no Enter). "Yes for this
# session" is resolved per prompt instance (see detect_cursor_native_prompt).
CURSOR_NATIVE_ANSWER_KEYS = {"Yes": "y", "No": "n"}

# Failed attempts before a Claude retry episode is worth telling the phone about.
CLAUDE_RETRY_ALERT_ATTEMPT = 3


def strip_ansi(text: str) -> str:
    """Remove ANSI/VT escape sequences, including DEC private modes."""
    return _ANSI_RE.sub("", text)


def _md5(text: str) -> str:
    return hashlib.md5(text.encode()).hexdigest()


# ── Claude Code permission prompt (numbered Yes / No menu) ──────────────────


# The trailing rows of every AskUserQuestion picker (single- and multi-select).
_AQ_META_ROW = re.compile(r"^(?:\[[ xX]\]\s+)?(?:type something(?: else)?\.?|chat about this)$", re.IGNORECASE)


# The line a tool approval or the plan approval asks with, inside its dialog.
_APPROVAL_ASK = re.compile(r"^(?:Do you want|Would you like)\b.*\?$", re.IGNORECASE)


def detect_permission_prompt(content: str) -> dict | None:
    """Claude Code's numbered permission menu ("1. Yes / 2. Yes, and don't ask again /
    3. No"), which waits for a single keypress. Returns {question, options, hash,
    structure} or None."""
    lines = content.split("\n")
    # An AskUserQuestion picker is also a numbered menu with a ❯ cursor, so it satisfied
    # this detector first and the phone got a card with the picker's meta rows as options
    # and nearby prose as the question (seen through Claude Code 2.1.303). It has its own
    # footer and its own detectors; it is never a permission prompt.
    if _footer_index(lines) is not None or detect_ask_dialog(content) is not None:
        return None
    # A scrolling menu (the /model picker, a long AskUserQuestion list) marks the first or
    # last visible row with ↑ or ↓ in the cursor column. Without the marker in the pattern
    # that row was invisible to the detector, and a two-row picker with ↓ on row 2 was one
    # option, so never a menu: /model from the phone showed nothing (Claude Code 2.1.303).
    # A ✔ marks the current choice and is not part of the option's name.
    opt_re = re.compile(r"^\s*(❯\s*)?(?:[↑↓]\s*)?(\d+)[.)]\s+(.+)")
    found = []  # (line index, number, text, has cursor)
    for i, line in enumerate(lines):
        m = opt_re.match(line)
        if m:
            found.append((i, int(m.group(2)), re.sub(r"\s*✔", "", m.group(3)).strip(), bool(m.group(1))))
    if len(found) < 2:
        return None

    # A plan's own "1. / 2. / 3." steps can sit just above a real menu. A live option
    # block is tightly packed, so group by proximity and keep only the last group.
    groups = [[found[0]]]
    for f in found[1:]:
        if f[0] - groups[-1][-1][0] <= 2:
            groups[-1].append(f)
        else:
            groups.append([f])
    found = groups[-1]
    if len(found) < 2:
        return None

    nums = [f[1] for f in found]
    if nums[0] != 1 or nums != list(range(1, len(nums) + 1)):
        return None
    first_idx, last_idx = found[0][0], found[-1][0]
    if last_idx - first_idx > 15:
        return None
    # A ❯ with content right after the options means Claude printed a numbered list.
    for line in lines[last_idx + 1: last_idx + 4]:
        if re.match(r"^\s*❯\s+\S", line):
            return None

    option_texts = [f[2] for f in found]
    if any(_AQ_META_ROW.match(t) for t in option_texts):
        return None  # an AskUserQuestion picker whose footer scrolled out of the capture
    has_yes = any(re.match(r"yes\b", t, re.IGNORECASE) for t in option_texts)
    has_no = any(re.match(r"no\b", t, re.IGNORECASE) for t in option_texts)
    # The ❯ cursor never appears on a line Claude prints as prose, so it alone marks a
    # live menu even when the options are not worded Yes/No (the plan-approval menu).
    has_cursor = any(f[3] for f in found)
    if not (has_yes and has_no) and not has_cursor:
        return None

    box = set("─│╭╮╰╯├┤┬┴┼ ")
    skip_starts = ("✓", "⎿", "↳", "❯", "?", "⠋", "⠙", "⠹")
    # Walking up from the options, whichever comes first decides. A tool approval has its
    # tool-call line right above (that line is the question). A menu the user opened
    # (/model) has their own "❯ /model" line or the last turn's summary first, and an older
    # tool line above that is history, not this menu's question. Seen 2026-10-23: /model
    # opened mid-turn became a "permission prompt" titled with the agent's git command.
    start = max(0, first_idx - 20)
    menu = False
    question = ""
    for i in range(first_idx - 1, start - 1, -1):
        s = lines[i].strip()
        if s.startswith("⏺"):  # the tool-call line just before the prompt
            question = re.sub(r"^⏺\s*", "", s).strip()
            break
        if re.match(r"^❯\s+\S", s) or re.match(r"^✻\s", s):
            start, menu = i + 1, True
            break
        # A dialog is drawn under a full-width rule. One the user opened while a turn runs
        # has no "❯ /model" line and the spinner (any of its glyphs) above it, so the walk
        # went on to the running tool's line: the model picker became a permission prompt
        # titled with that command, which auto-approve would then answer with "1" (Claude
        # Code 2.1.353, 2026-12-20). A tool approval asks "Do you want to ...?" inside its
        # dialog; a dialog that does not is a menu, and what is above the rule is history.
        if _RULE.match(lines[i]):
            inside = [ln.strip() for ln in lines[i + 1: first_idx]]
            if not any(_APPROVAL_ASK.match(ln) for ln in inside):
                start, menu = i + 1, True
                break
    if not question:
        question_lines = []
        for line in lines[max(start, first_idx - 10): first_idx]:
            s = re.sub(r"^[│┃]\s*", "", line.strip()).strip()
            if not s or all(c in box for c in s) or s[0] in skip_starts:
                continue
            if re.match(r"^[-\u2013\u2014_.=•▔╌\s]+$", s) or s == "..." or (len(s) <= 3 and not s[0].isalnum()):
                continue
            question_lines.append(s)
        if menu and len(question_lines) > 1 and len(question_lines[0]) <= 40 \
                and not re.search(r"[.:?!]$", question_lines[0]):
            question = question_lines[0]  # the menu's own title ("Select model")
        else:
            question = " ".join(question_lines[-2:]) if question_lines else "Claude needs permission"

    block = "\n".join(lines[max(0, first_idx - 3): last_idx + 2])
    cursor = next((k for k, f in enumerate(found) if f[3]), None)
    if menu:
        # A menu pads its columns ("Fable 5.1              For your toughest challenges"),
        # and the padding shifts as the ❯ cursor moves. The phone shows each option as one
        # line and echoes the pick into the feed, so the columns become " · ", and the hash
        # ignores the cursor: moving it on the computer is not a new menu (seen 2026-10-28:
        # two cards for one /model menu half a second apart).
        option_texts = [re.sub(r"\s{2,}", " · ", t) for t in option_texts]
        block = question + "\n" + "\n".join(option_texts)
    return {
        "question": question,
        "options": option_texts,
        "hash": _md5(block),
        "structure": f"opts={len(found)};nums={','.join(str(n) for n in nums)}",
        "cursor": cursor,  # index of the option the ❯ cursor sits on (arrow-key answers)
        # A menu the user opened, not a tool approval: the phone shows it as a choice and
        # auto-approve never answers it.
        "menu": menu,
    }


# ── menus the other agents draw (/model, /permissions, /review, ...) ─────────

def grok_main_column(pane: str) -> str:
    """Grok Build's own screen without the side column it draws in a wide terminal (2.0.25,
    seen 2026-12-24 at 200 columns: "New Agent", projects and earlier sessions on the left,
    a "│" border, then the conversation). Every row then starts with that column, so no
    rule, input box or footer was where the readers below look: `/model` showed nothing,
    the idle prompt was not seen, and /interrupt sent the wrong key. A narrow terminal has
    no such column and is returned as it is."""
    lines = pane.split("\n")
    rows = [ln for ln in lines if ln.strip()]
    if len(rows) < 8:
        return pane
    need = max(8, int(len(rows) * 0.8))
    for col in range(10, 80):
        if sum(1 for ln in rows if len(ln) > col and ln[col] == "│") >= need:
            return "\n".join(ln[col + 1:] for ln in lines)
    return pane


def _own_screen(pane: str, agent: str) -> str:
    return grok_main_column(pane) if agent in ("grok", "cursor") else pane


_RULE = re.compile(r"^\s*─{10,}\d*─?\s*$")


def _menu_result(title: str, options: list[str], cursor: int | None, agent: str) -> dict | None:
    if len(options) < 2 and agent not in ("grok", "copilot"):
        return None
    if not options:
        return None
    # Columns become " · " on the card, and the hash ignores the cursor: moving it on the
    # computer is not a new menu.
    options = [re.sub(r"\s{2,}", " · ", o).strip() for o in options]
    return {"question": title or "Choose one", "options": options, "hash": _md5(title + "\n" + "\n".join(options)),
            "structure": f"{agent}-menu;opts={len(options)}", "cursor": cursor, "menu": True, "arrows": True}


def _codex_menu(lines: list[str]) -> dict | None:
    """Codex's selection list: a title, rows "  1. Name   Description" with a "› " cursor,
    a "↓" or "↑" row when it scrolls, and a footer ending in "esc back" or "esc close"."""
    footer = next((i for i in range(len(lines) - 1, -1, -1)
                   if re.search(r"\besc (?:back|close)\s*$", lines[i].strip())), None)
    if footer is None:
        return None
    row = re.compile(r"^\s*(›\s*)?(\d+)\.\s+(.+?)\s*$")
    found = []
    i = footer - 1
    while i >= 0 and footer - i <= 40:
        s = lines[i].strip()
        m = row.match(lines[i])
        if m:
            found.insert(0, (int(m.group(2)), m.group(3), bool(m.group(1))))
        elif found and s not in ("↓", "↑"):  # the scroll marker sits inside the list
            break
        i -= 1
    if len(found) < 2:
        return None
    nums = [n for n, _, _ in found]
    if nums != list(range(nums[0], nums[0] + len(nums))):
        return None
    title = ""
    for j in range(i, max(-1, i - 4), -1):
        if lines[j].strip():
            title = lines[j].strip()
            break
    if re.search(r"would you like|approv|allow", title, re.IGNORECASE):
        return None  # an approval: the PreToolUse hook sends its card
    cursor = next((k for k, f in enumerate(found) if f[2]), None)
    return _menu_result(title, [t for _, t, _ in found], cursor, "codex")


def _gemini_menu(lines: list[str]) -> dict | None:
    """Gemini CLI's dialogs: a box with a title, rows "● 1. Auto" (● marks the current
    one) each with an optional description line below, and "(Press Esc to close)"."""
    if not any("Press Esc to close" in ln or "esc to close" in ln.lower() for ln in lines):
        return None
    body = [re.sub(r"^\s*│\s?", "", re.sub(r"\s*│\s*$", "", ln)) for ln in lines]
    row = re.compile(r"^\s*([●○◉>]\s*)?(\d+)\.\s+(.+?)\s*$")
    found, first = [], None
    for i, ln in enumerate(body):
        m = row.match(ln)
        if m:
            if first is None:
                first = i
            found.append((int(m.group(2)), m.group(3), bool(m.group(1) and m.group(1).strip() in ("●", "◉", ">"))))
    if len(found) < 2 or [n for n, _, _ in found] != list(range(1, len(found) + 1)):
        return None
    title = next((body[j].strip() for j in range(first - 1, max(-1, first - 6), -1)
                  if body[j].strip() and not set(body[j].strip()) <= set("─╭╮")), "")
    if re.search(r"allow|approv|trust", title + " " + found[0][1], re.IGNORECASE):
        return None  # a tool approval (the BeforeTool hook sends its card) or the trust dialog
    cursor = next((k for k, f in enumerate(found) if f[2]), None)
    return _menu_result(title, [t for _, t, _ in found], cursor, "gemini")


def _grok_build_menu(lines: list[str]) -> dict | None:
    """Grok Build's picker: rows between two rules right above the input box, the chosen
    one marked "❯", while the input shows the command's hint ("/model <model> [window]
    [effort]") or the command with what was chosen so far ("/model Grok 4.6", then the
    efforts are listed). When the user is only typing a command the same frame lists "/" commands
    (an autocomplete), and that is never a card. Since 2.0.25 each row has a description
    in a second column, which wraps to a row of its own in a narrow terminal: such a row
    starts at the description's column and belongs to the option above it (read as an
    option of its own, four models were eight, and an answer walked to the wrong one)."""
    box = next((i for i in range(len(lines) - 1, -1, -1) if lines[i].strip().startswith("╭")), None)
    if box is None or box + 1 >= len(lines):
        return None
    m = re.match(r"^\s*│\s*❯\s*(/\S+)(.*)$", lines[box + 1])
    if not m:
        return None
    # The hint of what the command takes ("<model> [window] [effort]"), or what was chosen
    # so far: after the model comes its effort, with "/model Grok 4.6" in the input.
    chosen = m.group(2).strip().rstrip("│").strip()
    title = m.group(1) if not chosen or chosen.startswith(("<", "[")) else f"{m.group(1)} {chosen}"
    rules = [i for i in range(box) if _RULE.match(lines[i])]
    if len(rules) < 2 or rules[-1] != box - 1:
        return None
    rows = [ln for ln in lines[rules[-2] + 1: rules[-1]] if ln.strip()]
    if not rows or any(re.match(r"^\s*(?:❯\s*)?/", r) for r in rows):
        return None
    starts = [len(r) - len(r.lstrip(" ❯")) for r in rows]  # where each row's text begins
    first = min(starts)
    options, cursor = [], None
    for r, start in zip(rows, starts):
        s = r.strip()
        if start > first + 4 and options:
            options[-1] += " " + s  # the rest of the description above
            continue
        if s.startswith("❯"):
            cursor = len(options)
            s = s[1:].strip()
        options.append(s)
    found = _menu_result(f"{title}: choose one", options, cursor, "grok")
    # The rule above the rows ends in how many rows the list has ("─60─"). The model list
    # shows eight of them: the daemon then asks Grok for all of its models (grok_model_menu).
    count = re.search(r"(\d+)─?\s*$", lines[rules[-2]])
    if found and count and title == "/model" and int(count.group(1)) > len(options):
        found["total"] = int(count.group(1))
    return found


def parse_grok_models(text: str) -> list[str]:
    """The ids `grok models` prints, in its order, which is the picker's:

        Available models:
          * default (default)
          - grok-4.7
    """
    ids = []
    for ln in text.split("\n"):
        m = re.match(r"^\s+[*-]\s+(\S+)", ln)
        if m:
            ids.append(m.group(1))
    return ids


GROK_ENTER_IF_NO_MENU = "enter-if-no-menu"


def grok_model_menu(menu: dict, ids: list[str]) -> dict:
    """Grok Build's model list with every model, not only the rows on screen (about 60,
    eight in view). The card names them by id, as `grok models` does, and the answer is
    typed: "/model <id> " opens the model's next list (its window, its effort) as a pick
    does, and a model with no such list only needs Enter (seen with 2.0.25 on 2026-12-27).
    Ctrl+U first: the input holds the "/model " that opened the list."""
    return {"question": f"/model: choose one of {len(ids)}", "options": list(ids),
            "hash": _md5("grok-models\n" + "\n".join(ids)), "structure": f"grok-models;opts={len(ids)}",
            "cursor": None, "menu": True,
            "option_keys": [["C-u", f"text:/model {i} ", GROK_ENTER_IF_NO_MENU] for i in ids]}


def _scoot_model_list(lines: list[str]) -> dict | None:
    """scoot's /model prints its models as text and ends with "use: /model <provider/model>
    ...", then waits at its "›" prompt. It is a card while that list is the last thing on
    screen; the answer is typed as "/model <id>". The list scrolls up once a model is set."""
    rows = [ln for ln in lines if ln.strip()]
    use = next((i for i in range(len(rows) - 1, max(-1, len(rows) - 5), -1)
                if rows[i].strip().startswith("use: /model <provider/model>")), None)
    if use is None:
        return None
    start = next((i for i in range(use - 1, max(-1, use - 60), -1) if rows[i].strip().startswith("models ")), None)
    if start is None:
        return None
    options, cursor = [], None
    for ln in rows[start + 1: use]:
        m = re.match(r"^\s{3,}([\w.-]+/\S+)(\s+←\s*active)?\s*$", ln)
        if m:
            if m.group(2):
                cursor = len(options)
            options.append(m.group(1) + (" (current)" if m.group(2) else ""))
    if len(options) < 2:
        return None
    return {"question": "Which model should scoot use?", "options": options,
            "hash": _md5("scoot-models\n" + "\n".join(options)), "structure": f"scoot-models;opts={len(options)}",
            "cursor": cursor, "menu": True, "answer_text": "/model {}"}


_SCOOT_BAR = re.compile(r"│\s+(?:⏻|⌂|⚙|◈|▤)\s")  # scoot's pinned status bar under its prompt
_SCOOT_STEPS = re.compile(r"^reached step limit \((?P<n>\d+)\)\. continue for another (?P<m>\d+) steps\? \[y/N\]$")
_SCOOT_SCOPE_MENU = re.compile(r"^allow this path \[a\]\s+allow (?P<where>.+?) this session \[d\]\s+"
                               r"allow anywhere this session \[A\]\s+skip \[s\]\s+quit \[q\] ›$")
_SCOOT_SCOPE_ASK = re.compile(r"^⌂ (?P<tool>\S+) wants (?P<path>.+?)\s+\(outside the workspace\)$")


def _scoot_question(lines: list[str]) -> dict | None:
    """scoot's own questions on its screen, which no hook answers (captured from scoot 0.18.0
    on 2026-12-15): the step limit, asked every SCOOT_MAX_STEPS steps (100 by default) and
    answered with a line, and the first use of a path outside the session's folder, answered
    with one key. A long turn started from the phone used to wait on the computer's screen.
    The question is the last thing above the status bar, and is gone once answered (the
    answer is echoed after the "›" or the "[y/N]")."""
    rows = [ln.strip() for ln in lines if ln.strip()]
    while rows and _SCOOT_BAR.search(rows[-1]):
        rows.pop()
    if not rows:
        return None
    # A narrow pane wraps the scope menu: try the last line alone, then joined with those above.
    for take in (1, 2, 3):
        tail = rows[-take:]
        joined = " ".join(tail)
        steps = _SCOOT_STEPS.match(joined)
        if steps:
            n = steps.group("m")
            return {"question": f"scoot reached its step limit ({steps.group('n')} steps). Continue for another {n} steps?",
                    "options": [f"Continue for {n} more steps", "Stop here"],
                    "option_keys": [["y", "Enter"], ["n", "Enter"]],
                    "hash": _md5("scoot-steps\n" + joined), "structure": "scoot-step-limit;opts=2",
                    "menu": True, "screen": True, "kind": "choice"}
        menu = _SCOOT_SCOPE_MENU.match(joined)
        if menu:
            ask = _SCOOT_SCOPE_ASK.match(rows[-take - 1]) if len(rows) > take else None
            what = (f"{ask.group('tool')} wants {ask.group('path')}" if ask else "scoot wants a path")
            where = menu.group("where")
            return {"question": f"{what}, outside the session's folder. Allow it?",
                    "options": ["Allow this path", f"Allow {where} this session", "Allow anywhere this session",
                                "Skip", "Stop the turn"],
                    "option_keys": [["a"], ["d"], ["A"], ["s"], ["q"]],
                    "hash": _md5("scoot-scope\n" + what + "\n" + joined), "structure": "scoot-scope;opts=5",
                    "menu": True, "screen": True, "kind": "choice"}
    return None


_COPILOT_PICKER_ROW = re.compile(r"^ (?P<cursor>❯| ) (?P<text>\S.*?)\s*$")
# The edge of Copilot's input field and of a picker's search field: a rule on a dark
# terminal, a shaded band ("╻▄▄▄", "╹▀▀▀") on a light one. Copilot asks the terminal for
# its background when it starts and draws for it (seen 2026-12-09: a session started from
# a light Terminal window had bands, one started detached had rules).
_COPILOT_EDGE = re.compile(r"^[\s╻╹]*[─▄▀]{10,}\s*$")


def _copilot_model_menu(lines: list[str]) -> dict | None:
    """Copilot CLI's model picker (/model, seen with 1.0.123 on 2026-12-09): a list above a
    search field, with a footer that offers "routing profile". A model's row has a second
    column (its tier or status) and "❯" in front when the cursor is on it; a group's title
    ("Local and self-hosted") and the models the plan does not include have one column,
    and the cursor steps over them. The list scrolls: the card shows the rows on screen."""
    lines = [ln.rstrip().rstrip("┃").rstrip() for ln in lines]
    while lines and not lines[-1].strip():
        lines.pop()
    footer = next((i for i in range(len(lines) - 1, max(-1, len(lines) - 5), -1) if "to navigate" in lines[i]), None)
    legend = "\n".join(lines[footer:]) if footer is not None else ""
    if "routing profile" not in legend or "enter to select" not in legend:
        return None
    # Above the legend: the search field between its two edges, whatever is typed in it.
    field = [i for i in range(footer - 1, max(-1, footer - 6), -1) if lines[i].strip()][:3]
    if len(field) < 3 or not _COPILOT_EDGE.match(lines[field[0]]) or not _COPILOT_EDGE.match(lines[field[2]]):
        return None
    options: list[str] = []
    cursor = None
    for ln in lines[max(0, field[2] - 40):field[2]]:
        if _RULE.match(ln):
            options, cursor = [], None  # what is above a rule is the picker's explanation
            continue
        m = _COPILOT_PICKER_ROW.match(ln)
        if not m:
            continue
        # The arrows around the tier are drawn on the cursor's row only.
        text = m.group("text").replace("← ", "").replace(" →", "").strip()
        if m.group("cursor") == "❯":
            cursor = len(options)
        elif not re.search(r"\S\s{2,}\S", text):
            continue
        options.append(text)
    if cursor is None:
        return None
    return _menu_result("Choose the model", options, cursor, "copilot")


_COPILOT_ANSWER_ROW = re.compile(r"^ (?P<mark>[❯✓ ]) (?P<text>\S.*?)\s*$")
COPILOT_OWN_ANSWER = re.compile(r"^Other \(type your answer", re.IGNORECASE)


def _copilot_question(lines: list[str]) -> dict | None:
    """A question Copilot asks with its ``ask_user`` tool (seen with 1.0.124 on
    2026-12-09). It replaces the input field, between two edges:

         Copilot needs information.
         Which color should the button be?
         Button color:
           Red
         ❯ Blue
           Green
           Other (type your answer)
         ↑/↓ select · enter accept · ctrl+d decline · esc cancel

    The answers are the indented rows, "❯" on the cursor's and "✓" on the one already
    chosen; what stands above them is the question. The last row is for an answer in the
    user's own words, which a card cannot carry yet: it is left out, and the rows before
    it keep their places, so the cursor still walks to the right one."""
    lines = [ln.rstrip().rstrip("┃").rstrip() for ln in lines]
    while lines and not lines[-1].strip():
        lines.pop()
    footer = next((i for i in range(len(lines) - 1, max(-1, len(lines) - 5), -1)
                   if "enter accept" in lines[i] and "decline" in lines[i]), None)
    if footer is None:
        return None
    rows: list[tuple[str, str]] = []
    first = footer
    for i in range(footer - 1, max(-1, footer - 20), -1):
        if not lines[i].strip() and not rows:
            continue  # the blank line above the key hints
        m = _COPILOT_ANSWER_ROW.match(lines[i])
        if not m or (m.group("mark") == " " and not lines[i].startswith("   ")):
            break
        rows.insert(0, (m.group("mark"), m.group("text")))
        first = i
    # A line of the question starts in the second column, as the cursor does: the rows end
    # where a line without the cursor follows one that is not indented.
    while rows and rows[0][0] != "❯" and not lines[first].startswith("   "):
        rows.pop(0)
        first += 1
    marked = [k for k, (mark, _) in enumerate(rows) if mark == "❯"]
    if len(marked) != 1:
        return None
    above: list[str] = []
    for ln in reversed(lines[max(0, first - 12):first]):
        if _COPILOT_EDGE.match(ln) or _RULE.match(ln):
            break
        if ln.strip():
            above.insert(0, ln.strip())
    above = [ln for ln in above if ln != "Copilot needs information."]
    options = [text for _, text in rows if not COPILOT_OWN_ANSWER.match(text)]
    if not options:
        return None
    question = "\n".join(above) or "Copilot asks"
    return {"question": question, "options": options,
            "hash": _md5("copilot-question\n" + question + "\n" + "\n".join(options)),
            "structure": f"copilot-question;opts={len(options)}", "cursor": min(marked[0], len(options) - 1),
            "menu": True, "arrows": True, "screen": True, "kind": "choice"}


COPILOT_NO_MODEL = "No model is selected for this session"


def copilot_has_no_model(pane: str) -> bool:
    """Copilot refused the prompt in its input: "✗ No model is selected for this session.
    Choose a model with /model." is the newest thing it said (a new folder's first session
    can start without a model; seen 2026-12-09). The prompt stays in the input field."""
    lines = pane.split("\n")
    said = next((i for i in range(len(lines) - 1, -1, -1) if COPILOT_NO_MODEL in lines[i]), None)
    return said is not None and not any("Model changed to" in ln for ln in lines[said + 1:])


COPILOT_MODELS_FAILED = "Failed to load models:"


def copilot_models_failed(pane: str) -> str:
    """What Copilot said when it could not load its models, or "": "! Failed to load
    models: access denied by Copilot policy. (Request ID: ...)" and, under it, "Check your
    Copilot CLI policy setting. <link>" (an account whose policy does not allow the CLI;
    seen on Windows, 2026-12-09). It then answers nothing, and says so only on its own
    screen. Only while that is the newest thing it said: an answer or a changed model
    after it means the line is history."""
    lines = pane.split("\n")
    said = next((i for i in range(len(lines) - 1, -1, -1) if COPILOT_MODELS_FAILED in lines[i]), None)
    if said is None or any(ln.strip().startswith("●") or "Model changed to" in ln for ln in lines[said + 1:]):
        return ""
    words = [re.sub(r"\s*\(Request ID:[^)]*\)?", "", lines[said]).strip(" !✗│┃")]
    for ln in lines[said + 1:said + 4]:  # the advice under it, across a blank line
        text = ln.strip(" │┃")
        if text.startswith("Check your"):
            words.append(text)
            break
    return " ".join(w for w in words if w)


_ANTIGRAVITY_MODEL_ROW = re.compile(r"^(?P<cursor>>| ) (?P<text>\S.*?)\s*$")


def _antigravity_model_menu(lines: list[str]) -> dict | None:
    """Antigravity CLI's /model: "Switch Model" under the input field, a search field, the
    models with "> " on the chosen row and "(current)" after the one in use, then the
    effort slider and a "Keyboard:" legend (1.6.1, 2026-12-20). The arrows move, Enter
    chooses; the effort stays as it is."""
    rows = [ln.rstrip() for ln in lines]
    while rows and not rows[-1]:
        rows.pop()
    legend = next((i for i in range(len(rows) - 1, max(-1, len(rows) - 6), -1)
                   if rows[i].strip().startswith("Keyboard:") and "Navigate" in rows[i]), None)
    if legend is None:
        return None
    title = next((i for i in range(legend - 1, max(-1, legend - 40), -1) if rows[i].strip() == "Switch Model"), None)
    if title is None:
        return None
    options, cursor = [], None
    for ln in rows[title + 1: legend]:
        s = ln.strip()
        if s.startswith("Effort"):
            break
        m = _ANTIGRAVITY_MODEL_ROW.match(ln)
        if not m or s.startswith("Search:") or set(s) <= set("─"):
            continue
        if m.group("cursor") == ">":
            cursor = len(options)
        options.append(m.group("text"))
    return _menu_result("Switch Model", options, cursor, "antigravity")


def detect_agent_menu(content: str, agent: str) -> dict | None:
    """A selection menu Codex, Gemini CLI or Grok Build opened (/model and the like), in
    the shape detect_permission_prompt returns for Claude Code's, with "arrows": the
    answer walks the cursor and presses Enter. Captured 2026-12-06 from Codex 0.162.1,
    Gemini CLI 0.72.0 and Grok Build 2.0.13."""
    content = _own_screen(content, agent)
    lines = content.split("\n")
    if agent == "codex":
        found = _codex_menu(lines)
    elif agent == "gemini":
        found = _gemini_menu(lines)
    elif agent in ("grok", "cursor"):
        found = _grok_build_menu(lines)
    elif agent == "scoot":
        return _scoot_model_list(lines) or _scoot_question(lines)
    elif agent == "copilot":
        found = _copilot_model_menu(lines) or _copilot_question(lines)
    elif agent == "antigravity":
        found = _antigravity_model_menu(lines)  # its other menus are numbered: the screen-question reader has them
    else:
        return None
    return found or detect_screen_question(content, agent)


_QUESTION_ROW = re.compile(r"^(?P<cursor>[›❯●>▶]\s*)?(?P<n>\d{1,2})\.\s+(?P<text>\S.*?)\s*$")
_KEY_HINT = re.compile(r"\b(?:enter|esc|confirm|cancel|select|navigate)\b|[↑↓]", re.IGNORECASE)
_SHORTCUT = re.compile(r"\s+\((?:[a-z]|esc|tab|enter)\)$", re.IGNORECASE)


# Antigravity CLI's question tool: "Question 1/1: <the question>", its choices numbered,
# and a last row for an answer in the user's own words (1.6.1, 2026-12-20).
_ANTIGRAVITY_COUNT = re.compile(r"^Question \d+/\d+:\s*")
ANTIGRAVITY_OWN_ANSWER = re.compile(r"^Write-in\b", re.IGNORECASE)


def detect_screen_question(content: str, agent: str) -> dict | None:
    """Any question an agent asks on its own screen, outside our hooks: a numbered list at
    the bottom with a cursor on one row and only a key hint below it. Codex asked to run a
    command outside its sandbox after the hook had approved it, and nobody saw the
    question on the phone or the Mac (2026-12-06); Gemini and Grok Build ask theirs the
    same way when no hook decides. The specific readers go first; this is what is left.
    The answer walks the cursor from where it is when the answer comes."""
    if agent not in ("codex", "gemini", "grok", "cursor", "copilot", "antigravity"):
        return None
    content = _own_screen(content, agent)
    if detect_trust_dialog(content, agent) or (agent == "codex" and detect_codex_update_dialog(content)):
        return None  # their own readers answer these
    lines = [ln.rstrip() for ln in content.split("\n")]
    while lines and not lines[-1].strip():
        lines.pop()
    def inner(ln: str) -> str:
        s = ln.strip().strip("│┃").strip()
        # Copilot draws a box inside the dialog's box, and a scroll bar next to both.
        return s.strip("│┃").strip() if agent == "copilot" else s
    # the bottom-most run of numbered rows, and what lies below it
    last = next((i for i in range(len(lines) - 1, max(-1, len(lines) - 8), -1)
                 if _QUESTION_ROW.match(inner(lines[i]))), None)
    if last is None:
        return None
    below = [inner(ln) for ln in lines[last + 1:] if inner(ln) and not _RULE.match(ln) and not set(inner(ln)) <= set("─╰╯")]
    if len(below) > 3 or not any(_KEY_HINT.search(ln) for ln in below):
        return None
    if agent == "antigravity" and not any("Navigate" in ln for ln in below):
        return None  # a numbered list in an answer, above the input field's own key hint
    rows: list[tuple[int, str, bool]] = []
    first = last
    for i in range(last, max(-1, last - 15), -1):
        m = _QUESTION_ROW.match(inner(lines[i]))
        if not m:
            if inner(lines[i]):
                break
            continue  # a blank line between rows
        rows.insert(0, (int(m.group("n")), m.group("text"), bool(m.group("cursor"))))
        first = i
    numbers = [n for n, _, _ in rows]
    if len(rows) < 2 or numbers != list(range(1, len(rows) + 1)):
        return None
    marked = [k for k, (_, _, cur) in enumerate(rows) if cur]
    if len(marked) != 1:
        return None
    if agent == "antigravity" and ANTIGRAVITY_OWN_ANSWER.match(rows[-1][1]) and marked[0] != len(rows) - 1:
        rows = rows[:-1]  # the row for an answer in the user's own words: left out of the card
        if len(rows) < 2:
            return None
    # The dialog above the list reaches up to the transcript ("• ..." an agent's step, "› ..."
    # a prompt). Its first line ending in "?" is the question; the lines after it (a reason,
    # the command) go on the card with it.
    above: list[str] = []
    for ln in reversed(lines[max(0, first - 14):first]):
        s = inner(ln)
        if agent == "copilot":
            if ln.lstrip().startswith("╭"):  # the top of the dialog's own box
                break
            if not set(s) <= set("─╭╮╰╯ "):  # the rules and the inner box's frame say nothing
                above.insert(0, s)
            continue
        if s.startswith(("•", "›", "✦")) or _RULE.match(ln):
            break
        above.insert(0, s)
    q = next((k for k in range(len(above)) if above[k].endswith("?")), None)
    if q is None:
        q = next((k for k in range(len(above) - 1, -1, -1) if above[k]), None)
    title = above[q] if q is not None else "Choose one"
    if agent == "antigravity":
        title = _ANTIGRAVITY_COUNT.sub("", title)
    # Copilot and Antigravity say what the question is about (a title, the command) before they ask.
    around = above[:q] if agent in ("copilot", "antigravity") else above[q + 1:]
    context = [ln for ln in (around if q is not None else []) if ln][:8]
    options = [_SHORTCUT.sub("", text) for _, text, _ in rows]
    yes_no = any(re.match(r"yes\b", o, re.IGNORECASE) for o in options) and \
        any(re.match(r"no\b", o, re.IGNORECASE) for o in options)
    return {"question": "\n".join([title] + context), "options": options,
            "hash": _md5("screen\n" + title + "\n" + "\n".join(context) + "\n" + "\n".join(options)),
            "structure": f"{agent}-screen-question;opts={len(options)}", "cursor": marked[0],
            "menu": True, "arrows": True, "screen": True, "kind": "permission" if yes_no else "choice"}


def is_yes_no_shaped(options: list) -> bool:
    """A genuine Yes / Yes-for-session / No prompt: 2-3 options with a Yes and a No.
    Gates auto-approve, since a cursor-only match (the plan-approval menu, a custom
    3-option question) must never get key "1" sent blindly."""
    if len(options) not in (2, 3):
        return False
    has_yes = any(re.match(r"yes\b", o, re.IGNORECASE) for o in options)
    has_no = any(re.match(r"no\b", o, re.IGNORECASE) for o in options)
    return has_yes and has_no


# ── Cursor's native confirmation widget ────────────────────────────────────


def detect_cursor_native_prompt(content: str) -> dict | None:
    """Cursor CLI's native y / tab / esc confirmation for any tool type, matched by
    shape: a line ending in "?" with "(y)" and some "(esc...)" variant within the next
    few lines. Returns {question, options, hash, session_key} or None."""
    lines = content.split("\n")
    for i, line in enumerate(lines):
        s = line.strip()
        if not s.endswith("?"):
            continue
        window = "\n".join(lines[i: i + 8])
        if "(y)" not in window or not re.search(r"\(esc[^)]*\)", window):
            continue
        detail: list[str] = []
        for prev in reversed(lines[max(0, i - 4): i]):
            p = prev.strip()
            if not p:
                if detail:
                    break
                continue
            detail.insert(0, p)
        if not detail:
            for nxt in lines[i + 1: i + 4]:
                p = nxt.strip()
                if not p:
                    if detail:
                        break
                    continue
                if "(y)" in p or p.startswith(("-", "→")):
                    break
                detail.append(p)
        question = " ".join([s] + detail) if detail else s
        block = "\n".join(lines[max(0, i - 4): i + 8])
        # Which key grants broader approval varies per instance: "(tab)" adds these
        # commands to the allowlist, "(shift+tab)" is Run Everything; not both.
        if "(tab)" in window:
            session_key = "Tab"
        elif "(shift+tab)" in window:
            session_key = "BTab"  # tmux's name for Shift+Tab
        else:
            session_key = "y"
        return {"question": question[:200], "options": ["Yes", "Yes for this session", "No"],
                "hash": _md5(block), "session_key": session_key}
    return None


# ── Claude Code AskUserQuestion widgets ────────────────────────────────────


def _footer_index(lines: list[str]) -> int | None:
    for i, line in enumerate(lines):
        if "Enter to select" in line and "Esc to cancel" in line:
            return i
    return None


# Claude Code 2.1.358 (2026-12-27) draws the question under a rule, with "Ask · Colors" for
# one question or a row of tabs ("Ask  Color ✔   Size   Submit") for several, and its
# footer in small letters. A question with several answers has checkboxes that Space
# ticks, and a last row without a number that sends them.
_ASK_HEADER = re.compile(r"^\s*Ask(?:\s+·\s+\S.*|\s{2,}\S.*\bSubmit)\s*$")
_ASK_ROW = re.compile(r"^\s*(?P<cursor>❯\s*)?(?P<n>\d+)\.\s+(?:\[(?P<mark>[ xX✔✓])\]\s+)?(?P<text>\S.*?)\s*$")
_ASK_SEND_ROW = re.compile(r"^\s*(?P<cursor>❯\s*)?(?P<text>Submit|Next)\s*$")
ASK_TICK = "✓"  # not a tick box: some systems draw one of the pair as a coloured emoji


def detect_ask_dialog(content: str) -> dict | None:
    """Claude Code's question dialog as drawn since 2.1.358, with one answer or several.
    Returns {question, options, multi, cursor, rows, hash} or None. `rows` has the row each
    option is on, counted from the first, and `cursor` the row the ❯ is on. With several
    answers the chosen options carry a tick and the last one sends them; the hash follows the
    ticks and not the cursor, so each tick makes a new card and an arrow key does not."""
    lines = content.split("\n")
    header = next((i for i in range(len(lines) - 1, 0, -1)
                   if _ASK_HEADER.match(lines[i]) and _RULE.match(lines[i - 1])), None)
    if header is None:
        return None
    footer = next((i for i in range(header + 1, len(lines)) if "esc to cancel" in lines[i].lower()), None)
    if footer is None:
        return None
    asked: list[str] = []
    found = []  # (text, mark or None)
    send = ""
    cursor = 0
    for line in lines[header + 1: footer]:
        m = _ASK_ROW.match(line)
        if m and int(m["n"]) == len(found) + 1:  # a description's own "2." is not the next row
            if m["cursor"]:
                cursor = len(found)
            found.append((m["text"], m["mark"]))
            continue
        m = _ASK_SEND_ROW.match(line) if found else None
        if m:
            send = m["text"]
            if m["cursor"]:
                cursor = len(found)
        elif not found and line.strip():
            asked.append(line.strip())
    multi = bool(send) and any(mark is not None for _, mark in found)
    options, rows = [], []
    for row, (text, mark) in enumerate(found):
        if _AQ_META_ROW.match(text):
            continue  # needs a keyboard
        options.append(f"{ASK_TICK} {text}" if multi and mark not in (None, " ") else text)
        rows.append(row)
    if not options:
        return None
    if multi:
        options.append(send)
        rows.append(len(found))
        asked.append(f"(choose any, then {send})")
    if options[0] == "Submit answers":  # the last tab: what was chosen, to send or to drop
        question = "Send these answers? " + ", ".join(re.sub(r":\s+", ": ", ln) for ln in asked)
    else:
        question = " ".join(asked) or "Claude is asking a question"
    return {"question": question, "options": options, "multi": multi, "cursor": cursor, "rows": rows,
            "hash": _md5("\n".join([question, *options]))}


def ask_dialog_keys(dialog: dict, index: int) -> list[str]:
    """The keys that choose option `index`: arrows from the cursor to its row, then Space to
    tick it when several answers are allowed, or Enter."""
    row = dialog["rows"][index]
    step = "Down" if row > dialog["cursor"] else "Up"
    ticks = dialog["multi"] and index < len(dialog["options"]) - 1
    return [step] * abs(row - dialog["cursor"]) + ["Space" if ticks else "Enter"]


def detect_ask_user_question(content: str) -> dict | None:
    """Claude Code's single-select AskUserQuestion picker (arrow keys + Enter).
    Multi-select variants ([ ] checkboxes) are deliberately not detected here.
    Returns {question, options, hash} or None; the dialog of newer versions also has what
    ask_dialog_keys needs, and may allow several answers."""
    dialog = detect_ask_dialog(content)
    if dialog is not None:
        return dialog
    lines = content.split("\n")
    footer_idx = _footer_index(lines)
    if footer_idx is None:
        return None
    opt_re = re.compile(r"^\s*(?:❯\s*)?(?:[↑↓]\s*)?(\d+)\.\s+(.+)$")  # ↑↓: a scrolling list's edge rows
    # A preview panel drawn with box characters to the right of an option would
    # otherwise be captured as part of its text.
    preview_panel_re = re.compile(r"\s{2,}[┌┐└┘│─┬┴├┤┼╭╮╰╯].*$")
    found = []
    for i, line in enumerate(lines[:footer_idx]):
        m = opt_re.match(line)
        if m:
            found.append((i, int(m.group(1)), preview_panel_re.sub("", m.group(2)).strip()))
    if len(found) < 2:
        return None
    nums = [f[1] for f in found]
    if nums[0] != 1 or nums != list(range(1, len(nums) + 1)):
        return None
    option_texts = [f[2] for f in found]
    if any(re.match(r"^\[[ xX]\]\s", t) for t in option_texts):
        return None  # multi-select: no phone UI for it
    real = []
    for text in option_texts:  # drop the trailing meta rows
        if re.match(r"^type something\.?$", text, re.IGNORECASE) or re.match(r"^chat about this$", text, re.IGNORECASE):
            break
        real.append(text)
    if not real:
        return None
    first_idx = found[0][0]
    question_lines: list[str] = []  # contiguous lines above the options; the question may wrap
    for j in range(first_idx - 1, max(-1, first_idx - 8), -1):
        s = lines[j].strip()
        if not s:
            if question_lines:
                break
            continue
        if any(ch in s for ch in "☐✔←→") or "Submit" in s:
            break
        question_lines.insert(0, s)
    question = " ".join(question_lines) or "Claude is asking a question"
    block = "\n".join(lines[max(0, first_idx - 2): footer_idx])
    return {"question": question, "options": real, "hash": _md5(block)}


def detect_multiselect_prompt(content: str) -> dict | None:
    """Claude Code's multi-select AskUserQuestion (checkbox rows + a "Submit" tab).
    The phone cannot answer it, so the daemon selects the trailing "Chat about this"
    row instead. Returns {label, hash, down_presses} or None."""
    lines = content.split("\n")
    footer_idx = _footer_index(lines)
    if footer_idx is None:
        return None
    glyphs = "☐✔□✓"  # varies by Claude Code version / terminal font
    header_idx = None
    label = "a question"
    for i, line in enumerate(lines[:footer_idx]):
        s = line.strip()
        if "Submit" in s and (any(ch in s for ch in glyphs) or "←" in s or "→" in s):
            header_idx = i
            m = re.search(rf"[{glyphs}]\s*([A-Za-z][\w \-]*?)\s+[{glyphs}]\s*Submit", s)
            if m:
                label = m.group(1).strip()
            break
    if header_idx is None:
        return None
    opt_re = re.compile(r"^\s*(?:❯\s*)?(\d+)\.\s+(.+)$")
    rows = []
    for line in lines[header_idx:footer_idx]:
        m = opt_re.match(line)
        if m:
            rows.append((int(m.group(1)), m.group(2).strip()))
    if len(rows) < 2:
        return None
    nums = [r[0] for r in rows]
    if nums[0] != 1 or nums != list(range(1, len(nums) + 1)):
        return None
    if not re.match(r"^chat about this$", rows[-1][1], re.IGNORECASE):
        return None
    block = "\n".join(lines[header_idx:footer_idx])
    return {"label": label, "hash": _md5(block), "down_presses": len(rows) - 1}


# ── idle / error / retry states ────────────────────────────────────────────


TRUST_YES = "Yes, I trust this folder"
TRUST_NO = "No, exit"


def detect_claude_trust_dialog(pane: str) -> dict | None:
    """Claude Code's dialog on the first open of a folder ("Is this a project you created
    or one you trust?"): arrow keys move, Enter confirms, "No, exit" is preselected. A
    headless start on a fresh folder sits here until someone answers. Returns
    {question, options, folder, hash} or None."""
    if TRUST_YES not in pane or "enter to confirm" not in pane.lower():  # small letters since 2.1.346
        return None
    lines = [ln.strip() for ln in pane.split("\n")]
    folder = ""
    for i, ln in enumerate(lines):
        if ln.startswith(("Accessing workspace:", "Trust this folder?")):
            folder = next((below for below in lines[i + 1:] if below), "")  # may follow an empty line
            break
    where = f" {folder}" if folder else ""
    question = f"Claude Code asks whether to trust this folder before it reads, edits and runs files there:{where}"
    return {"question": question, "options": [TRUST_YES, TRUST_NO], "folder": folder,
            "hash": hashlib.sha1(f"trust:{folder}".encode()).hexdigest(),
            # "No, exit" is preselected: Down moves to "Yes".
            "keys": {TRUST_YES: ["Down", "Enter"], TRUST_NO: ["Enter"]}}


GEMINI_TRUST_QUESTION = "Do you trust the files in this folder?"
_GEMINI_TRUST_ROW = re.compile(r"^(?P<cursor>●\s*)?(?P<n>\d)\.\s+(?P<text>.+?)$")


def detect_gemini_trust_dialog(pane: str) -> dict | None:
    """Gemini CLI's question on the first open of a folder: a numbered menu in a box
    (Trust folder, Trust parent folder, Don't trust), ● on the selected row, arrow keys
    and Enter. A prompt typed into it is lost, and Gemini restarts once a folder is
    trusted (seen with 0.72.0, 2026-12-05). Returns the same shape as the Claude one."""
    pane = _after_gemini_restart(pane)
    if GEMINI_TRUST_QUESTION not in pane:
        return None
    rows, selected = [], 0
    for ln in pane.split("\n"):
        m = _GEMINI_TRUST_ROW.match(ln.strip().strip("│").strip())
        if m and int(m.group("n")) == len(rows) + 1:
            if m.group("cursor"):
                selected = len(rows)
            rows.append(m.group("text").strip())
    if len(rows) < 2:
        return None
    folder = ""
    m = re.match(r"^Trust folder \((.+)\)$", rows[0])
    if m:
        folder = m.group(1)
    where = f": {folder}" if folder else ""
    question = ("Gemini asks whether to trust the files in this folder"
                f"{where}. A trusted folder's own commands, hooks, MCP servers and settings load and can run code.")
    keys = {}
    for i, row in enumerate(rows):
        move = "Down" if i > selected else "Up"
        keys[row] = [move] * abs(i - selected) + ["Enter"]
    return {"question": question, "options": rows, "folder": folder,
            "hash": hashlib.sha1(f"trust:gemini:{'|'.join(rows)}".encode()).hexdigest(), "keys": keys}


GROK_TRUST_QUESTION = "Do you trust the contents of this directory?"
GROK_TRUST_YES = "Yes, proceed"
GROK_TRUST_NO = "No, quit"


def detect_grok_trust_dialog(pane: str) -> dict | None:
    """Grok Build's question on the first open of a folder: "Yes, proceed" (key y) or
    "No, quit" (key n). Any y or n in a typed prompt answers it ("say hi" said yes,
    2026-12-05). Returns the same shape as the Claude one."""
    if GROK_TRUST_QUESTION not in pane or GROK_TRUST_YES not in pane:
        return None
    lines = [ln.strip() for ln in pane.split("\n")]
    folder = ""
    for i, ln in enumerate(lines):
        if ln == GROK_TRUST_QUESTION and i + 1 < len(lines):
            folder = lines[i + 1]
            break
    where = f": {folder}" if folder else ""
    question = f"Grok asks whether to trust this folder before it runs or changes anything in it{where}"
    return {"question": question, "options": [GROK_TRUST_YES, GROK_TRUST_NO], "folder": folder,
            "hash": hashlib.sha1(f"trust:grok:{folder}".encode()).hexdigest(),
            "keys": {GROK_TRUST_YES: ["y"], GROK_TRUST_NO: ["n"]}}


COPILOT_TRUST_QUESTION = "Do you trust the files in this folder?"


def detect_copilot_trust_dialog(pane: str) -> dict | None:
    """Copilot CLI's question on the first open of a folder: a numbered menu in a box (Yes,
    Yes and remember this folder, No), ❯ on the selected row, arrow keys and Enter (seen
    with 1.0.123, 2026-12-09). Returns the same shape as the Claude one."""
    if COPILOT_TRUST_QUESTION not in pane or "Confirm folder trust" not in pane:
        return None
    rows, selected = [], 0
    after = pane.split(COPILOT_TRUST_QUESTION, 1)[1]
    for ln in after.split("\n"):
        m = _QUESTION_ROW.match(ln.strip().strip("│┃").strip())
        if m and int(m.group("n")) == len(rows) + 1:
            if m.group("cursor"):
                selected = len(rows)
            rows.append(_SHORTCUT.sub("", m.group("text")).strip())
    if len(rows) < 2:
        return None
    question = ("Copilot asks whether to trust the files in this folder. In a trusted folder it can read files and, "
                "with your permission, edit them or run code and shell commands.")
    keys = {}
    for i, row in enumerate(rows):
        move = "Down" if i > selected else "Up"
        keys[row] = [move] * abs(i - selected) + ["Enter"]
    return {"question": question, "options": rows, "folder": "",
            "hash": hashlib.sha1(f"trust:copilot:{'|'.join(rows)}".encode()).hexdigest(), "keys": keys}


ANTIGRAVITY_TRUST_QUESTION = "Do you trust the contents of this project?"


def detect_antigravity_trust_dialog(pane: str) -> dict | None:
    """Antigravity CLI's question on the first open of a folder: "Yes, I trust this
    folder" (preselected) and "No, exit", arrow keys and Enter; the CLI goes on without a
    restart (seen with 1.6.1, 2026-12-19). Returns the same shape as the Claude one."""
    if ANTIGRAVITY_TRUST_QUESTION not in pane or TRUST_YES not in pane:
        return None
    lines = [ln.strip() for ln in pane.split("\n")]
    folder = ""
    for i, ln in enumerate(lines):
        if ln.startswith("Accessing workspace:"):
            folder = next((x for x in lines[i + 1:i + 4] if x), "")
            break
    selected = next((0 if TRUST_YES in ln else 1 for ln in lines if ln.startswith(">") and
                     (TRUST_YES in ln or TRUST_NO in ln)), 0)
    where = f": {folder}" if folder else ""
    question = f"Antigravity asks whether to trust this folder before it reads, edits and runs files there{where}"
    keys = {TRUST_YES: ["Enter"] if selected == 0 else ["Up", "Enter"],
            TRUST_NO: ["Down", "Enter"] if selected == 0 else ["Enter"]}
    return {"question": question, "options": [TRUST_YES, TRUST_NO], "folder": folder,
            "hash": hashlib.sha1(f"trust:antigravity:{folder}".encode()).hexdigest(), "keys": keys}


def detect_trust_dialog(pane: str, agent: str) -> dict | None:
    """The agent's own "trust this folder" question, for the agents that ask one (Codex
    and Cursor are started trusting; scoot does not ask). {question, options, folder,
    hash, keys}: ``keys`` maps each option to the keys that choose it."""
    if agent == "claude":
        return detect_claude_trust_dialog(pane)
    if agent == "gemini":
        return detect_gemini_trust_dialog(pane)
    if agent == "grok":
        return detect_grok_trust_dialog(grok_main_column(pane))
    if agent == "copilot":
        return detect_copilot_trust_dialog(pane)
    if agent == "antigravity":
        return detect_antigravity_trust_dialog(pane)
    return None


GEMINI_RESTARTING = "is restarting to apply the trust changes"


def _after_gemini_restart(pane: str) -> str:
    """The part of the pane after Gemini's last restart: the answered trust question
    stays above it in the scrollback the daemon reads."""
    at = pane.rfind(GEMINI_RESTARTING)
    return pane if at < 0 else pane[at + len(GEMINI_RESTARTING):]


def gemini_input_ready(pane: str) -> bool:
    """Gemini's input box is on screen with no trust question since its last restart."""
    rest = _after_gemini_restart(pane)
    return "Type your message" in rest and GEMINI_TRUST_QUESTION not in rest


MCP_ENABLE_ALL = "Enable all"
MCP_SKIP_ALL = "Skip all"
_MCP_ONE = re.compile(r"^New MCP server found in [^:]+:\s*(?P<name>.+)$")
_MCP_MANY = re.compile(r"^(?P<count>\d+) new MCP servers found")
_MCP_MENU_ROW = re.compile(r"^(?P<cursor>❯\s*)?(?:\d+\.\s+)?(?P<text>(?:Use this|Continue without)\b.*)$")
_MCP_CHECK_ROW = re.compile(r"^(?P<cursor>❯\s*)?\[(?P<mark>.)\]\s+(?P<name>.+)$")
_MCP_WARNING = "MCP servers may execute code or access system resources."


def detect_claude_mcp_dialog(pane: str) -> dict | None:
    """Claude Code's startup dialog for servers a repository's .mcp.json declares. One server
    is a three-option menu; several are a checklist, all ticked at first, with "Enable
    selected" under it. Nothing reaches the input prompt until it is answered. Returns
    {question, options, mode, cursor, rows, hash} or None; `rows` are the menu's options or
    the checklist rows in view as (name, ticked), and `cursor` may be on "Enable selected"
    (len(rows)). A checklist also has `count`, every server, in view or not."""
    lines = [ln.strip() for ln in pane.split("\n")]
    one = next((m for m in map(_MCP_ONE.match, lines) if m), None)
    if one and "enter to confirm" in pane.lower():
        matches = [m for m in map(_MCP_MENU_ROW.match, lines) if m]
        if not matches:
            return None
        rows = [m["text"] for m in matches]
        cursor = next((i for i, m in enumerate(matches) if m["cursor"]), 0)
        name = one["name"]
        return {"question": f"Claude Code found a new MCP server in this project: {name}. {_MCP_WARNING}",
                "options": rows, "mode": "menu", "cursor": cursor, "rows": rows,
                "hash": hashlib.sha1(f"mcp:{name}".encode()).hexdigest()}
    many = next((m for m in map(_MCP_MANY.match, lines) if m), None)
    if not many or "Enable selected" not in pane or "space to select" not in pane.lower():
        return None
    matches = [m for m in map(_MCP_CHECK_ROW.match, lines) if m]
    if not matches:
        return None
    rows = [(m["name"], m["mark"].strip() != "") for m in matches]
    cursor = next((i for i, m in enumerate(matches) if m["cursor"]), len(rows))
    count = int(many["count"])
    names = ", ".join(name for name, _ in rows)
    if len(rows) < count:  # the list scrolls; the hash ignores which rows are in view
        names += f" and {count - len(rows)} more"
    return {"question": f"Claude Code found {count} new MCP servers in this project: {names}. {_MCP_WARNING}",
            "options": [MCP_ENABLE_ALL, MCP_SKIP_ALL], "mode": "checklist", "cursor": cursor, "rows": rows,
            "count": count, "hash": hashlib.sha1(f"mcp:{count}".encode()).hexdigest()}


def mcp_menu_keys(dialog: dict, answer: str) -> list[str] | None:
    """The keys that pick `answer` in the one-server menu, or None if it is not an option."""
    if answer not in dialog["options"]:
        return None
    move = dialog["options"].index(answer) - dialog["cursor"]
    return ["Down"] * move + ["Up"] * -move + ["Enter"]


# A narrow pane cuts the shortcut row with an ellipsis ("⏸ manual mode on · esc to i…", seen
# at 32 columns on 2.1.325; auto mode's longer label loses the hint below about 57), so
# "esc to interrupt" is not there to find mid-turn.
_CUT_INTERRUPT_HINT = re.compile(r"esc([ a-z]{0,12})…")
# The live status line above the composer: "✢ Photosynthesizing… (17s · ↓ 239 tokens)",
# "· Pouncing… (2s · thinking)". The finished-turn line ("✻ Baked for 4s · done ...") has
# no ellipsis and no parenthesis.
_STATUS_LINE = re.compile(r"^[·✢✳✶✻✽*] \S+… \(\d")


def _turn_running_in_narrow_pane(pane: str) -> bool:
    """A turn is running although the pane is too narrow to show "esc to interrupt": the
    hint is there cut short, or the live status line sits above the composer. Without this
    the daemon wrote idle two seconds into the turn and the phone's working indicator
    vanished long before the response (seen 2026-11-14)."""
    tail = [ln.strip() for ln in pane.split("\n") if ln.strip()][-8:]
    for ln in tail:
        cut = _CUT_INTERRUPT_HINT.search(ln)
        if cut and " to interrupt".startswith(cut.group(1)):
            return True
        if _STATUS_LINE.match(ln):
            return True
    return False


SESSION_ENDED_SENTINEL = "--- session ended ---"  # echoed by the start script once the agent exits


def session_ended(pane: str) -> bool:
    """The start script's ended line is the last thing in the pane (with its "Press Enter
    to close" under it): the agent exited or was killed. The agent's last frame may still
    be drawn above it, ❯ included."""
    tail = [ln.strip() for ln in pane.split("\n") if ln.strip()][-3:]
    return SESSION_ENDED_SENTINEL in tail


def detect_idle_prompt(pane: str, agent: str = "claude") -> bool:
    """The agent waits at its input prompt and no turn runs. For the other agents a hook
    reports the end of a turn, but a command that runs no turn (picking a model) fires
    none, and the session stayed "working" (2026-12-06), so each prompt is known here:
    Codex's "› " input with "? for shortcuts" and no "esc to interrupt"; Gemini's "Type
    your message" with no "esc to cancel"; Grok Build's footer ("[unified]") with no
    "Ctrl+c:cancel". The old Grok CLI and the old Cursor CLI are not read here.

    Claude is at the ❯ input prompt and not processing (no spinner anywhere). The trust
    dialog's "❯ No, exit" is a cursor on an option, not the input prompt."""
    if agent != "claude":
        return _other_agent_idle(pane, agent)
    # Claude Code 2.x: the ❯ composer stays visible for the whole turn and the spinner
    # glyphs changed, so the shortcut row is the reliable signal. It reads "esc to
    # interrupt" during the turn and "? for shortcuts" at the real idle prompt
    # (confirmed on 2.1.284 with pane captures).
    if "esc to interrupt" in pane or session_ended(pane):
        return False
    if any(c in SPINNERS for c in pane) or TRUST_YES in pane:
        return False
    if _turn_running_in_narrow_pane(pane):
        return False
    tail = [ln.strip() for ln in pane.split("\n") if ln.strip()][-6:]
    # A dialog's footer: its ❯ is a cursor on an option, whichever dialog this turns out to be.
    if any(ln.lower().startswith(("enter to confirm", "space to select")) or ln.lower().endswith("· esc to cancel")
           for ln in tail):
        return False
    return any(ln.startswith("❯") for ln in tail)


def _other_agent_idle(pane: str, agent: str) -> bool:
    pane = _own_screen(pane, agent)
    tail = [ln.strip() for ln in pane.split("\n") if ln.strip()][-8:]
    if agent == "codex":
        return ("esc to interrupt" not in pane and any(ln.startswith("›") for ln in tail)
                and any("? for shortcuts" in ln for ln in tail))
    if agent == "gemini":
        return "Type your message" in pane and "esc to cancel" not in pane
    if agent in ("grok", "cursor"):
        return (any("[unified]" in ln for ln in tail) and "Ctrl+c:cancel" not in pane
                and any(re.match(r"^│\s*❯", ln) for ln in tail))
    if agent == "copilot":
        # The input field sits between its two edges above the footer, also while a turn
        # runs; the footer then reads "Working ... ctrl+c interrupt". A dialog replaces the
        # field. A picker's search field looks like it; its footer ends "esc to cancel".
        return (len(tail) >= 4 and "ctrl+c interrupt" not in tail[-1] and "esc to cancel" not in tail[-1]
                and bool(_COPILOT_EDGE.match(tail[-2])) and any(_COPILOT_EDGE.match(ln) for ln in tail[-8:-2]))
    if agent == "antigravity":
        # The input field ("> ") sits between two rules above the footer, also while a
        # turn runs; the footer then starts "esc to cancel". At rest it reads "? for
        # shortcuts", or only the mode and the model once something is typed. A menu or a
        # question replaces the field and has no rule under it.
        return (len(tail) >= 4 and "esc to cancel" not in tail[-1] and bool(_RULE.match(tail[-2]))
                and tail[-3].startswith(">") and bool(_RULE.match(tail[-4])))
    return False


def scoot_status_model(pane: str) -> str:
    """The model scoot runs, from its status bar ("│  ⚙ openai/chat-latest  │"), which
    follows a /model change at once. "" when the bar is not on screen."""
    for ln in reversed(pane.split("\n")):
        m = re.search(r"⚙\s+([^\s·]+)", ln)  # "openai/gpt-5.4·m": the effort follows a "·"
        if m and "│" in ln:
            return m.group(1)
    return ""


def detect_refused_prompt(pane: str, prompt_text: str) -> str | None:
    """The error Claude printed under a prompt it refused without starting a turn
    (out of usage credits, login expired), or None.

    The refusal renders as the echoed prompt with a ``⎿`` block right under it and no
    turn ever starts, so the shortcut row never says "esc to interrupt":

        ❯ Hey
          ⎿  You're out of usage credits. Run /usage-credits to keep using ...
             models.

    The caller says which prompt it delivered; the block must sit under that echo, so
    an older turn's ``⎿`` output lines are never mistaken for a refusal."""
    if "esc to interrupt" in pane:
        return None
    head = prompt_text.strip().split("\n")[0][:40]
    if not head:
        return None
    lines = pane.split("\n")
    start = None
    for i, ln in enumerate(lines):  # the last echo of this prompt
        stripped = ln.strip()
        if stripped.startswith("❯") and stripped.lstrip("❯").strip().startswith(head):
            start = i
    if start is None:
        return None
    collected: list[str] = []
    echo_tail = 0  # a long prompt's echo wraps; step over its own continuation lines
    for ln in lines[start + 1:]:
        stripped = ln.strip()
        if not collected:
            if not stripped:
                continue
            if stripped.startswith("⎿"):
                collected.append(stripped.lstrip("⎿").strip())
                continue
            if (stripped.startswith(("⏺", "✻", "❯", "·", "✢", "✳", "✶", "✽"))
                    or set(stripped) <= set("─")):
                return None  # a turn ran, or nothing but the composer follows
            echo_tail += 1
            if echo_tail > 6:
                return None
            continue
        if stripped.startswith(("❯", "⎿")) or not stripped or set(stripped) <= set("─"):
            break
        collected.append(stripped)  # a wrapped continuation line
    return " ".join(collected) if collected else None


def detect_gemini_idle(pane: str) -> bool:
    """Gemini CLI shows "Type your message or @path/to/file" only when idle."""
    return "Type your message" in pane


def detect_cursor_idle(pane: str) -> bool:
    """Cursor CLI prints "Add a follow-up" at the bottom once a turn finishes."""
    return "Add a follow-up" in pane


def detect_cursor_error(pane: str) -> str:
    """Cursor CLI's own error block (e.g. its usage limit), which fires no hook and
    shows no idle marker. Prefers the friendlier "chatMessage:" text. "" if none."""
    m = re.search(r"^\s*Error:\s*(.+)$", pane, re.MULTILINE)
    if not m:
        return ""
    cm = re.search(r"chatMessage:\s*(.+?)(?=\n\s*spendLimits|\n\s*\n|\Z)", pane, re.DOTALL)
    if cm:
        text = re.sub(r"^\*(.+)\*$", r"\1", cm.group(1).strip(), flags=re.DOTALL).strip()
        return re.sub(r"\s*\n\s*", " ", text)  # un-wrap the pane's line breaks
    return m.group(1).strip()


_RETRY_BANNER = re.compile(r"^(?:[^\w\s(]\s*)?(?P<desc>[^·]+?)\s*·\s*Retrying in\s+\d+\s*s\s*·\s*attempt\s+"
                           r"(?P<attempt>\d+)\s*/\s*(?P<total>\d+)\s*$")


def _composer_top(lines: list[str]) -> int | None:
    """Index of the full-width rule right above Claude's input line (the last ❯ line
    under a rule), or None when no input box is on screen."""
    for i in range(len(lines) - 1, -1, -1):
        if not lines[i].strip().startswith("❯"):
            continue
        for j in range(i - 1, -1, -1):
            prev = lines[j].strip()
            if prev:
                return j if set(prev) <= {"─"} else None
    return None


def detect_claude_retry(pane: str) -> dict | None:
    """Claude Code's in-progress API retry banner ("<error> · Retrying in 10s · attempt
    6/10"). The turn never ends while retrying, so no Stop hook fires; this is the only
    signal. Returns {message, attempt, total}.

    Only Claude's own status line counts: the last line above the input box, starting
    with its spinner glyph. The same words anywhere else are a tool's output (seen
    2026-10-26: a session that printed another session's pane sent that banner, with
    the other pane's name in front, to the phone as its own retry)."""
    lines = pane.split("\n")
    top = _composer_top(lines)
    if top is None:
        return None
    status = next((ln.strip() for ln in reversed(lines[:top]) if ln.strip()), "")
    m = _RETRY_BANNER.match(status)
    if not m:
        return None
    desc = m.group("desc").strip()
    if not desc:
        return None
    return {"message": desc, "attempt": int(m.group("attempt")), "total": int(m.group("total"))}


# ── responses from panes and transcripts ───────────────────────────────────


def extract_gemini_response(pane: str) -> str:
    """The last Gemini CLI response: lines from the last "✦" up to the input border."""
    lines = pane.split("\n")
    last_diamond = -1
    for i, line in enumerate(lines):
        if line.strip().startswith("✦"):
            last_diamond = i
    if last_diamond == -1:
        return ""
    stoppers = ("▄", "▀", "─", "ℹ", "Shift+Tab", "? for shortcuts", "workspace (", "branch", "sandbox")
    out = []
    for line in lines[last_diamond:]:
        s = line.strip()
        if any(s.startswith(x) or x in s for x in stoppers):
            break
        if s:
            out.append(s.removeprefix("✦ "))
    return "\n".join(out).strip()


def cursor_latest_transcript(project_dir: str) -> str | None:
    """The most recently modified Cursor transcript for this project directory.

    Cursor keeps a folder per workspace under ``~/.cursor/projects`` and writes the
    workspace's real path into its ``.workspace-trusted`` file, so that file decides.
    The folder's name is only a first guess: every run of non-alphanumerics becomes one
    "-" and the ends are trimmed ("/Users/x/y" is "Users-x-y", "/tmp/a/-b" is
    "tmp-a-b"). Guessing the name with one "-" per character missed a folder with a
    component that starts with a dash or holds two separators in a row (2026-11-21)."""
    projects = Path.home() / ".cursor" / "projects"
    wanted = _real(project_dir)
    names = [re.sub(r"[^a-zA-Z0-9]+", "-", path).strip("-") for path in dict.fromkeys((project_dir, wanted))]
    # A guessed name can belong to another path ("/a/b" and "/a-b" give the same one): a
    # folder that records a different workspace is not this project's.
    folders = [f for f in (projects / name for name in names if name) if _cursor_workspace(f) in ("", wanted)]
    try:
        folders += [f for f in projects.iterdir() if f not in folders and _cursor_workspace(f) == wanted]
    except OSError:
        pass
    candidates: list[tuple[float, str]] = []
    for folder in folders:
        try:
            candidates += [(p.stat().st_mtime, str(p)) for p in (folder / "agent-transcripts").glob("*/*.jsonl")]
        except OSError:
            continue
    return max(candidates)[1] if candidates else None


def _real(path: str) -> str:
    try:
        return os.path.realpath(path)
    except OSError:
        return path


def _cursor_workspace(folder: Path) -> str:
    """The workspace path Cursor recorded for one of its project folders, "" when it has none."""
    try:
        recorded = json.loads((folder / ".workspace-trusted").read_text(encoding="utf-8")).get("workspacePath")
    except (OSError, ValueError, AttributeError):
        return ""
    return _real(recorded) if isinstance(recorded, str) and recorded else ""


def last_logged_assistant_message(log_path: Path) -> str:
    """The most recent assistant message already in the local session log, so an idle
    fallback never double-writes what a hook already captured."""
    if not log_path.exists():
        return ""
    last = ""
    try:
        for line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if entry.get("type") == "message" and entry.get("role") == "assistant":
                last = entry.get("content", "")
    except OSError:
        return ""
    return last


# What Claude shows in an empty input box after Enter while a turn is still busy (an API
# retry, a long tool call): the prompt is queued and runs when the turn frees up.
CLAUDE_QUEUED_PLACEHOLDER = "Press up to edit queued messages"


def pane_input_is_empty(pane: str) -> bool | None:
    """Claude Code only: True when the input box (the ❯ line directly under a full-width
    separator) is empty, False when it holds text, None when no input box is visible.
    The separator check keeps an AskUserQuestion's "❯ 1. Red" from reading as typed text.
    The queued-prompt placeholder counts as empty: the prompt was taken (seen 2026-10-26:
    every phone prompt during an API retry was reported as not delivered, then ran)."""
    lines = pane.splitlines()
    for i in range(len(lines) - 1, -1, -1):
        stripped = lines[i].strip()
        if not stripped.startswith("❯"):
            continue
        prev = ""
        for j in range(i - 1, -1, -1):
            if lines[j].strip():
                prev = lines[j].strip()
                break
        if prev and set(prev) <= {"─"}:
            return stripped[1:].strip() in ("", CLAUDE_QUEUED_PLACEHOLDER)
    return None


def has_claude_history(project_dir: Path) -> bool:
    """Whether Claude Code has a transcript for this folder (so --continue works). Claude
    replaces every non-alphanumeric character with "-"; a folder with no *.jsonl does not count."""
    encoded = re.sub(r"[^a-zA-Z0-9]", "-", str(project_dir))
    hist = Path.home() / ".claude" / "projects" / encoded
    return hist.is_dir() and any(hist.glob("*.jsonl"))


def has_scoot_history(project_dir: Path) -> bool:
    """Whether scoot has a saved session for this workspace root (so --continue resumes it).
    scoot keeps one JSON per session under ~/.local/state/scoot/sessions (SCOOT_STATE_DIR overrides)."""
    state = Path(os.environ.get("SCOOT_STATE_DIR") or Path.home() / ".local/state/scoot")
    for f in (state / "sessions").glob("*.json"):
        try:
            if json.loads(f.read_text(encoding="utf-8")).get("root") == str(project_dir):
                return True
        except (OSError, ValueError):
            continue
    return False


def scoot_saved_model(project_dir: Path) -> str:
    """The model scoot's newest saved session for this folder ran on (what --continue
    resumes with), or "" when there is none."""
    state = Path(os.environ.get("SCOOT_STATE_DIR") or Path.home() / ".local/state/scoot")
    best, model = -1.0, ""
    for f in (state / "sessions").glob("*.json"):
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
            if data.get("root") == str(project_dir) and f.stat().st_mtime > best:
                best, model = f.stat().st_mtime, str(data.get("active_model") or data.get("model") or "")
        except (OSError, ValueError, AttributeError):
            continue
    return model


def detect_codex_update_dialog(pane: str) -> bool:
    """Codex's startup "Update available" menu (brew installs: "1. Update now / 2. Skip /
    3. Skip until next version"). The installer turns the check off in the Codex config,
    so this is the backstop for a config the user restored or a Codex that ignored it."""
    return "Update now" in pane and ("Skip until next version" in pane or "Press enter to continue" in pane)


def interrupt_key(pane: str, agent: str) -> str | None:
    """The key that ends the agent's running turn and keeps the session, for /interrupt.
    Escape does it in Claude Code, Codex, Gemini CLI and scoot (checked 2026-12-06). Grok
    Build, which also runs as `grok` and `cursor-agent`, ignores Escape mid-turn and stops
    on Ctrl+C, which would quit it at an empty prompt; it shows "Ctrl+c:cancel" in its
    footer only while a turn runs, so Ctrl+C is sent only then. None: nothing to stop."""
    if agent in ("grok", "cursor"):
        pane = grok_main_column(pane)
        # The footer only: an answer that quotes the legend is not a running turn, and a
        # Ctrl+C at rest quits Grok Build (review, 2026-12-06).
        footer = "\n".join([ln for ln in pane.splitlines() if ln.strip()][-2:])
        if "Ctrl+c:cancel" in footer:
            return "C-c"
        if "[unified]" in footer or "Shift+Tab:mode" in footer:  # Grok Build at rest
            return None
    if agent == "copilot":
        # Copilot ignores Escape mid-turn too and stops on Ctrl+C, which its footer offers
        # only while a turn runs (1.0.123, 2026-12-09); at rest there is nothing to stop.
        rows = [ln for ln in pane.splitlines() if ln.strip()]
        return "C-c" if rows and "ctrl+c interrupt" in rows[-1] else None
    return "Escape"


UNREAD_SCREEN_KEYS = (("Enter", "Enter"), ("Down", "Down"), ("Up", "Up"), ("Esc (close)", "Escape"))
UNREAD_SCREEN_ROWS = 20
# A view over the conversation says how to leave it: "Esc close", "esc to cancel", "Press
# Esc to go back". (A running turn's "esc to interrupt" is not one, and is ruled out first.)
_ESC_CLOSES = re.compile(r"\besc(?:ape)?\b[^\n]{0,14}\b(?:close|cancel|back|dismiss|exit|quit)\b", re.IGNORECASE)


_FRAME = "─━│┃╭╮╰╯┌┐└┘├┤┬┴┼═║╔╗╚╝▏▕"


def _plain_row(line: str) -> str:
    """A screen row as text for a card: without the frame around it, its wide gaps drawn
    together, and cut where a card would wrap it many times. "" for a row that is frame only."""
    text = re.sub(r"\s{3,}", "  ", line.strip().strip(_FRAME).strip())
    if not text.strip(_FRAME + " "):
        return ""
    return text if len(text) <= 110 else text[:109].rstrip() + "…"


def turn_running(pane: str, agent: str) -> bool:
    """The agent's screen says a turn is under way: the key that stops one is on offer."""
    pane = _own_screen(pane, agent)
    rows = [ln for ln in pane.splitlines() if ln.strip()]
    footer = "\n".join(rows[-2:])
    if agent == "claude":
        return "esc to interrupt" in pane or any(c in SPINNERS for c in pane) or _turn_running_in_narrow_pane(pane)
    if agent == "codex":
        return "esc to interrupt" in pane
    if agent == "gemini":
        return "esc to cancel" in pane
    if agent in ("grok", "cursor"):
        return "Ctrl+c:cancel" in footer
    if agent == "copilot":
        return bool(rows) and "ctrl+c interrupt" in rows[-1]
    if agent == "antigravity":
        return bool(rows) and "esc to cancel" in rows[-1]
    return True  # not known: never call its screen unread


def unread_screen(pane: str, agent: str) -> dict | None:
    """What an agent shows when it is neither at its input prompt nor in a turn, and no
    reader above knows the screen: a picker or a dialog in a look this version does not
    know yet (Grok Build 2.0.25 redrew its `/model` list, and the command showed nothing
    in the apps, 2026-12-24). The daemon asks only after a command it typed, and sends the
    screen's last rows as a card with the keys that move in a list and close it, in the
    shape of a menu. None when the agent is at its prompt with no view over it, works, has ended, or is an
    agent whose prompt is not read here (scoot, the old Grok and Cursor CLIs)."""
    if agent not in ("claude", "codex", "gemini", "grok", "cursor", "copilot", "antigravity"):
        return None
    own = _own_screen(pane, agent)
    if agent in ("grok", "cursor") and "[unified]" not in own and "Shift+Tab:mode" not in own:
        return None  # not Grok Build
    if turn_running(pane, agent) or session_ended(pane):
        return None
    if dialog_is_open(pane, agent) or blocking_view_key(pane, agent):
        return None  # a reader of its own has it
    rows = [r for r in (_plain_row(ln) for ln in own.split("\n")) if r][-UNREAD_SCREEN_ROWS:]
    if len(rows) < 2:
        return None
    # Grok Build keeps its input box under a view it lays over the conversation (/hooks),
    # so the prompt alone does not say the agent is free: the view's own way out does.
    if detect_idle_prompt(pane, agent) and not any(_ESC_CLOSES.search(r) for r in rows):
        return None
    text = "\n".join(rows)
    return {"question": text, "options": [label for label, _ in UNREAD_SCREEN_KEYS],
            "option_keys": [[key] for _, key in UNREAD_SCREEN_KEYS], "hash": _md5("unread\n" + text),
            "structure": f"{agent}-unread", "cursor": None, "menu": True, "arrows": False, "unread": True}


def blocking_view_key(pane: str, agent: str) -> str | None:
    """A full-screen view that swallows typed text and hides the input box, and the key
    that closes it; None when there is none. Text typed into one was lost while the feed
    showed it as sent (2026-12-06): Claude Code's transcript view (ctrl+o, "Showing
    detailed transcript") and Codex's pager (/diff and other long output, "q close")."""
    if agent == "claude" and "Showing detailed transcript" in pane and "ctrl+o to toggle" in pane:
        return "C-o"
    if agent == "codex":
        tail = [ln.strip() for ln in pane.splitlines() if ln.strip()][-3:]
        if any(ln == "q close" or ln.endswith(" q close") for ln in tail) and any("to scroll" in ln for ln in tail):
            return "q"
    return None


def dialog_is_open(pane: str, agent: str) -> bool:
    """A prompt that owns the keyboard is on screen, so typed text would go into it."""
    return bool(
        detect_permission_prompt(pane)
        or detect_ask_user_question(pane)
        or detect_multiselect_prompt(pane)
        or detect_trust_dialog(pane, agent)
        or (agent == "claude" and detect_claude_mcp_dialog(pane))
        or (agent == "cursor" and detect_cursor_native_prompt(pane))
        or (agent == "codex" and detect_codex_update_dialog(pane))
    )
