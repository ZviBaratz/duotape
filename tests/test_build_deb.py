"""The Debian package that ``packaging/deb/build_deb.py`` builds from the wheel.

The wheel here is made from ``src/duotape`` with the metadata hatchling writes, so the package holds the real code,
entry template and icons. CI also builds one from the real wheel and installs it on Debian and Ubuntu.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import zipfile
from collections.abc import Generator, Iterator
from pathlib import Path

import pytest

from packaging_scripts import PACKAGING_DIR, load_packaging_script
from system_requirements import needs_dpkg_deb

build_deb = load_packaging_script("deb/build_deb.py", "duotape_build_deb")
SCRIPT = PACKAGING_DIR / "deb" / "build_deb.py"

REPO_DIR = Path(__file__).resolve().parent.parent
SOURCE_PACKAGE_DIR = REPO_DIR / "src" / "duotape"
VERSION = "0.1.0"
BUILD_EPOCH_S = 1795000000
PRIVATE_UMASK = 0o077
SITE_PACKAGES = "./usr/lib/python3/dist-packages"
DIST_INFO = f"{SITE_PACKAGES}/duotape-{VERSION}.dist-info"
COMMAND = "./usr/bin/duotape"
DESKTOP_ENTRY = "./usr/share/applications/duotape.desktop"
ICONS_DIR = "./usr/share/icons/hicolor/scalable/apps"
COPYRIGHT_FILE = "./usr/share/doc/duotape/copyright"
DIRECTORY_MODE = 0o755
FILE_MODE = 0o644
COMMAND_MODE = 0o755
MAINTAINER_SCRIPT_MODE = 0o755
MAINTAINER_SCRIPTS = ("./postinst", "./prerm")
# A stand-in for py3compile or py3clean that logs how it was called.
LOGGING_TOOL_TEMPLATE = '#!/bin/sh\necho "${{0##*/}} $*" >> "{log_path}"\n'
NOREPLY_MAINTAINER = "Zvi Baratz <22370149+ZviBaratz@users.noreply.github.com>"

METADATA_TEMPLATE = """Metadata-Version: 2.5
Name: duotape
Version: {version}
Summary: Start-anytime local meeting recorder for Linux: one toggle, separate speaker tracks, local transcripts
Project-URL: Homepage, https://github.com/ZviBaratz/duotape
Project-URL: Repository, https://github.com/ZviBaratz/duotape
Project-URL: Issues, https://github.com/ZviBaratz/duotape/issues
Author: Zvi Baratz
License-Expression: Apache-2.0
License-File: LICENSE
License-File: NOTICE
Requires-Python: >=3.11

# duotape
"""
WHEEL_FILE_TEXT = "Wheel-Version: 1.0\nGenerator: hatchling 1.33.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
ENTRY_POINTS_TEXT = "[console_scripts]\nduotape = duotape.cli:run_and_exit\n"


def package_source_files() -> Iterator[Path]:
    for source in sorted(SOURCE_PACKAGE_DIR.rglob("*")):
        if source.is_file() and "__pycache__" not in source.parts:
            yield source


def make_wheel(directory: Path, version: str = VERSION, extra_members: dict[str, str] | None = None) -> Path:
    """Write a wheel of ``src/duotape`` as hatchling lays it out."""
    directory.mkdir(parents=True, exist_ok=True)
    wheel_path = directory / f"duotape-{version}-py3-none-any.whl"
    dist_info = f"duotape-{version}.dist-info"
    with zipfile.ZipFile(wheel_path, "w") as wheel:
        for source in package_source_files():
            wheel.write(source, f"duotape/{source.relative_to(SOURCE_PACKAGE_DIR).as_posix()}")
        wheel.writestr(f"{dist_info}/METADATA", METADATA_TEMPLATE.format(version=version))
        wheel.writestr(f"{dist_info}/WHEEL", WHEEL_FILE_TEXT)
        wheel.writestr(f"{dist_info}/entry_points.txt", ENTRY_POINTS_TEXT)
        wheel.write(REPO_DIR / "LICENSE", f"{dist_info}/licenses/LICENSE")
        wheel.write(REPO_DIR / "NOTICE", f"{dist_info}/licenses/NOTICE")
        wheel.writestr(f"{dist_info}/RECORD", f"duotape/__init__.py,,\n{dist_info}/RECORD,,\n")
        for member_name, member_text in (extra_members or {}).items():
            wheel.writestr(member_name, member_text)
    return wheel_path


@contextlib.contextmanager
def private_umask() -> Generator[None, None, None]:
    """Build as duotape's own umask would leave things: owner-only, which the package must not keep."""
    previous_umask = os.umask(PRIVATE_UMASK)
    try:
        yield
    finally:
        os.umask(previous_umask)


def build(work_dir: Path, version: str = VERSION) -> Path:
    wheel_path = make_wheel(work_dir / "wheel", version)
    with private_umask():
        return build_deb.build_deb(wheel_path, work_dir / "out", BUILD_EPOCH_S)


def file_system_members(deb_path: Path) -> dict[str, tarfile.TarInfo]:
    archive = subprocess.run(["dpkg-deb", "--fsys-tarfile", str(deb_path)], capture_output=True, check=True)
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
        return {member.name: member for member in tar.getmembers()}


def file_system_text(deb_path: Path, member_name: str) -> str:
    archive = subprocess.run(["dpkg-deb", "--fsys-tarfile", str(deb_path)], capture_output=True, check=True)
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
        member_file = tar.extractfile(member_name)
        assert member_file is not None, member_name
        return member_file.read().decode("utf-8")


def control_field(deb_path: Path, field_name: str) -> str:
    completed = subprocess.run(
        ["dpkg-deb", "--field", str(deb_path), field_name], capture_output=True, text=True, check=True
    )
    return completed.stdout.rstrip("\n")


def control_member_text(deb_path: Path, member_name: str) -> str:
    archive = subprocess.run(["dpkg-deb", "--ctrl-tarfile", str(deb_path)], capture_output=True, check=True)
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
        member_file = tar.extractfile(member_name)
        assert member_file is not None, member_name
        return member_file.read().decode("utf-8")


def control_members(deb_path: Path) -> dict[str, tarfile.TarInfo]:
    archive = subprocess.run(["dpkg-deb", "--ctrl-tarfile", str(deb_path)], capture_output=True, check=True)
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
        return {member.name: member for member in tar.getmembers()}


def run_maintainer_script(
    deb_path: Path, work_dir: Path, script_name: str, action: str, tool_names: tuple[str, ...]
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Run a maintainer script as dpkg would, with only stand-ins for ``tool_names`` on PATH; return their log."""
    script_path = work_dir / script_name.removeprefix("./")
    script_path.write_text(control_member_text(deb_path, script_name), encoding="utf-8")
    bin_dir = work_dir / "bin"
    bin_dir.mkdir()
    log_path = work_dir / "tools.log"
    for tool_name in tool_names:
        tool_path = bin_dir / tool_name
        tool_path.write_text(LOGGING_TOOL_TEMPLATE.format(log_path=log_path), encoding="utf-8")
        tool_path.chmod(0o755)
    completed = subprocess.run(
        ["/bin/sh", str(script_path), action],
        capture_output=True,
        text=True,
        env={"PATH": str(bin_dir)},
        check=False,
        timeout=30,
    )
    logged_calls = log_path.read_text(encoding="utf-8").splitlines() if log_path.exists() else []
    return completed, logged_calls


@pytest.fixture(scope="module")
def deb_path(tmp_path_factory: pytest.TempPathFactory) -> Path:
    if shutil.which("dpkg-deb") is None:
        pytest.skip("dpkg-deb is not installed")
    return build(tmp_path_factory.mktemp("deb"))


@pytest.fixture(scope="module")
def installed_root(deb_path: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The package's files, unpacked as dpkg would install them."""
    root = tmp_path_factory.mktemp("installed")
    subprocess.run(["dpkg-deb", "--extract", str(deb_path), str(root)], check=True)
    return root


@pytest.mark.parametrize(
    ("python_version", "expected_debian_version"),
    [("0.1.0", "0.1.0-1"), ("0.2.0rc1", "0.2.0~rc1-1"), ("1.0a2", "1.0~a2-1"), ("1.0b3", "1.0~b3-1")],
)
def test_a_version_maps_to_debian(python_version: str, expected_debian_version: str) -> None:
    assert build_deb.debian_version(python_version) == expected_debian_version


@needs_dpkg_deb
def test_a_pre_release_sorts_before_its_release() -> None:
    pre_release = build_deb.debian_version("0.2.0rc1")
    release = build_deb.debian_version("0.2.0")
    comparison = subprocess.run(["dpkg", "--compare-versions", pre_release, "lt", release], check=False)
    assert comparison.returncode == 0


@pytest.mark.parametrize("python_version", ["0.1.0.dev1", "0.1.0.post1", "1!0.1.0", "0.1.0+local", "0.1.0-rc1", ""])
def test_a_version_it_cannot_map_is_refused(python_version: str) -> None:
    with pytest.raises(build_deb.DebBuildError, match="cannot map"):
        build_deb.debian_version(python_version)


def test_a_pre_release_file_name_has_no_tilde() -> None:
    # GitHub renames a release asset with a "~", and SHA256SUMS would then name a file that is not there.
    assert build_deb.deb_file_name("0.2.0~rc1-1") == "duotape_0.2.0.rc1-1_all.deb"
    assert build_deb.deb_file_name("0.1.0-1") == "duotape_0.1.0-1_all.deb"


def test_the_package_is_named_for_its_version(deb_path: Path) -> None:
    assert deb_path.name == "duotape_0.1.0-1_all.deb"


def test_the_control_fields_describe_the_package(deb_path: Path) -> None:
    assert control_field(deb_path, "Package") == "duotape"
    assert control_field(deb_path, "Version") == "0.1.0-1"
    assert control_field(deb_path, "Architecture") == "all"
    assert control_field(deb_path, "Maintainer") == NOREPLY_MAINTAINER
    assert control_field(deb_path, "Homepage") == "https://github.com/ZviBaratz/duotape"
    assert control_field(deb_path, "Section") == "sound"
    assert control_field(deb_path, "Priority") == "optional"
    assert int(control_field(deb_path, "Installed-Size")) > 0
    synopsis = control_field(deb_path, "Description").splitlines()[0]
    assert len(synopsis) < 80


def test_the_package_depends_on_what_duotape_runs(deb_path: Path) -> None:
    assert control_field(deb_path, "Depends") == (
        "python3 (>= 3.11), python3-gi, gir1.2-glib-2.0, ffmpeg (>= 7:6.0), pipewire-bin, pipewire-pulse, "
        "wireplumber, systemd (>= 254), libnotify-bin"
    )
    assert control_field(deb_path, "Recommends") == "gir1.2-notify-0.7, xdg-utils"
    assert control_field(deb_path, "Suggests") == "obs-studio (>= 30.2)"


def test_the_package_holds_every_file_of_the_wheel(deb_path: Path) -> None:
    members = file_system_members(deb_path)
    for source in package_source_files():
        relative_name = source.relative_to(SOURCE_PACKAGE_DIR).as_posix()
        assert f"{SITE_PACKAGES}/duotape/{relative_name}" in members, relative_name


def test_the_package_ships_no_bytecode(deb_path: Path) -> None:
    names = file_system_members(deb_path)
    assert [name for name in names if "__pycache__" in name or name.endswith(".pyc")] == []


def test_the_metadata_says_dpkg_owns_the_files(deb_path: Path) -> None:
    members = file_system_members(deb_path)
    assert f"{DIST_INFO}/METADATA" in members
    assert f"{DIST_INFO}/licenses/NOTICE" in members
    # Without RECORD, pip refuses to uninstall what dpkg installed, and INSTALLER says who did.
    assert f"{DIST_INFO}/RECORD" not in members
    assert file_system_text(deb_path, f"{DIST_INFO}/INSTALLER") == "debian\n"


def test_the_command_runs_the_installed_package(installed_root: Path) -> None:
    command = installed_root / COMMAND.removeprefix("./")
    assert command.read_text(encoding="utf-8").startswith("#!/usr/bin/python3\n")
    site_packages = installed_root / SITE_PACKAGES.removeprefix("./")
    environment = {**os.environ, "PYTHONPATH": str(site_packages)}
    completed = subprocess.run(
        [sys.executable, str(command), "--version"], capture_output=True, text=True, env=environment, timeout=30
    )
    assert (completed.returncode, completed.stdout) == (0, f"duotape {VERSION}\n")
    # A run as root must leave nothing in dpkg's folder that a purge would leave behind.
    assert list(site_packages.rglob("__pycache__")) == []


def test_the_launcher_entry_runs_the_installed_command(deb_path: Path) -> None:
    entry_lines = file_system_text(deb_path, DESKTOP_ENTRY).splitlines()
    assert "Exec=/usr/bin/duotape tray" in entry_lines
    assert "Actions=start;audio-only;" in entry_lines
    assert not [line for line in entry_lines if "@" in line]


@pytest.mark.skipif(shutil.which("desktop-file-validate") is None, reason="desktop-file-validate is not installed")
def test_the_launcher_entry_is_valid(installed_root: Path) -> None:
    entry_path = installed_root / DESKTOP_ENTRY.removeprefix("./")
    validation = subprocess.run(["desktop-file-validate", str(entry_path)], capture_output=True, text=True)
    assert (validation.returncode, validation.stdout) == (0, "")


def test_the_icons_are_installed_for_the_icon_theme(installed_root: Path) -> None:
    icons_dir = installed_root / ICONS_DIR.removeprefix("./")
    packaged_icons = sorted((SOURCE_PACKAGE_DIR / "data" / "icons").glob("*.svg"))
    assert sorted(path.name for path in icons_dir.iterdir()) == [path.name for path in packaged_icons]
    for packaged_icon in packaged_icons:
        assert (icons_dir / packaged_icon.name).read_bytes() == packaged_icon.read_bytes()


def test_the_copyright_file_is_machine_readable(deb_path: Path) -> None:
    copyright_lines = file_system_text(deb_path, COPYRIGHT_FILE).splitlines()
    assert copyright_lines[0] == "Format: https://www.debian.org/doc/packaging-manuals/copyright-format/1.0/"
    assert "Upstream-Name: duotape" in copyright_lines
    assert "Source: https://github.com/ZviBaratz/duotape" in copyright_lines
    assert "Files: *" in copyright_lines
    assert "Copyright: 2026 Zvi Baratz" in copyright_lines
    assert copyright_lines.count("License: Apache-2.0") == 2
    assert ' can be found in "/usr/share/common-licenses/Apache-2.0".' in copyright_lines


def test_every_file_belongs_to_root_and_is_readable_by_all(deb_path: Path) -> None:
    # Built under umask 077, as duotape runs: nothing may stay owner-only.
    for name, member in file_system_members(deb_path).items():
        assert (member.uid, member.gid, member.uname, member.gname) == (0, 0, "root", "root"), name
        mode = stat.S_IMODE(member.mode)
        if member.isdir():
            assert mode == DIRECTORY_MODE, name
        elif name == COMMAND:
            assert mode == COMMAND_MODE, name
        else:
            assert (member.isfile(), mode) == (True, FILE_MODE), name


def test_every_file_carries_the_build_time(deb_path: Path) -> None:
    assert {member.mtime for member in file_system_members(deb_path).values()} == {BUILD_EPOCH_S}


def test_the_maintainer_scripts_belong_to_root_and_run(deb_path: Path) -> None:
    members = control_members(deb_path)
    for script_name in MAINTAINER_SCRIPTS:
        member = members[script_name]
        assert (member.uid, member.gid, stat.S_IMODE(member.mode)) == (0, 0, MAINTAINER_SCRIPT_MODE), script_name


def test_configuring_the_package_byte_compiles_it(deb_path: Path, tmp_path: Path) -> None:
    completed, logged_calls = run_maintainer_script(deb_path, tmp_path, "./postinst", "configure", ("py3compile",))
    assert (completed.returncode, logged_calls) == (0, ["py3compile -p duotape"])


def test_without_py3compile_the_package_still_configures(deb_path: Path, tmp_path: Path) -> None:
    completed, logged_calls = run_maintainer_script(deb_path, tmp_path, "./postinst", "configure", ())
    assert (completed.returncode, logged_calls, completed.stderr) == (0, [], "")


@pytest.mark.parametrize("action", ["remove", "upgrade"])
def test_removing_or_upgrading_the_package_removes_its_bytecode(deb_path: Path, tmp_path: Path, action: str) -> None:
    # Bytecode that dpkg did not install would keep the package's folders from being removed.
    completed, logged_calls = run_maintainer_script(deb_path, tmp_path, "./prerm", action, ("py3clean",))
    assert (completed.returncode, logged_calls) == (0, ["py3clean -p duotape"])


def test_without_py3clean_the_package_still_removes(deb_path: Path, tmp_path: Path) -> None:
    completed, logged_calls = run_maintainer_script(deb_path, tmp_path, "./prerm", "remove", ())
    assert (completed.returncode, logged_calls, completed.stderr) == (0, [], "")


def test_the_checksums_cover_every_file(deb_path: Path, installed_root: Path) -> None:
    listed = {}
    for line in control_member_text(deb_path, "./md5sums").splitlines():
        checksum, relative_name = line.split("  ", 1)
        listed[relative_name] = checksum
    installed_files = [path for path in installed_root.rglob("*") if path.is_file()]
    assert sorted(listed) == sorted(path.relative_to(installed_root).as_posix() for path in installed_files)
    for path in installed_files:
        assert listed[path.relative_to(installed_root).as_posix()] == hashlib.md5(path.read_bytes()).hexdigest()


@needs_dpkg_deb
def test_a_rebuild_gives_the_same_bytes(tmp_path: Path) -> None:
    first_build = build(tmp_path / "first")
    second_build = build(tmp_path / "second")
    assert first_build.read_bytes() == second_build.read_bytes()


@needs_dpkg_deb
def test_a_pre_release_is_built_with_debian_s_version(tmp_path: Path) -> None:
    deb_path = build(tmp_path, version="0.2.0rc1")
    assert deb_path.name == "duotape_0.2.0.rc1-1_all.deb"
    assert control_field(deb_path, "Version") == "0.2.0~rc1-1"


@pytest.mark.parametrize(
    "unexpected_member", ["duotape-0.1.0.data/scripts/duotape", "other_package/__init__.py", "../outside.py"]
)
def test_a_wheel_with_files_outside_the_package_is_refused(tmp_path: Path, unexpected_member: str) -> None:
    wheel_path = make_wheel(tmp_path / "wheel", extra_members={unexpected_member: ""})
    with pytest.raises(build_deb.DebBuildError, match=f"unexpected {unexpected_member}"):
        build_deb.build_deb(wheel_path, tmp_path / "out", BUILD_EPOCH_S)
    assert not (tmp_path / "out").exists()


def run_script(*arguments: str, source_date_epoch: str | None) -> subprocess.CompletedProcess[str]:
    environment = {key: value for key, value in os.environ.items() if key != "SOURCE_DATE_EPOCH"}
    if source_date_epoch is not None:
        environment["SOURCE_DATE_EPOCH"] = source_date_epoch
    return subprocess.run(
        [sys.executable, "-I", str(SCRIPT), *arguments],
        capture_output=True,
        text=True,
        env=environment,
        check=False,
        timeout=60,
    )


@needs_dpkg_deb
def test_the_script_builds_into_the_output_folder(tmp_path: Path) -> None:
    wheel_path = make_wheel(tmp_path / "wheel")
    output_dir = tmp_path / "dist"
    completed = run_script(str(wheel_path), "--output-dir", str(output_dir), source_date_epoch=str(BUILD_EPOCH_S))
    deb_path = output_dir / "duotape_0.1.0-1_all.deb"
    assert (completed.returncode, completed.stdout, completed.stderr) == (0, f"{deb_path}\n", "")
    assert {member.mtime for member in file_system_members(deb_path).values()} == {BUILD_EPOCH_S}


def test_the_script_needs_a_build_time(tmp_path: Path) -> None:
    wheel_path = make_wheel(tmp_path / "wheel")
    completed = run_script(str(wheel_path), "--output-dir", str(tmp_path / "dist"), source_date_epoch=None)
    assert completed.returncode == 1
    assert completed.stderr.startswith("error: set SOURCE_DATE_EPOCH")


def test_the_script_reports_a_missing_wheel(tmp_path: Path) -> None:
    missing_wheel = tmp_path / "duotape-0.1.0-py3-none-any.whl"
    completed = run_script(str(missing_wheel), "--output-dir", str(tmp_path), source_date_epoch=str(BUILD_EPOCH_S))
    assert completed.returncode == 1
    assert completed.stderr.startswith(f"error: cannot read the wheel {missing_wheel}: ")
    assert "Traceback" not in completed.stderr
