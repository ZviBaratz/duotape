"""The README's top: a logo that follows the reader's theme, absolute links, shipped assets and a real transcript.

PyPI shows the same README, so every link and image in its HTML is an absolute URL. The test reads only the README and
``docs/assets/``, which the sdist ships, so it holds when the suite runs from the sdist (as the AUR package's does).
"""

from __future__ import annotations

import re
from pathlib import Path

from duotape.transcript_text import Segment, render_transcript

REPO_DIR = Path(__file__).resolve().parent.parent
README = REPO_DIR / "README.md"
DOCS_ASSETS_DIR = REPO_DIR / "docs" / "assets"
ASSET_URL_PREFIX = "https://raw.githubusercontent.com/ZviBaratz/duotape/main/docs/assets/"
ABSOLUTE_URL_PREFIX = "https://"

# The URL attributes in the README's HTML. A srcset may list several candidates, each a URL and a descriptor.
HTML_URL_ATTRIBUTE = re.compile(r"""\b(?P<name>href|src|srcset)=(?P<quote>["'])(?P<value>.*?)(?P=quote)""")
SRCSET_CANDIDATE_SEPARATOR = ","
# The top's logo (a source and an img), four badges (a link and an image each) and the illustration.
TOP_BLOCK_URL_COUNT = 11
ASSET_URL = re.compile(re.escape(ASSET_URL_PREFIX) + r"(?P<file_name>[^\"'\s)]+)")
ASSETS_THE_TOP_NAMES = {"logo-light.svg", "logo-dark.svg", "how-it-works.svg"}

# A turn as duotape writes it (transcript_text.render_transcript), quoted: "> [mm:ss] **Speaker:** text".
TRANSCRIPT_SAMPLE_LINE = re.compile(
    r"^> \[(?P<minutes>\d\d):(?P<seconds>\d\d)\] \*\*(?P<speaker>Me|Them):\*\* (?P<text>.+)$"
)
TRANSCRIPT_SAMPLE_LINE_COUNT = 4
QUOTE_PREFIX = "> "
SECONDS_PER_MINUTE = 60
MY_LABEL, THEIR_LABEL = "Me", "Them"


def readme_text() -> str:
    """Return the README's text."""
    return README.read_text(encoding="utf-8")


def html_urls(text: str) -> list[str]:
    """Return every URL in the HTML attributes of ``text``, one per srcset candidate."""
    urls: list[str] = []
    for attribute in HTML_URL_ATTRIBUTE.finditer(text):
        if attribute.group("name") == "srcset":
            candidates = attribute.group("value").split(SRCSET_CANDIDATE_SEPARATOR)
            urls.extend(candidate.split()[0] for candidate in candidates if candidate.strip())
        else:
            urls.append(attribute.group("value"))
    return urls


def transcript_sample_lines() -> list[re.Match[str]]:
    """Return a match for each line of the README's transcript sample."""
    return [match for line in readme_text().splitlines() if (match := TRANSCRIPT_SAMPLE_LINE.match(line))]


def test_the_logo_follows_the_reader_s_theme() -> None:
    readme = readme_text()
    assert f'<source media="(prefers-color-scheme: dark)" srcset="{ASSET_URL_PREFIX}logo-dark.svg">' in readme
    # The plain <img> is the light form: PyPI's page is light, and its renderer may drop <picture>.
    assert f'src="{ASSET_URL_PREFIX}logo-light.svg"' in readme


def test_every_html_link_and_image_in_the_readme_is_absolute() -> None:
    urls = html_urls(readme_text())
    assert len(urls) >= TOP_BLOCK_URL_COUNT
    relative_urls = [url for url in urls if not url.startswith(ABSOLUTE_URL_PREFIX)]
    assert relative_urls == []


def test_every_asset_the_readme_names_exists() -> None:
    named_file_names = {match.group("file_name") for match in ASSET_URL.finditer(readme_text())}
    assert named_file_names >= ASSETS_THE_TOP_NAMES
    missing_file_names = sorted(name for name in named_file_names if not (DOCS_ASSETS_DIR / name).is_file())
    assert missing_file_names == []


def test_the_transcript_sample_is_in_the_real_format() -> None:
    assert len(transcript_sample_lines()) == TRANSCRIPT_SAMPLE_LINE_COUNT


def test_the_transcript_sample_is_what_duotape_writes() -> None:
    # Each quoted line, read back into a turn, is the line render_transcript writes for that turn.
    sample_lines = transcript_sample_lines()
    assert sample_lines
    for sample_line in sample_lines:
        start_s = int(sample_line.group("minutes")) * SECONDS_PER_MINUTE + int(sample_line.group("seconds"))
        turn = Segment(start_s, start_s, sample_line.group("speaker"), sample_line.group("text"))
        transcript = render_transcript(Path("/r/x.mka"), "en", "model.bin", [turn], MY_LABEL, THEIR_LABEL)
        written_line = sample_line.group().removeprefix(QUOTE_PREFIX)
        assert written_line in transcript.splitlines()
