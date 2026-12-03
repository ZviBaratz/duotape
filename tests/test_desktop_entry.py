from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from duotape.desktop_entry import DesktopEntryError, render_desktop_entry
from duotape.package_data import DESKTOP_ENTRY_TEMPLATE

TEMPLATE_PATH = DESKTOP_ENTRY_TEMPLATE
LAUNCHER = Path("/opt/duotape/bin/duotape")


def render(languages: list[str], launcher: Path = LAUNCHER, *, has_audio_only_action: bool = True) -> str:
    return render_desktop_entry(
        TEMPLATE_PATH.read_text(encoding="utf-8"), launcher, languages, has_audio_only_action=has_audio_only_action
    )


def test_without_languages_the_entry_has_only_the_fixed_actions() -> None:
    entry = render([])
    assert "Actions=start;audio-only;" in entry.splitlines()
    assert "@" not in entry


def test_a_click_on_the_launcher_opens_the_tray() -> None:
    assert f"Exec={LAUNCHER} tray" in render([]).splitlines()


def test_start_recording_is_the_first_action() -> None:
    lines = render(["he"]).splitlines()
    actions = next(line for line in lines if line.startswith("Actions=")).removeprefix("Actions=")
    assert actions.split(";")[0] == "start"
    start_group = lines.index("[Desktop Action start]")
    assert lines[start_group + 1 : start_group + 3] == [
        "Name=Start recording",
        f"Exec={LAUNCHER} start --from-launcher",
    ]


@pytest.mark.parametrize("has_audio_only_action", [True, False])
def test_the_audio_only_action_can_be_left_out(has_audio_only_action: bool) -> None:
    lines = render(["he"], has_audio_only_action=has_audio_only_action).splitlines()
    expected_actions = "Actions=start;audio-only;start-he;" if has_audio_only_action else "Actions=start;start-he;"
    assert expected_actions in lines
    assert ("[Desktop Action audio-only]" in lines) is has_audio_only_action
    assert (f"Exec={LAUNCHER} start --from-launcher --audio-only" in lines) is has_audio_only_action
    assert not [line for line in lines if "@" in line]


def test_launcher_starts_say_they_come_from_the_launcher() -> None:
    lines = render(["he", "fr"]).splitlines()
    start_commands = [line for line in lines if line.startswith("Exec=") and " start" in line]
    assert len(start_commands) == 4
    assert all(" start --from-launcher" in command for command in start_commands)


def test_each_configured_language_gets_a_start_action_in_order() -> None:
    entry = render(["he", "fr"])
    lines = entry.splitlines()
    assert "Actions=start;audio-only;start-he;start-fr;" in lines
    he_group = lines.index("[Desktop Action start-he]")
    assert lines[he_group + 1 : he_group + 3] == [
        "Name=Start recording (language: he)",
        f"Exec={LAUNCHER} start --from-launcher --language he",
    ]
    assert lines.index("[Desktop Action start-he]") < lines.index("[Desktop Action start-fr]")


def test_a_launcher_path_with_a_space_is_quoted() -> None:
    entry = render([], launcher=Path("/home/a user/bin/duotape"))
    assert 'Exec="/home/a user/bin/duotape" tray' in entry.splitlines()


@pytest.mark.parametrize(
    ("launcher", "exec_argument"),
    [
        # Inside quotes a backslash is escaped once for the quoting and doubled again for the string value: 4 in all.
        (Path("/opt/a\\b c/duotape"), '"/opt/a\\\\\\\\b c/duotape"'),
        (Path("/opt/a$b/duotape"), '"/opt/a\\\\$b/duotape"'),
        (Path('/opt/a"b/duotape'), '"/opt/a\\\\"b/duotape"'),
        (Path("/opt/a`b/duotape"), '"/opt/a\\\\`b/duotape"'),
    ],
)
def test_reserved_characters_in_the_launcher_path_are_escaped_inside_quotes(launcher: Path, exec_argument: str) -> None:
    assert f"Exec={exec_argument} tray" in render([], launcher).splitlines()


@pytest.mark.parametrize("line_break", ["\n", "\r"])
def test_a_launcher_path_with_a_line_break_is_refused(line_break: str) -> None:
    with pytest.raises(DesktopEntryError, match="line break"):
        render([], launcher=Path(f"/opt/a{line_break}b/duotape"))


def test_a_launcher_path_with_a_percent_sign_is_escaped() -> None:
    # A lone % starts a field code in Exec; a literal one is written %%.
    entry = render([], launcher=Path("/opt/100%/duotape"))
    assert "Exec=/opt/100%%/duotape tray" in entry.splitlines()


@pytest.mark.parametrize("language", ["en-US", "EN", "e n"])
def test_a_language_that_is_not_a_code_is_refused(language: str) -> None:
    with pytest.raises(DesktopEntryError, match="language code"):
        render([language])


def test_a_language_listed_twice_is_refused() -> None:
    with pytest.raises(DesktopEntryError, match="twice"):
        render(["he", "he"])


def test_a_placeholder_left_in_the_template_is_refused() -> None:
    with pytest.raises(DesktopEntryError, match="@UNKNOWN@"):
        render_desktop_entry("Exec=@LAUNCHER@ tray\nName=@UNKNOWN@\n", LAUNCHER, [])


@pytest.mark.skipif(shutil.which("desktop-file-validate") is None, reason="desktop-file-validate is not installed")
@pytest.mark.parametrize("has_audio_only_action", [True, False])
@pytest.mark.parametrize(
    ("languages", "launcher"),
    [
        ([], LAUNCHER),
        (["he", "fr"], LAUNCHER),
        (["de"], Path("/home/a user/bin/duotape")),
        ([], Path('/opt/a\\b $c "d" `e` 100%/duotape')),
    ],
)
def test_the_rendered_entry_is_valid(
    tmp_path: Path, languages: list[str], launcher: Path, has_audio_only_action: bool
) -> None:
    entry_path = tmp_path / "duotape.desktop"
    entry_path.write_text(render(languages, launcher, has_audio_only_action=has_audio_only_action), encoding="utf-8")
    validation = subprocess.run(["desktop-file-validate", str(entry_path)], capture_output=True, text=True)
    assert validation.returncode == 0, validation.stdout + validation.stderr
    assert validation.stdout.strip() == "", validation.stdout


def test_the_launcher_is_called_duotape_and_found_by_meeting_call_and_record() -> None:
    lines = render_desktop_entry(DESKTOP_ENTRY_TEMPLATE.read_text(encoding="utf-8"), LAUNCHER, []).splitlines()
    assert "Name=duotape" in lines and "GenericName=Meeting recorder" in lines
    keywords = next(line for line in lines if line.startswith("Keywords=")).removeprefix("Keywords=")
    keyword_set = set(keywords.rstrip(";").split(";"))
    assert {"record", "recorder", "meeting", "call"} <= keyword_set
    # Newer desktop-file-validate warns when a keyword repeats the Name; launchers search Name anyway.
    assert "duotape" not in keyword_set


@pytest.mark.parametrize("languages", [[], ["he"], ["he", "fr"]])
def test_the_entry_has_no_stop_action(languages: list[str]) -> None:
    lines = render(languages).splitlines()
    actions = next(line for line in lines if line.startswith("Actions=")).removeprefix("Actions=")
    action_ids = actions.split(";")[:-1]
    group_ids = [
        line.removeprefix("[Desktop Action ").removesuffix("]") for line in lines if line.startswith("[Desktop Action ")
    ]
    assert "stop" not in action_ids
    assert "[Desktop Action stop]" not in lines
    assert not [line for line in lines if line.startswith("Exec=") and line.endswith(" stop")]
    assert action_ids == group_ids


@pytest.mark.parametrize("languages", [[], ["he"]])
@pytest.mark.parametrize("has_audio_only_action", [True, False])
def test_the_entry_ends_on_its_last_line_without_a_blank_line(
    languages: list[str], has_audio_only_action: bool
) -> None:
    entry = render(languages, has_audio_only_action=has_audio_only_action)
    assert entry.endswith("\n")
    assert not entry.endswith("\n\n")
