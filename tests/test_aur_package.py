"""The AUR package in ``packaging/aur/``: its version, its dependencies against the ``.deb``'s, and its ``.SRCINFO``.

CI builds, installs and removes the package on Arch (``.github/scripts/check-aur-package.sh``); these tests need only
bash, so a drift shows up on every distribution.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from collections import defaultdict

import pytest

import duotape
from packaging_scripts import PACKAGING_DIR, load_packaging_script

build_deb = load_packaging_script("deb/build_deb.py", "duotape_build_deb_for_aur")

AUR_DIR = PACKAGING_DIR / "aur"
PKGBUILD = AUR_DIR / "PKGBUILD"
SRCINFO = AUR_DIR / ".SRCINFO"
BASH = shutil.which("bash")
PKGBUILD_ARRAY_NAMES = ("arch", "license", "depends", "optdepends", "makedepends", "checkdepends", "source")
PKGBUILD_SCALAR_NAMES = ("pkgname", "pkgver", "pkgrel", "pkgdesc", "url")
# What the .deb depends on, recommends and suggests, by its Arch name.
ARCH_NAME_BY_DEBIAN_NAME = {
    "python3": "python",
    "python3-gi": "python-gobject",
    "gir1.2-glib-2.0": "glib2",
    "ffmpeg": "ffmpeg",
    "pipewire-bin": "pipewire",
    "pipewire-pulse": "pipewire-pulse",
    "wireplumber": "wireplumber",
    "systemd": "systemd",
    "libnotify-bin": "libnotify",
    "gir1.2-notify-0.7": "libnotify",
    "xdg-utils": "xdg-utils",
    "obs-studio": "obs-studio",
}
DEBIAN_VERSION_CONSTRAINT_PATTERN = re.compile(r" \(.*\)$")
OPTDEPENDS_REASON_SEPARATOR = ":"
SRCINFO_LINE_PATTERN = re.compile(r"^\t?(?P<key>[a-z0-9_]+) = (?P<value>.*)$")
# Prints each variable as name<TAB>value lines, one per array element.
PRINT_PKGBUILD_PROGRAM = """
set -euo pipefail
source "$1"
for name in "${@:2}"; do
  declare -n values="$name"
  for value in "${values[@]}"; do
    printf '%s\\t%s\\n' "$name" "$value"
  done
done
"""

needs_bash = pytest.mark.skipif(BASH is None, reason="needs bash to read the PKGBUILD")


def pkgbuild_values() -> dict[str, list[str]]:
    assert BASH is not None
    names = (*PKGBUILD_SCALAR_NAMES, *PKGBUILD_ARRAY_NAMES)
    completed = subprocess.run(
        [BASH, "-c", PRINT_PKGBUILD_PROGRAM, "print-pkgbuild", str(PKGBUILD), *names],
        capture_output=True,
        text=True,
        check=True,
    )
    values: dict[str, list[str]] = defaultdict(list)
    for line in completed.stdout.splitlines():
        name, value = line.split("\t", 1)
        values[name].append(value)
    return values


def srcinfo_values() -> dict[str, list[str]]:
    values: dict[str, list[str]] = defaultdict(list)
    for line in SRCINFO.read_text(encoding="utf-8").splitlines():
        match = SRCINFO_LINE_PATTERN.match(line)
        if match:
            values[match.group("key")].append(match.group("value"))
    return values


def debian_package_name(relation: str) -> str:
    return DEBIAN_VERSION_CONSTRAINT_PATTERN.sub("", relation)


def optional_package_names(optdepends: list[str]) -> set[str]:
    return {entry.split(OPTDEPENDS_REASON_SEPARATOR, 1)[0] for entry in optdepends}


@needs_bash
def test_the_package_version_is_duotapes() -> None:
    assert pkgbuild_values()["pkgver"] == [duotape.__version__]


@needs_bash
def test_every_debian_dependency_has_its_arch_counterpart() -> None:
    depends = set(pkgbuild_values()["depends"])
    for relation in build_deb.DEPENDS:
        assert ARCH_NAME_BY_DEBIAN_NAME[debian_package_name(relation)] in depends, relation


@needs_bash
def test_what_the_deb_recommends_or_suggests_is_installed_or_optional() -> None:
    values = pkgbuild_values()
    available = set(values["depends"]) | optional_package_names(values["optdepends"])
    for relation in (*build_deb.RECOMMENDS, *build_deb.SUGGESTS):
        assert ARCH_NAME_BY_DEBIAN_NAME[debian_package_name(relation)] in available, relation


@needs_bash
def test_every_optional_dependency_says_what_it_is_for() -> None:
    for entry in pkgbuild_values()["optdepends"]:
        name, _, reason = entry.partition(f"{OPTDEPENDS_REASON_SEPARATOR} ")
        assert name and reason.strip(), entry


@needs_bash
def test_srcinfo_matches_the_pkgbuild() -> None:
    # The AUR shows .SRCINFO, and makepkg builds from the PKGBUILD: a version bump must change both.
    pkgbuild = pkgbuild_values()
    srcinfo = srcinfo_values()
    for name in (*PKGBUILD_SCALAR_NAMES, *PKGBUILD_ARRAY_NAMES):
        srcinfo_key = "pkgbase" if name == "pkgname" else name
        assert srcinfo[srcinfo_key] == pkgbuild[name], name
