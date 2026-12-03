"""The launcher's desktop entry, rendered from its template with one "start recording" action per language.

The template (``data/duotape.desktop.in``) has five placeholders: ``@LAUNCHER@`` for the program the entry runs;
``@AUDIO_ONLY_ACTION_ID@`` and ``@LANGUAGE_ACTION_IDS@`` inside its ``Actions=`` list; and two lines of their own,
``@AUDIO_ONLY_ACTION@`` and ``@LANGUAGE_ACTIONS@``, where the audio-only action's group and the language actions'
groups go. The languages come from ``[launcher] languages`` in the config. Every start action runs
``start --from-launcher``, so that a start from the launcher can leave duotape in the tray.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from pathlib import Path

from duotape.config import is_language_code

LAUNCHER_PLACEHOLDER = "@LAUNCHER@"
LANGUAGE_ACTION_IDS_PLACEHOLDER = "@LANGUAGE_ACTION_IDS@"
AUDIO_ONLY_ACTION_ID_PLACEHOLDER = "@AUDIO_ONLY_ACTION_ID@"
AUDIO_ONLY_ACTION_PLACEHOLDER_LINE = "@AUDIO_ONLY_ACTION@\n"
AUDIO_ONLY_ACTION_ID = "audio-only"
AUDIO_ONLY_ACTION_GROUP = (
    f"[Desktop Action {AUDIO_ONLY_ACTION_ID}]\n"
    "Name=Start recording (audio only)\n"
    f"Exec={LAUNCHER_PLACEHOLDER} start --from-launcher --audio-only\n"
    "\n"
)
LANGUAGE_ACTIONS_PLACEHOLDER_LINE = "@LANGUAGE_ACTIONS@\n"
PLACEHOLDER_PATTERN = re.compile(r"@[A-Z_]+@")
# The Desktop Entry Specification's reserved characters: an Exec argument holding one must be quoted.
EXEC_RESERVED_CHARACTERS = frozenset(" \t\n\"'\\><~|&;$*?#()`")
# Inside a quoted Exec argument, each of these is escaped with a backslash.
EXEC_QUOTED_ESCAPED_CHARACTERS = frozenset('"`$\\')
# A desktop entry is line-based, so a launcher path holding one of these cannot be written into it.
LINE_BREAK_CHARACTERS = frozenset("\n\r")


class DesktopEntryError(ValueError):
    """Raised when the entry cannot be rendered: a language that is not a code, a duplicate, or a stray placeholder."""


def language_action_id(language: str) -> str:
    """Return the desktop action identifier of a language's "start recording" action, e.g. ``start-de``."""
    return f"start-{language}"


def quote_exec_argument(argument: str) -> str:
    r"""Write one ``Exec`` argument as the Desktop Entry Specification requires.

    A ``%`` becomes ``%%``, because a lone one starts a field code. An argument holding a reserved character goes in
    double quotes, with ``"``, a backtick, ``$`` and ``\`` escaped by a backslash. Every backslash is then doubled,
    because the whole value is also read as an escaped string before the quoting is parsed.

    Parameters
    ----------
    argument
        The argument as the program should receive it.

    Returns
    -------
    str
        The argument as it is written in the ``Exec`` key.
    """
    without_field_codes = argument.replace("%", "%%")
    if not EXEC_RESERVED_CHARACTERS.intersection(without_field_codes):
        return without_field_codes
    quoted_body = "".join(
        f"\\{character}" if character in EXEC_QUOTED_ESCAPED_CHARACTERS else character
        for character in without_field_codes
    )
    string_escaped_body = quoted_body.replace("\\", "\\\\")
    return f'"{string_escaped_body}"'


def _check_languages(languages: Sequence[str]) -> None:
    seen_languages: set[str] = set()
    for language in languages:
        if not is_language_code(language):
            raise DesktopEntryError(f"{language!r} is not a language code such as en or de")
        if language in seen_languages:
            raise DesktopEntryError(f"language {language!r} is listed twice")
        seen_languages.add(language)


def _language_action_group(language: str) -> str:
    return (
        f"[Desktop Action {language_action_id(language)}]\n"
        f"Name=Start recording (language: {language})\n"
        f"Exec={LAUNCHER_PLACEHOLDER} start --from-launcher --language {language}\n"
        "\n"
    )


def render_desktop_entry(
    template_text: str, launcher: Path, languages: Sequence[str], *, has_audio_only_action: bool = True
) -> str:
    """Render the launcher's desktop entry.

    Parameters
    ----------
    template_text
        The text of ``duotape.desktop.in``.
    launcher
        The program every action runs.
    languages
        The languages that get a "start recording" action, in menu order.
    has_audio_only_action
        Whether the entry has a "Start recording (audio only)" action. It has no use when the configured mode is
        already audio only.

    Returns
    -------
    str
        The desktop entry, ready to be written as ``duotape.desktop``.

    Raises
    ------
    DesktopEntryError
        If a language is not a language code or is listed twice, the launcher path holds a line break, or the
        template holds an unknown placeholder.
    """
    _check_languages(languages)
    if LINE_BREAK_CHARACTERS.intersection(str(launcher)):
        raise DesktopEntryError(f"the launcher path {str(launcher)!r} holds a line break")
    action_ids = "".join(f"{language_action_id(language)};" for language in languages)
    action_groups = "".join(_language_action_group(language) for language in languages)
    audio_only_action_id = f"{AUDIO_ONLY_ACTION_ID};" if has_audio_only_action else ""
    audio_only_action_group = AUDIO_ONLY_ACTION_GROUP if has_audio_only_action else ""
    entry = template_text.replace(AUDIO_ONLY_ACTION_PLACEHOLDER_LINE, audio_only_action_group)
    entry = entry.replace(AUDIO_ONLY_ACTION_ID_PLACEHOLDER, audio_only_action_id)
    entry = entry.replace(LANGUAGE_ACTIONS_PLACEHOLDER_LINE, action_groups)
    entry = entry.replace(LANGUAGE_ACTION_IDS_PLACEHOLDER, action_ids)
    # The template's last action group leaves a trailing blank line; the entry ends on a single newline instead.
    entry = entry.rstrip("\n") + "\n"
    # Checked before the launcher goes in, so that a path which happens to contain "@X@" is not mistaken for one.
    unknown_placeholders = sorted(set(PLACEHOLDER_PATTERN.findall(entry)) - {LAUNCHER_PLACEHOLDER})
    if unknown_placeholders:
        raise DesktopEntryError(f"the template has unknown placeholders: {', '.join(unknown_placeholders)}")
    return entry.replace(LAUNCHER_PLACEHOLDER, quote_exec_argument(str(launcher)))
