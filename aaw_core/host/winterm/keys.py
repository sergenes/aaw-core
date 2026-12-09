"""tmux key names as the bytes a terminal sends for them.

`send-keys -t s Enter Down C-c` sends three keys; a word that is not a key name is typed
as text, as tmux does. `send-keys -l` types every argument as text.
"""

from __future__ import annotations

NAMED = {
    "Enter": "\r",
    "Escape": "\x1b",
    "Tab": "\t",
    "BTab": "\x1b[Z",
    "Space": " ",
    "BSpace": "\x7f",
    "Up": "\x1b[A",
    "Down": "\x1b[B",
    "Right": "\x1b[C",
    "Left": "\x1b[D",
    "Home": "\x1b[1~",
    "End": "\x1b[4~",
    "IC": "\x1b[2~",
    "DC": "\x1b[3~",
    "PageUp": "\x1b[5~",
    "PPage": "\x1b[5~",
    "PageDown": "\x1b[6~",
    "NPage": "\x1b[6~",
}
ALIASES = {"Esc": "Escape", "Return": "Enter", "Backspace": "BSpace", "Delete": "DC", "Insert": "IC"}


def key_bytes(name: str) -> str:
    """One send-keys argument as what the terminal would send."""
    name = ALIASES.get(name, name)
    if name in NAMED:
        return NAMED[name]
    if (len(name) == 3 and name.startswith("C-")) or (len(name) == 2 and name.startswith("^")):
        ch = name[-1].lower()
        if "a" <= ch <= "z":
            return chr(ord(ch) - ord("a") + 1)
        if ch in "[\\]^_":
            return chr(ord(ch) - 64)
        if ch in "@ ":
            return "\x00"
    if len(name) == 3 and name[:2] == "M-":
        return "\x1b" + name[2]
    return name  # not a key name: tmux types it as text


def keys_bytes(args: list[str], literal: bool = False) -> str:
    return "".join(args) if literal else "".join(key_bytes(a) for a in args)
