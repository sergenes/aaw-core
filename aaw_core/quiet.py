"""Shell commands that only read: the ones a session may run with no extra card while it
answers a message the user did not review (host/peers.py, hooks/on_pre_tool.py).

The list is the user's (`aaw peers --quiet "ls, cat, git status"`, or the app's Settings)
and starts as ``DEFAULT``. An entry is the first words of a command: "ls" lets `ls -la src`
through, "git status" lets `git status --short` through and nothing else of git.

A line is let through only when the whole of it is understood: plain commands, each on
the list, joined by `|`, `&&`, `||` or `;`. Anything else on the line means "ask": a
redirection, a variable or command substitution, a background `&`, a subshell, an
assignment in front of a command, a program named by its path. Some programs on the
list can write or run things with the right argument (`find -delete`, `sort -o`, `rg
--pre`); those arguments mean "ask" too, whatever the list says. When in doubt the
answer is no, and the user gets the card they would have got before.
"""

from __future__ import annotations

import re
import shlex

# What a person types to look around. Nothing here writes, deletes, runs another
# program or reaches the network when called with arguments that pass `_refused`.
DEFAULT: tuple[str, ...] = (
    "ls", "cat", "head", "tail", "wc", "grep", "rg", "find", "sed -n",
    "pwd", "cd", "echo", "stat", "file", "du", "df", "which", "date", "tree", "diff",
    "sort", "uniq", "cut", "tr", "basename", "dirname", "realpath",
    "git status", "git log", "git diff", "git show", "git blame", "git ls-files", "git rev-parse", "git grep",
)

JOINS = ("|", "&&", "||", ";")

# Thrown away before the line is read: where errors go changes nothing on the computer.
_QUIET_ERRORS = re.compile(r"\s2>\s?(/dev/null|&1)(?=\s|$|[|;&])")

# One or more "from,to p" steps: all a `sed -n` may be asked to do here. sed's own
# language can write files (w) and run commands (e), and reading it whole is not worth it.
_SED_PRINT = re.compile(r"^\d+(,\d+)?p(;\d+(,\d+)?p)*$")


def parse(text: str | None) -> tuple[str, ...]:
    """The user's list from a comma separated line. "default" is ``DEFAULT``; "none" or
    an empty line is no command at all, which asks before every command as before 0.1.42."""
    if text is None:
        return DEFAULT
    wanted = text.strip()
    if wanted.lower() == "default":
        return DEFAULT
    if wanted.lower() == "none":
        return ()
    seen: list[str] = []
    for part in wanted.split(","):
        entry = " ".join(part.split())
        if entry and entry not in seen:
            seen.append(entry)
    return tuple(seen)


def from_config(value) -> tuple[str, ...]:
    """What config.json holds: nothing (the default), a list, or a comma separated line."""
    if value is None:
        return DEFAULT
    if isinstance(value, str):
        return parse(value)
    if isinstance(value, (list, tuple)):
        return parse(",".join(str(v) for v in value)) if value else ()
    return DEFAULT


def _refused(words: list[str]) -> bool:
    """An argument that makes a reading program write, delete or run something."""
    program, args = words[0], words[1:]
    if program == "find":
        return any(a in ("-delete", "-exec", "-execdir", "-ok", "-okdir", "-fls") or a.startswith("-fprint") for a in args)
    if program == "sed":
        scripts = [a for a in args if not a.startswith("-")]
        flags = [a for a in args if a.startswith("-")]
        # One script and the files it reads; the script is the first plain argument.
        return any(f not in ("-n", "-E", "-r") for f in flags) or not scripts or not _SED_PRINT.match(scripts[0])
    if program == "sort":
        return any(a.startswith(("--output", "--compress-program")) or (a.startswith("-") and not a.startswith("--") and "o" in a[1:])
                   for a in args)
    if program == "uniq":
        return len([a for a in args if not a.startswith("-")]) > 1  # a second name is the file it writes
    if program == "rg":
        return any(a.startswith(("--pre", "--hostname-bin")) for a in args)
    if program == "file":
        return any(a in ("-C", "--compile") for a in args)
    if program == "tree":
        return any(a == "-o" or a.startswith("--output") for a in args)
    if program == "git":
        # `git grep -O<pager>` opens the files it finds in a program of the caller's choice.
        return any(a.startswith(("--output", "--ext-diff", "--textconv", "--exec", "--upload-pack", "--open-files-in-pager", "-O"))
                   for a in args)
    if program == "date":
        return any(a in ("-s", "--set") or a.startswith("--set=") for a in args) or len([a for a in args if not a.startswith(("-", "+"))]) > 0
    return False


def _commands(line: str) -> list[list[str]] | None:
    """The plain commands of a line, or None when the line holds anything else."""
    if not line.strip() or any(c in line for c in "$`\n\r"):
        return None
    line = _QUIET_ERRORS.sub(" ", " " + line)
    try:
        lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return None
    commands: list[list[str]] = [[]]
    for token in tokens:
        if token in JOINS:
            if not commands[-1]:
                return None
            commands.append([])
        elif token and all(c in "();<>|&" for c in token):
            return None  # a redirection, a subshell, a background job
        else:
            commands[-1].append(token)
    return commands if commands[-1] else None


def reads_only(line: str, allowed: tuple[str, ...] = DEFAULT) -> bool:
    """Whether every command of a shell line is on the list and asked to read only."""
    if not allowed:
        return False
    entries = [e.split() for e in allowed if e.strip()]
    commands = _commands(line)
    if commands is None:
        return False
    for words in commands:
        program = words[0]
        # By its name only: "./ls" and "/tmp/ls" are whatever somebody put there, and
        # "A=1 ls" changes what the program sees.
        if "/" in program or "=" in program:
            return False
        if not any(words[:len(entry)] == entry for entry in entries):
            return False
        if _refused(words):
            return False
    return True
