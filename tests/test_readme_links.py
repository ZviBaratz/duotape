"""The README's Markdown links, which PyPI shows as the project page, so none may be relative.

``test_readme_assets.py`` holds the README's HTML links. This test holds the Markdown ones, outside code blocks, where
a ``](`` is sample text and not a link. It reads only the README, which the sdist ships.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent
README = REPO_DIR / "README.md"
ABSOLUTE_URL_PREFIX = "https://"
# CommonMark lets a fence be indented by up to three spaces, as in a list item.
FENCED_CODE_BLOCK = re.compile(r"^ {0,3}(?P<fence>```|~~~).*?^ {0,3}(?P=fence)[ \t]*$", re.DOTALL | re.MULTILINE)
MARKDOWN_LINK_TARGET = re.compile(r"\]\(([^)]+)\)")


def markdown_link_targets_outside_code_blocks(text: str) -> list[str]:
    """Return the target of every Markdown link in the text, leaving out fenced code blocks.

    Parameters
    ----------
    text : str
        Markdown source.

    Returns
    -------
    list of str
        The text between the parentheses of each ``[label](target)``, in order.
    """
    return MARKDOWN_LINK_TARGET.findall(FENCED_CODE_BLOCK.sub("", text))


def test_every_readme_markdown_link_is_absolute() -> None:
    targets = markdown_link_targets_outside_code_blocks(README.read_text(encoding="utf-8"))
    relative_targets = [target for target in targets if not target.startswith(ABSOLUTE_URL_PREFIX)]
    assert targets, "the README has Markdown links, so the pattern must find them"
    assert not relative_targets, f"these README links break on PyPI, which shows the README: {relative_targets}"


def test_links_inside_code_blocks_are_not_counted() -> None:
    text = "[a](https://example.org)\n```sh\n[b](relative)\n```\n"
    assert markdown_link_targets_outside_code_blocks(text) == ["https://example.org"]


def test_links_inside_indented_and_tilde_fences_are_not_counted() -> None:
    indented_fence = "[a](https://example.org)\n   ```sh\n   [b](relative)\n   ```\n"
    tilde_fence = "[a](https://example.org)\n~~~sh\n[c](relative)\n~~~\n"
    assert markdown_link_targets_outside_code_blocks(indented_fence) == ["https://example.org"]
    assert markdown_link_targets_outside_code_blocks(tilde_fence) == ["https://example.org"]
