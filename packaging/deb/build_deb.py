#!/usr/bin/env python3
"""Build duotape's Debian package from its wheel.

The wheel is pure Python, so the package holds exactly what pipx would install, where Debian's Python finds it:

- the ``duotape`` package and its metadata in ``/usr/lib/python3/dist-packages``;
- ``/usr/bin/duotape``;
- the launcher entry, rendered for ``/usr/bin/duotape`` with no language actions (``duotape install-desktop`` writes
  a per-user one with yours, which takes precedence), and the icons;
- a machine-readable copyright file.

Every file belongs to root, is readable by all, and carries the time ``SOURCE_DATE_EPOCH`` gives, so a rebuild of
the same wheel gives the same bytes. The maintainer scripts next to this one byte-compile the modules at install
(``py3compile``) and remove that bytecode before a removal or an upgrade (``py3clean``), as dh_python3 does; the
command itself never writes bytecode, so a run as root leaves nothing for a purge to trip over.

Usage: ``SOURCE_DATE_EPOCH=$(git log -1 --format=%ct) build_deb.py dist/duotape-0.1.0-py3-none-any.whl``
"""

from __future__ import annotations

import argparse
import configparser
import hashlib
import math
import os
import re
import subprocess
import sys
import tempfile
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass
from email.message import Message
from email.parser import HeaderParser
from pathlib import Path, PurePosixPath

PACKAGE_NAME = "duotape"
DEBIAN_REVISION = "1"
ARCHITECTURE = "all"
MAINTAINER = "Zvi Baratz <22370149+ZviBaratz@users.noreply.github.com>"
SECTION = "sound"
PRIORITY = "optional"
# What duotape runs: ffmpeg records through PipeWire's PulseAudio server and needs 6.0 or later for its fd: protocol
# (Debian's ffmpeg has the epoch 7); pw-dump and wpctl read the audio graph; systemd runs the session.
DEPENDS = (
    "python3 (>= 3.11)",
    "python3-gi",
    "gir1.2-glib-2.0",
    "ffmpeg (>= 7:6.0)",
    "pipewire-bin",
    "pipewire-pulse",
    "wireplumber",
    "systemd (>= 254)",
    "libnotify-bin",
)
# Notifications with buttons, and opening the recordings folder where no file manager answers over D-Bus.
RECOMMENDS = ("gir1.2-notify-0.7", "xdg-utils")
SUGGESTS = ("obs-studio (>= 30.2)",)
SYNOPSIS = "start-anytime local meeting recorder"
EXTENDED_DESCRIPTION = (
    "One key starts a recording and the same key stops it. You and the other",
    "side are recorded on separate tracks, so the local transcript knows who",
    "said what. Nothing leaves the computer.",
    "",
    "Screen video is recorded through OBS Studio, and transcripts are made with",
    "whisper.cpp; both are optional.",
)
DEBIAN_PARAGRAPH_SEPARATOR = " ."

SITE_PACKAGES_DIR = PurePosixPath("usr/lib/python3/dist-packages")
COMMAND_PATH = PurePosixPath("usr/bin") / PACKAGE_NAME
INSTALLED_COMMAND = PurePosixPath("/") / COMMAND_PATH
APPLICATIONS_DIR = PurePosixPath("usr/share/applications")
ICONS_DIR = PurePosixPath("usr/share/icons/hicolor/scalable/apps")
COPYRIGHT_PATH = PurePosixPath("usr/share/doc") / PACKAGE_NAME / "copyright"
CONTROL_DIR_NAME = "DEBIAN"
# postinst and prerm, copied from this script's folder into the control folder.
MAINTAINER_SCRIPTS_DIR = Path(__file__).resolve().parent
MAINTAINER_SCRIPT_NAMES = ("postinst", "prerm")
DESKTOP_ENTRY_FILE_NAME = f"{PACKAGE_NAME}.desktop"
WHEEL_ENTRY_TEMPLATE = f"{PACKAGE_NAME}/data/{PACKAGE_NAME}.desktop.in"
WHEEL_ICONS_PREFIX = f"{PACKAGE_NAME}/data/icons/"
ICON_SUFFIX = ".svg"

DIST_INFO_SUFFIX = ".dist-info"
METADATA_FILE_NAME = "METADATA"
ENTRY_POINTS_FILE_NAME = "entry_points.txt"
NOTICE_FILE_NAME = "licenses/NOTICE"
# pip lists RECORD's files to uninstall them; without it, pip refuses to remove what dpkg owns.
RECORD_FILE_NAME = "RECORD"
INSTALLER_FILE_NAME = "INSTALLER"
INSTALLER_NAME = "debian"
CONSOLE_SCRIPTS_SECTION = "console_scripts"
ENTRY_POINT_PATTERN = re.compile(r"^(?P<module>[A-Za-z_][\w.]*):(?P<function>[A-Za-z_]\w*)$")
HOMEPAGE_URL_LABEL = "Homepage"
SOURCE_URL_LABEL = "Repository"
COPYRIGHT_LINE_PREFIX = "Copyright "

# A release, or an alpha, beta or release-candidate pre-release: what Debian's "~" can order.
PYTHON_VERSION_PATTERN = re.compile(r"^(?P<release>\d+(?:\.\d+)*)(?:(?P<pre_kind>a|b|rc)(?P<pre_number>\d+))?$")
DIRECTORY_MODE = 0o755
FILE_MODE = 0o644
EXECUTABLE_MODE = 0o755
BYTES_PER_KIB = 1024
DEB_COMPRESSION = "xz"
DPKG_DEB_TIMEOUT_S = 300
ENTRY_RENDER_TIMEOUT_S = 60

COMMAND_TEMPLATE = '''#!/usr/bin/python3
"""Run duotape, as installed by its Debian package."""

import sys

# dpkg owns the package's folder: a run as root must not leave bytecode there for a purge to trip over.
sys.dont_write_bytecode = True

from {module} import {function}  # noqa: E402

sys.exit({function}())
'''

# Renders the entry with the wheel's own code, in a separate interpreter that writes no bytecode into the package.
RENDER_ENTRY_PROGRAM = """
import sys
from pathlib import Path

sys.path.insert(0, sys.argv[1])
from duotape.desktop_entry import render_desktop_entry

template_text = Path(sys.argv[2]).read_text(encoding="utf-8")
sys.stdout.write(render_desktop_entry(template_text, Path(sys.argv[3]), []))
"""

COPYRIGHT_TEMPLATE = """Format: https://www.debian.org/doc/packaging-manuals/copyright-format/1.0/
Upstream-Name: {package}
Source: {source}

Files: *
Copyright: {holders}
License: Apache-2.0

License: Apache-2.0
 Licensed under the Apache License, Version 2.0 (the "License");
 you may not use this file except in compliance with the License.
 You may obtain a copy of the License at
 .
     https://www.apache.org/licenses/LICENSE-2.0
 .
 Unless required by applicable law or agreed to in writing, software
 distributed under the License is distributed on an "AS IS" BASIS,
 WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 See the License for the specific language governing permissions and
 limitations under the License.
 .
 On Debian systems, the complete text of the Apache License, Version 2.0
 can be found in "/usr/share/common-licenses/Apache-2.0".
"""


class DebBuildError(Exception):
    """Raised when the wheel cannot be packaged, or dpkg-deb fails."""


@dataclass(frozen=True)
class Wheel:
    """A wheel's files and metadata, read and checked."""

    path: Path
    members: dict[str, bytes]
    dist_info_dir: str
    metadata: Message

    @property
    def version(self) -> str:
        """Return the version its metadata gives."""
        return str(self.metadata["Version"])

    def dist_info_file(self, file_name: str) -> bytes:
        """Return a file of the ``.dist-info`` folder, e.g. ``METADATA``."""
        member_name = f"{self.dist_info_dir}/{file_name}"
        if member_name not in self.members:
            raise DebBuildError(f"the wheel {self.path} has no {member_name}")
        return self.members[member_name]

    def project_url(self, label: str) -> str:
        """Return the metadata's ``Project-URL`` with this label, e.g. ``Repository``."""
        for project_url in self.metadata.get_all("Project-URL") or []:
            url_label, _, url = str(project_url).partition(",")
            if url_label.strip() == label:
                return url.strip()
        raise DebBuildError(f"the wheel {self.path} names no {label} URL")


def debian_version(python_version: str) -> str:
    """Return the Debian version of a release: ``0.2.0`` becomes ``0.2.0-1`` and ``0.2.0rc1`` ``0.2.0~rc1-1``.

    Parameters
    ----------
    python_version
        A normalized Python version: a release, or an alpha, beta or release-candidate pre-release.

    Returns
    -------
    str
        The upstream version, with ``~`` before a pre-release so that it sorts before its release, and the revision.

    Raises
    ------
    DebBuildError
        For a development, post or local version, or one with an epoch, which this mapping does not order.
    """
    parts = PYTHON_VERSION_PATTERN.match(python_version)
    if parts is None:
        raise DebBuildError(f"cannot map the version {python_version!r} to a Debian version")
    upstream_version = parts.group("release")
    if parts.group("pre_kind") is not None:
        upstream_version += f"~{parts.group('pre_kind')}{parts.group('pre_number')}"
    return f"{upstream_version}-{DEBIAN_REVISION}"


def deb_file_name(package_version: str) -> str:
    """Return the package's file name; a ``~`` becomes ``.``, since GitHub renames a release asset that has one."""
    file_version = package_version.replace("~", ".")
    return f"{PACKAGE_NAME}_{file_version}_{ARCHITECTURE}.deb"


def _find_dist_info_dir(wheel_path: Path, member_names: Sequence[str]) -> str:
    metadata_names = [name for name in member_names if PurePosixPath(name).name == METADATA_FILE_NAME]
    dist_info_dirs = [
        str(PurePosixPath(name).parent)
        for name in metadata_names
        if len(PurePosixPath(name).parts) == 2 and name.split("/")[0].endswith(DIST_INFO_SUFFIX)
    ]
    if len(dist_info_dirs) != 1:
        raise DebBuildError(
            f"the wheel {wheel_path} does not have one {DIST_INFO_SUFFIX} folder with {METADATA_FILE_NAME}"
        )
    return dist_info_dirs[0]


def _check_member_names(wheel_path: Path, member_names: Sequence[str], dist_info_dir: str) -> None:
    """Refuse a file outside the package and its metadata, e.g. a ``.data`` folder, or a path that leaves the tree."""
    allowed_top_levels = {PACKAGE_NAME, dist_info_dir}
    for name in member_names:
        parts = PurePosixPath(name).parts
        is_inside = bool(parts) and not name.startswith("/") and ".." not in parts
        if not is_inside or parts[0] not in allowed_top_levels:
            raise DebBuildError(f"unexpected {name} in the wheel {wheel_path}")


def read_wheel(wheel_path: Path) -> Wheel:
    """Read the wheel and check that it holds only duotape's package and its metadata.

    Raises
    ------
    DebBuildError
        If the wheel cannot be read, is another project's, or holds anything else.
    """
    try:
        with zipfile.ZipFile(wheel_path) as wheel_zip:
            members = {info.filename: wheel_zip.read(info) for info in wheel_zip.infolist() if not info.is_dir()}
    except (OSError, zipfile.BadZipFile) as err:
        raise DebBuildError(f"cannot read the wheel {wheel_path}: {err}") from err
    member_names = sorted(members)
    dist_info_dir = _find_dist_info_dir(wheel_path, member_names)
    _check_member_names(wheel_path, member_names, dist_info_dir)
    metadata = HeaderParser().parsestr(members[f"{dist_info_dir}/{METADATA_FILE_NAME}"].decode("utf-8"))
    if metadata["Name"] != PACKAGE_NAME or not metadata["Version"]:
        raise DebBuildError(f"the wheel {wheel_path} is not a {PACKAGE_NAME} wheel with a version")
    return Wheel(wheel_path, members, dist_info_dir, metadata)


def _command_text(wheel: Wheel) -> str:
    """Return ``/usr/bin/duotape``, which runs the wheel's ``duotape`` console script."""
    entry_points = configparser.ConfigParser(interpolation=None)
    try:
        entry_points.read_string(wheel.dist_info_file(ENTRY_POINTS_FILE_NAME).decode("utf-8"))
        entry_point = entry_points[CONSOLE_SCRIPTS_SECTION][PACKAGE_NAME]
    except (configparser.Error, KeyError) as err:
        raise DebBuildError(f"the wheel {wheel.path} has no {PACKAGE_NAME} console script") from err
    target = ENTRY_POINT_PATTERN.match(entry_point.strip())
    if target is None:
        raise DebBuildError(f"cannot run the console script {entry_point!r}")
    return COMMAND_TEMPLATE.format(module=target.group("module"), function=target.group("function"))


def _copyright_text(wheel: Wheel) -> str:
    """Return the DEP-5 copyright file, with the holders the NOTICE names."""
    notice_lines = wheel.dist_info_file(NOTICE_FILE_NAME).decode("utf-8").splitlines()
    holders = [
        line.removeprefix(COPYRIGHT_LINE_PREFIX) for line in notice_lines if line.startswith(COPYRIGHT_LINE_PREFIX)
    ]
    if not holders:
        raise DebBuildError(f"the NOTICE in {wheel.path} names no copyright holder")
    holders_field = "\n ".join(holders)
    return COPYRIGHT_TEMPLATE.format(
        package=PACKAGE_NAME, source=wheel.project_url(SOURCE_URL_LABEL), holders=holders_field
    )


def _control_text(wheel: Wheel, installed_size_kib: int) -> str:
    """Return the ``DEBIAN/control`` file."""
    description_lines = [f" {line}" if line else DEBIAN_PARAGRAPH_SEPARATOR for line in EXTENDED_DESCRIPTION]
    fields = {
        "Package": PACKAGE_NAME,
        "Version": debian_version(wheel.version),
        "Architecture": ARCHITECTURE,
        "Maintainer": MAINTAINER,
        "Installed-Size": str(installed_size_kib),
        "Depends": ", ".join(DEPENDS),
        "Recommends": ", ".join(RECOMMENDS),
        "Suggests": ", ".join(SUGGESTS),
        "Section": SECTION,
        "Priority": PRIORITY,
        "Homepage": wheel.project_url(HOMEPAGE_URL_LABEL),
        "Description": "\n".join([SYNOPSIS, *description_lines]),
    }
    return "".join(f"{field}: {value}\n" for field, value in fields.items())


def _write_file(root: Path, relative_path: PurePosixPath | str, content: bytes) -> Path:
    path = root / relative_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def _render_desktop_entry(site_packages: Path) -> str:
    """Render the launcher entry for ``/usr/bin/duotape`` with the staged package's own renderer."""
    template_path = site_packages / WHEEL_ENTRY_TEMPLATE
    render_command = [
        sys.executable,
        "-I",
        "-B",
        "-c",
        RENDER_ENTRY_PROGRAM,
        str(site_packages),
        str(template_path),
        str(INSTALLED_COMMAND),
    ]
    try:
        rendered = subprocess.run(
            render_command, capture_output=True, text=True, check=False, timeout=ENTRY_RENDER_TIMEOUT_S
        )
    except subprocess.TimeoutExpired as err:
        raise DebBuildError(f"rendering the launcher entry took over {ENTRY_RENDER_TIMEOUT_S} s") from err
    if rendered.returncode != 0:
        raise DebBuildError(f"cannot render the launcher entry: {rendered.stderr.strip()}")
    return rendered.stdout


def _stage_files(wheel: Wheel, root: Path) -> None:
    """Lay out every file the package installs under ``root``."""
    site_packages = root / SITE_PACKAGES_DIR
    record_name = f"{wheel.dist_info_dir}/{RECORD_FILE_NAME}"
    for member_name, content in wheel.members.items():
        if member_name != record_name:
            _write_file(site_packages, member_name, content)
    _write_file(site_packages, f"{wheel.dist_info_dir}/{INSTALLER_FILE_NAME}", f"{INSTALLER_NAME}\n".encode())
    _write_file(root, COMMAND_PATH, _command_text(wheel).encode("utf-8"))
    entry_text = _render_desktop_entry(site_packages)
    _write_file(root, APPLICATIONS_DIR / DESKTOP_ENTRY_FILE_NAME, entry_text.encode("utf-8"))
    for member_name, content in wheel.members.items():
        if member_name.startswith(WHEEL_ICONS_PREFIX) and member_name.endswith(ICON_SUFFIX):
            _write_file(root, ICONS_DIR / PurePosixPath(member_name).name, content)
    _write_file(root, COPYRIGHT_PATH, _copyright_text(wheel).encode("utf-8"))


def _installed_paths(root: Path) -> list[Path]:
    """Return every path the package installs, sorted, without the control folder."""
    control_dir = root / CONTROL_DIR_NAME
    return sorted(path for path in root.rglob("*") if control_dir not in (path, *path.parents))


def _installed_size_kib(root: Path) -> int:
    """Return the size dpkg reports: each file rounded up to whole KiB, and 1 KiB for each folder."""
    installed_paths = _installed_paths(root)
    file_kib = sum(math.ceil(path.stat().st_size / BYTES_PER_KIB) for path in installed_paths if path.is_file())
    folder_count = sum(1 for path in installed_paths if path.is_dir())
    return file_kib + folder_count


def _md5sums_text(root: Path) -> str:
    """Return ``DEBIAN/md5sums``, which ``dpkg --verify`` checks the installed files against."""
    lines = []
    for path in _installed_paths(root):
        if path.is_file():
            checksum = hashlib.md5(path.read_bytes(), usedforsecurity=False).hexdigest()
            lines.append(f"{checksum}  {path.relative_to(root).as_posix()}\n")
    return "".join(lines)


def _write_maintainer_scripts(root: Path) -> None:
    """Copy ``postinst`` and ``prerm`` into the control folder."""
    for script_name in MAINTAINER_SCRIPT_NAMES:
        script_path = MAINTAINER_SCRIPTS_DIR / script_name
        try:
            script_text = script_path.read_bytes()
        except OSError as err:
            raise DebBuildError(f"cannot read the maintainer script {script_path}: {err.strerror}") from err
        _write_file(root, f"{CONTROL_DIR_NAME}/{script_name}", script_text)


def _normalize_modes(root: Path) -> None:
    """Make every folder 0755, and every file 0644 but the command and the scripts, whatever the umask left."""
    executables = {root / COMMAND_PATH, *(root / CONTROL_DIR_NAME / name for name in MAINTAINER_SCRIPT_NAMES)}
    for path in [root, *sorted(root.rglob("*"))]:
        if path.is_dir():
            path.chmod(DIRECTORY_MODE)
        else:
            path.chmod(EXECUTABLE_MODE if path in executables else FILE_MODE)


def _run_dpkg_deb(root: Path, output_path: Path, source_date_epoch: int) -> None:
    dpkg_deb_command = [
        "dpkg-deb",
        "--root-owner-group",
        f"-Z{DEB_COMPRESSION}",
        "--build",
        str(root),
        str(output_path),
    ]
    # dpkg-deb dates the archive with SOURCE_DATE_EPOCH and clamps every file's time to it.
    environment = {**os.environ, "SOURCE_DATE_EPOCH": str(source_date_epoch)}
    try:
        built = subprocess.run(
            dpkg_deb_command, capture_output=True, text=True, env=environment, check=False, timeout=DPKG_DEB_TIMEOUT_S
        )
    except FileNotFoundError as err:
        raise DebBuildError("dpkg-deb is not installed") from err
    except subprocess.TimeoutExpired as err:
        raise DebBuildError(f"dpkg-deb did not finish within {DPKG_DEB_TIMEOUT_S} s") from err
    if built.returncode != 0:
        raise DebBuildError(f"dpkg-deb failed: {built.stderr.strip()}")


def build_deb(wheel_path: Path, output_dir: Path, source_date_epoch: int) -> Path:
    """Build the Debian package of the wheel into ``output_dir``; return its path.

    Parameters
    ----------
    wheel_path
        duotape's wheel, as ``uv build`` writes it.
    output_dir
        Where to write the package; created if missing, and only once the wheel has been read and checked.
    source_date_epoch
        The time every file carries, in seconds since the epoch: the commit's, for a reproducible package.

    Returns
    -------
    Path
        The package, named by ``deb_file_name``.

    Raises
    ------
    DebBuildError
        If the wheel cannot be read or holds unexpected files, its version cannot be mapped, or dpkg-deb fails.
    """
    wheel = read_wheel(wheel_path)
    output_name = deb_file_name(debian_version(wheel.version))
    with tempfile.TemporaryDirectory(prefix="duotape-deb-") as staging_dir:
        root = Path(staging_dir) / "root"
        _stage_files(wheel, root)
        control_text = _control_text(wheel, _installed_size_kib(root))
        _write_file(root, f"{CONTROL_DIR_NAME}/control", control_text.encode("utf-8"))
        _write_file(root, f"{CONTROL_DIR_NAME}/md5sums", _md5sums_text(root).encode("utf-8"))
        _write_maintainer_scripts(root)
        _normalize_modes(root)
        output_dir.mkdir(parents=True, exist_ok=True)
        output_path = output_dir / output_name
        _run_dpkg_deb(root, output_path, source_date_epoch)
    return output_path


def _source_date_epoch_from_environment() -> int | None:
    value = os.environ.get("SOURCE_DATE_EPOCH", "")
    return int(value) if value.isdigit() else None


def main(argv: Sequence[str] | None = None) -> int:
    """Build the package from the command line; print its path and return the exit status."""
    parser = argparse.ArgumentParser(description="Build duotape's Debian package from its wheel.")
    parser.add_argument("wheel", type=Path, help="duotape's wheel, e.g. dist/duotape-0.1.0-py3-none-any.whl")
    parser.add_argument("--output-dir", type=Path, default=Path("dist"), help="where to write it (default: dist)")
    arguments = parser.parse_args(argv)
    source_date_epoch = _source_date_epoch_from_environment()
    if source_date_epoch is None:
        print("error: set SOURCE_DATE_EPOCH to the build's time, e.g. $(git log -1 --format=%ct)", file=sys.stderr)
        return 1
    try:
        output_path = build_deb(arguments.wheel, arguments.output_dir, source_date_epoch)
    except DebBuildError as err:
        print(f"error: {err}", file=sys.stderr)
        return 1
    print(output_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
