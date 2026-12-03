"""Read the ``Exec`` key of a desktop entry's main group: its string escapes, then its double quotes and spaces.

Not handled, because nothing here needs them: the ``%`` field codes, and the keys of other groups.
"""

from __future__ import annotations

MAIN_GROUP_HEADER = "[Desktop Entry]"
EXEC_KEY = "Exec"
EXEC_QUOTE = '"'
EXEC_ESCAPE = "\\"
EXEC_WHITESPACE = " \t"
# The escapes a desktop entry's string value may hold, each as the character it stands for.
STRING_ESCAPES = {"s": " ", "n": "\n", "t": "\t", "r": "\r", "\\": "\\"}


def main_exec_value(entry_text: str) -> str | None:
    """Return the ``Exec`` value of the ``[Desktop Entry]`` group, its string escapes undone; None when it has none.

    Parameters
    ----------
    entry_text
        The text of a desktop entry. The ``Exec`` of an action group (``[Desktop Action …]``) is not the entry's own.
        Whitespace around the ``=`` is allowed.
    """
    is_in_main_group = False
    for line in entry_text.splitlines():
        stripped = line.strip()
        if stripped.startswith("["):
            is_in_main_group = stripped == MAIN_GROUP_HEADER
            continue
        key, separator, value = stripped.partition("=")
        if is_in_main_group and separator and key.strip() == EXEC_KEY:
            return _unescape_string_value(value.strip())
    return None


def _unescape_string_value(value: str) -> str:
    r"""Undo the Desktop Entry Specification's escapes for a string value: ``\s \n \t \r`` and ``\\``."""
    characters = iter(value)
    unescaped: list[str] = []
    for character in characters:
        if character != EXEC_ESCAPE:
            unescaped.append(character)
            continue
        escaped = next(characters, "")
        unescaped.append(STRING_ESCAPES.get(escaped, EXEC_ESCAPE + escaped))
    return "".join(unescaped)


def split_exec_arguments(exec_value: str) -> list[str] | None:
    """Split an ``Exec`` value into its arguments, unquoting them; None when a quote is never closed.

    Parameters
    ----------
    exec_value
        The text after ``Exec=``. An argument in double quotes may hold spaces, and a backslash inside the quotes
        escapes the character after it.
    """
    arguments: list[str] = []
    current: list[str] = []
    has_argument = False
    is_quoted = False
    characters = iter(exec_value)
    for character in characters:
        if is_quoted and character == EXEC_ESCAPE:
            current.append(next(characters, EXEC_ESCAPE))
        elif character == EXEC_QUOTE:
            is_quoted = not is_quoted
            has_argument = True
        elif character in EXEC_WHITESPACE and not is_quoted:
            if has_argument:
                arguments.append("".join(current))
                current, has_argument = [], False
        else:
            current.append(character)
            has_argument = True
    if is_quoted:
        return None
    if has_argument:
        arguments.append("".join(current))
    return arguments


def main_exec_argv(entry_text: str) -> list[str] | None:
    """Return the arguments of the entry's main ``Exec``; None when it has none, is empty or cannot be split."""
    exec_value = main_exec_value(entry_text)
    arguments = split_exec_arguments(exec_value) if exec_value is not None else None
    return arguments or None
