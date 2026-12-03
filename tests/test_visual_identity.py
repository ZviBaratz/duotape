"""duotape's look: the six icons keep to the palette, and red means only "the room is being recorded".

The drawings checked are the packaged icons and the README's assets in ``docs/assets``, which may not exist yet.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ElementTree
from pathlib import Path

from duotape.package_data import (
    ICON_IDLE,
    ICON_NAMES,
    ICON_RECORDING,
    ICON_RECORDING_WARNING,
    ICON_WARNING,
    ICON_WORKING,
    ICONS_DIR,
    icon_file,
)

REPO_DIR = Path(__file__).resolve().parent.parent
DOCS_ASSETS_DIR = REPO_DIR / "docs" / "assets"
ASSET_FOLDERS = (ICONS_DIR, DOCS_ASSETS_DIR)

# The palette's tokens.
INK = "#1c1f26"
PAPER = "#f2ede4"
SLATE = "#7b8597"
RECORDING_RED = "#e01b24"
WARNING_YELLOW = "#f6d32d"
PALETTE = {INK, PAPER, SLATE, RECORDING_RED, WARNING_YELLOW}
NO_PAINT = "none"

# The panels a tray icon must show on: GNOME's black bar and KDE Breeze's light panel.
DARK_PANEL = "#000000"
BREEZE_LIGHT_PANEL = "#eff0f1"
# WCAG 2: non-text graphics need 3:1 against what is next to them (success criterion 1.4.11).
MINIMUM_NON_TEXT_CONTRAST = 3
# WCAG 2's relative luminance: sRGB channels made linear, weighted, and offset for flare when compared.
SRGB_CHANNEL_MAX = 255
SRGB_LINEAR_LIMIT = 0.04045
SRGB_LINEAR_SLOPE = 12.92
SRGB_GAMMA = 2.4
SRGB_GAMMA_OFFSET = 0.055
LUMINANCE_WEIGHTS = (0.2126, 0.7152, 0.0722)
CONTRAST_FLARE = 0.05

# A copy of a recording icon inside another drawing, such as the README's illustration: its red is allowed.
EMBEDDED_RECORDING_ICON = re.compile(r'<symbol id="(?P<icon_name>duotape-recording[^"]*)".*?</symbol>', re.DOTALL)
PATH_DATA = re.compile(r'<path\b[^>]*?\sd="([^"]*)"')
HEX_COLOUR = re.compile(r"#[0-9a-f]{6}\b|#[0-9a-f]{3}\b")
PAINT_ATTRIBUTE = re.compile(r'\b(?:fill|stroke)="([^"]*)"')
# A mask's white and black say how much shows through; they are never a colour anyone sees.
MASK_ELEMENT = re.compile(r"<mask\b.*?</mask>", re.DOTALL)
SYMBOLIC_SUFFIX = "-symbolic"
SVG_NAMESPACE = "{http://www.w3.org/2000/svg}"
# The half-discs are the only paths drawn with an arc; the badge, its cut and the tile have none.
ARC_COMMAND = re.compile(r"[Aa]")
HALVES_PER_ICON = 2
WARNING_BADGE_ICON_NAMES = {ICON_RECORDING_WARNING, ICON_WARNING}
STATE_ICON_NAMES = (ICON_RECORDING, ICON_RECORDING_WARNING, ICON_WORKING, ICON_IDLE, ICON_WARNING)
# The idle icon is the hollow halves duotape drew before it had a separate idle state (then "saving").
IDLE_HALVES_PATH_DATA = (
    "M7.25 2.75A5.25 5.25 0 0 0 7.25 13.25Z",
    "M8.75 2.75A5.25 5.25 0 0 1 8.75 13.25Z",
)
WORKING_BADGE_DOT_COUNT = 3
WORKING_BADGE_CUT_ID = "duotape-working-badge-cut"


def drawings() -> list[Path]:
    """Return every SVG in the asset folders, sorted by folder then name."""
    found: list[Path] = []
    for folder in ASSET_FOLDERS:
        found.extend(sorted(folder.glob("*.svg")))
    return found


def path_data(svg_text: str) -> list[str]:
    """Return the ``d`` attribute of every path in the SVG text."""
    return PATH_DATA.findall(svg_text)


def svg_elements(drawing: Path) -> list[ElementTree.Element]:
    """Return every element of the SVG file, parsed."""
    return list(ElementTree.parse(drawing).getroot().iter())


def halves(icon_name: str) -> list[ElementTree.Element]:
    """Return the shipped icon's half-disc paths: the ones drawn with an arc."""
    paths = ElementTree.parse(icon_file(icon_name)).getroot().iter(f"{SVG_NAMESPACE}path")
    return [path for path in paths if ARC_COMMAND.search(path.get("d", ""))]


def relative_luminance(colour: str) -> float:
    """Return the WCAG relative luminance of a ``#rrggbb`` colour."""
    channels = [int(colour[start : start + 2], 16) / SRGB_CHANNEL_MAX for start in (1, 3, 5)]
    linear_channels = [
        channel / SRGB_LINEAR_SLOPE
        if channel <= SRGB_LINEAR_LIMIT
        else ((channel + SRGB_GAMMA_OFFSET) / (1 + SRGB_GAMMA_OFFSET)) ** SRGB_GAMMA
        for channel in channels
    ]
    return sum(weight * channel for weight, channel in zip(LUMINANCE_WEIGHTS, linear_channels, strict=True))


def contrast(colour: str, background: str) -> float:
    """Return the WCAG contrast ratio of a ``#rrggbb`` colour on a background."""
    darker, lighter = sorted((relative_luminance(colour), relative_luminance(background)))
    return (lighter + CONTRAST_FLARE) / (darker + CONTRAST_FLARE)


def test_red_means_recording_only() -> None:
    for drawing in drawings():
        if not drawing.name.startswith(ICON_RECORDING):
            remainder = EMBEDDED_RECORDING_ICON.sub("", drawing.read_text(encoding="utf-8").lower())
            assert RECORDING_RED not in remainder, drawing.name


def test_an_embedded_recording_icon_is_the_shipped_one() -> None:
    for drawing in drawings():
        for embedded_icon in EMBEDDED_RECORDING_ICON.finditer(drawing.read_text(encoding="utf-8")):
            shipped_icon = icon_file(embedded_icon.group("icon_name"))
            assert shipped_icon.is_file(), f"{drawing.name} embeds {shipped_icon.name}, which is not shipped"
            shipped_path_data = path_data(shipped_icon.read_text(encoding="utf-8"))
            assert path_data(embedded_icon.group()) == shipped_path_data, drawing.name


def test_icons_use_only_the_palette() -> None:
    for icon in sorted(ICONS_DIR.glob("*.svg")):
        painted_text = MASK_ELEMENT.sub("", icon.read_text(encoding="utf-8").lower())
        assert set(HEX_COLOUR.findall(painted_text)) <= PALETTE, icon.name
        assert set(PAINT_ATTRIBUTE.findall(painted_text)) <= PALETTE | {NO_PAINT}, icon.name


def test_every_packaged_icon_is_named_and_every_name_is_packaged() -> None:
    assert {path.stem for path in ICONS_DIR.glob("*.svg")} == set(ICON_NAMES)


def test_no_icon_name_is_symbolic() -> None:
    # Desktops recolour a symbolic icon to the panel's text colour, which would lose the red.
    assert [name for name in ICON_NAMES if name.endswith(SYMBOLIC_SUFFIX)] == []


def test_state_colours_pass_three_to_one_on_dark_and_light_panels() -> None:
    for colour in (SLATE, RECORDING_RED):
        assert contrast(colour, DARK_PANEL) >= MINIMUM_NON_TEXT_CONTRAST, colour
        assert contrast(colour, BREEZE_LIGHT_PANEL) >= MINIMUM_NON_TEXT_CONTRAST, colour


def test_every_warning_badge_has_an_ink_outline() -> None:
    # Yellow is 1.3:1 on a light panel, so the ink outline is what carries the badge there.
    drawings_with_yellow: set[str] = set()
    for drawing in drawings():
        for element in svg_elements(drawing):
            if any(WARNING_YELLOW in value.lower() for value in element.attrib.values()):
                drawings_with_yellow.add(drawing.stem)
                assert (element.get("fill"), element.get("stroke")) == (WARNING_YELLOW, INK), drawing.name
    # Both warning badges have it, and no other icon is yellow.
    assert drawings_with_yellow & set(ICON_NAMES) == WARNING_BADGE_ICON_NAMES


def test_recording_states_are_filled_and_the_others_hollow() -> None:
    for icon_name in STATE_ICON_NAMES:
        icon_halves = halves(icon_name)
        assert len(icon_halves) == HALVES_PER_ICON, icon_name
        for half in icon_halves:
            if icon_name.startswith(ICON_RECORDING):
                assert half.get("fill") == RECORDING_RED, icon_name
            else:
                assert (half.get("fill"), half.get("stroke")) == (NO_PAINT, SLATE), icon_name


def test_idle_is_the_plain_hollow_halves() -> None:
    idle_halves = halves(ICON_IDLE)
    assert tuple(half.get("d") for half in idle_halves) == IDLE_HALVES_PATH_DATA
    assert all((half.get("fill"), half.get("stroke")) == (NO_PAINT, SLATE) for half in idle_halves)
    # Nothing but the halves: no badge, no mask.
    assert [element.tag for element in svg_elements(icon_file(ICON_IDLE))] == [
        f"{SVG_NAMESPACE}svg",
        f"{SVG_NAMESPACE}path",
        f"{SVG_NAMESPACE}path",
    ]


def test_working_is_the_hollow_halves_with_a_slate_badge() -> None:
    root = ElementTree.parse(icon_file(ICON_WORKING)).getroot()
    working_halves = halves(ICON_WORKING)
    assert tuple(half.get("d") for half in working_halves) == IDLE_HALVES_PATH_DATA
    assert all((half.get("fill"), half.get("stroke")) == (NO_PAINT, SLATE) for half in working_halves)
    # The halves are cut back where the badge sits, so the badge reads as a separate shape.
    cut_group = root.find(f"{SVG_NAMESPACE}g")
    assert cut_group is not None
    assert cut_group.get("mask") == f"url(#{WORKING_BADGE_CUT_ID})"
    assert root.find(f".//{SVG_NAMESPACE}mask[@id='{WORKING_BADGE_CUT_ID}']") is not None
    badges = [rect for rect in root.findall(f"{SVG_NAMESPACE}rect") if rect.get("fill") == SLATE]
    assert len(badges) == 1
    assert badges[0].get("rx") is not None
    dots = root.findall(f"{SVG_NAMESPACE}circle")
    assert len(dots) == WORKING_BADGE_DOT_COUNT
    assert {dot.get("fill") for dot in dots} == {PAPER}


def test_idle_and_working_differ_in_shape() -> None:
    idle_tags = {element.tag for element in svg_elements(icon_file(ICON_IDLE))}
    working_tags = {element.tag for element in svg_elements(icon_file(ICON_WORKING))}
    assert idle_tags < working_tags
    assert {f"{SVG_NAMESPACE}rect", f"{SVG_NAMESPACE}circle"} <= working_tags - idle_tags


def test_the_working_badge_dots_pass_three_to_one() -> None:
    # The paper dots sit on the slate badge, which neither panel touches.
    assert contrast(PAPER, SLATE) >= MINIMUM_NON_TEXT_CONTRAST
