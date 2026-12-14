"""Everything a user reads says "you" and "the other side", never "far side" or "call audio"."""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

import pytest

REPOSITORY_ROOT = Path(__file__).resolve().parent.parent
SOURCE_DIRECTORY = REPOSITORY_ROOT / "src" / "duotape"
BANNED_PHRASES = ("far side", "call audio")
DOCUMENTS_USERS_READ = (
    REPOSITORY_ROOT / "README.md",
    REPOSITORY_ROOT / "CHANGELOG.md",
    SOURCE_DIRECTORY / "data" / "duotape.desktop.in",
)
DOCSTRING_OWNERS = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)


def docstring_nodes(tree: ast.AST) -> set[int]:
    """Return the ``id`` of every string node that is a module, class or function docstring."""
    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(node, DOCSTRING_OWNERS) and ast.get_docstring(node, clean=False) is not None:
            first_statement = node.body[0]
            assert isinstance(first_statement, ast.Expr)  # a docstring is the body's first expression statement
            docstrings.add(id(first_statement.value))
    return docstrings


def string_constants_outside_docstrings(path: Path) -> Iterator[tuple[int, str]]:
    """Yield the line and text of each str constant in a module that is not a docstring (f-string parts included)."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    docstrings = docstring_nodes(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
            yield node.lineno, node.value


def banned_phrase_in(text: str) -> str | None:
    """Return the first banned phrase that ``text`` contains, ignoring case, or None when it has none.

    Parameters
    ----------
    text
        A string constant or a line of a document.

    Returns
    -------
    str | None
        The banned phrase found, or None.
    """
    lowered = text.lower()
    return next((phrase for phrase in BANNED_PHRASES if phrase in lowered), None)


def test_no_user_facing_string_says_far_side() -> None:
    offences = [
        f"{path.relative_to(REPOSITORY_ROOT)}:{line}: {text!r}"
        for path in sorted(SOURCE_DIRECTORY.rglob("*.py"))
        for line, text in string_constants_outside_docstrings(path)
        if banned_phrase_in(text)
    ]
    assert offences == []


@pytest.mark.parametrize("document", DOCUMENTS_USERS_READ, ids=lambda document: document.name)
def test_the_readme_changelog_and_launcher_say_the_other_side(document: Path) -> None:
    offences = [
        f"{document.name}:{number}: {line}"
        for number, line in enumerate(document.read_text(encoding="utf-8").splitlines(), start=1)
        if banned_phrase_in(line)
    ]
    assert offences == []
