#!/usr/bin/env bash
# Install what the test suite needs, from the distribution's own packages, in a CI container (run as root).
# Python, PyGObject and pytest all come from the distribution: duotape takes nothing from PyPI at run time, and its
# tests use the system's PyGObject the way an installed duotape does. PyYAML is for the issue form's test.
set -euo pipefail

readonly DEBIAN_PACKAGES=(
  python3 python3-gi python3-pytest python3-yaml gir1.2-glib-2.0 gir1.2-notify-0.7 dbus-daemon desktop-file-utils
  ffmpeg luajit git ca-certificates
)
readonly FEDORA_PACKAGES=(
  python3 python3-gobject python3-pytest python3-pyyaml libnotify dbus-daemon desktop-file-utils ffmpeg-free luajit
  git-core shadow-utils util-linux
)
readonly ARCH_PACKAGES=(
  python python-gobject python-pytest python-yaml libnotify dbus desktop-file-utils ffmpeg luajit git
)

# shellcheck source=/dev/null
distribution_id="$(. /etc/os-release && echo "$ID")"
case "$distribution_id" in
  ubuntu | debian)
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -q
    apt-get install -y -q --no-install-recommends "${DEBIAN_PACKAGES[@]}"
    ;;
  fedora)
    dnf install -y -q "${FEDORA_PACKAGES[@]}"
    ;;
  arch)
    # The keyring first: CI's dated image can predate the keys of packages signed since.
    pacman -Sy --noconfirm --needed archlinux-keyring
    pacman -Su --noconfirm --needed "${ARCH_PACKAGES[@]}"
    ;;
  *)
    echo "no package list for this distribution: $distribution_id" >&2
    exit 1
    ;;
esac
