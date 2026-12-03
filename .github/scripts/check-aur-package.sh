#!/usr/bin/env bash
# Build the AUR package with makepkg from the sdist in dist/, as an Arch user would, install it, check that it runs,
# then remove it and check that nothing is left. Run it as root in an Arch container, from the checkout.
#
# The PKGBUILD is the one the AUR gets. Its source is the sdist on PyPI, which exists only after a release, so the
# build here appends a source line for CI's own sdist and its checksum; nothing else changes.
set -euo pipefail

readonly AUR_DIR="packaging/aur"
readonly BUILD_USER="duotape-builder"
readonly TEST_USER="duotape-tester"
readonly CLEAN_PATH="/usr/local/bin:/usr/bin:/bin"
readonly INSTALLED_ENTRY="/usr/share/applications/duotape.desktop"
readonly INSTALLED_ICON_DIR="/usr/share/icons/hicolor/scalable/apps"
readonly INSTALLED_LICENSE_DIR="/usr/share/licenses/duotape"
# Prints the icon names the installed package declares, one per line, sorted. -I ignores the checkout (the current
# folder) and the environment; -B keeps the import from writing .pyc files into the package's folder.
readonly PRINT_EXPECTED_ICON_NAMES='from duotape.package_data import ICON_NAMES; print("\n".join(sorted(ICON_NAMES)))'
# namcap marks an error with " E: ". Its warnings are shown, but do not fail the check.
readonly NAMCAP_ERROR_PATTERN=" E: "
# doctor reports failures with 1: there is no PipeWire or user session in a container. A traceback is never fine.
readonly DOCTOR_FAILURE_STATUS=1

# Runs a command as an unprivileged user in a folder, with a clean environment, as a person at a terminal would.
run_as() {
  local user_name="$1" work_dir="$2"
  shift 2
  local user_home
  user_home="$(getent passwd "$user_name" | cut -d: -f6)"
  # shellcheck disable=SC2016  # $1 and $@ expand in the inner shell, which receives the arguments.
  runuser -u "$user_name" -- env -i HOME="$user_home" PATH="$CLEAN_PATH" LANG=C.UTF-8 \
    bash -c 'cd "$1" && shift && exec "$@"' run-as "$work_dir" "$@"
}

# Fails when namcap reports an error about the PKGBUILD or the package.
check_namcap() {
  local namcap_output
  namcap_output="$(namcap "$1")"
  printf '%s\n' "$namcap_output"
  if grep -q -- "$NAMCAP_ERROR_PATTERN" <<<"$namcap_output"; then
    echo "error: namcap reports an error about $1" >&2
    exit 1
  fi
}

sdists=(dist/duotape-*.tar.gz)
sdist_path="${sdists[0]}"
sdist_name="${sdist_path##*/}"
sdist_sha256="$(sha256sum "$sdist_path" | cut -d' ' -f1)"

# The keyring first, as in install-test-packages.sh: the image can predate the keys of newer packages.
pacman -Sy --noconfirm --needed archlinux-keyring
pacman -Su --noconfirm --needed base-devel namcap desktop-file-utils

useradd --create-home "$BUILD_USER"
# makepkg installs the dependencies and the package through sudo, and needs nothing else from it.
echo "$BUILD_USER ALL=(root) NOPASSWD: /usr/bin/pacman" >/etc/sudoers.d/duotape-builder
chmod 0440 /etc/sudoers.d/duotape-builder
build_dir="$(getent passwd "$BUILD_USER" | cut -d: -f6)/build"
install -d -o "$BUILD_USER" "$build_dir"
install -o "$BUILD_USER" -m 0644 "$AUR_DIR/PKGBUILD" "$sdist_path" "$build_dir/"

# The AUR shows .SRCINFO and builds from the PKGBUILD, so the two must agree.
if ! diff -u "$AUR_DIR/.SRCINFO" <(run_as "$BUILD_USER" "$build_dir" makepkg --printsrcinfo); then
  echo "error: $AUR_DIR/.SRCINFO is not what makepkg --printsrcinfo prints; regenerate it" >&2
  exit 1
fi
check_namcap "$build_dir/PKGBUILD"

printf '\nsource=(%q)\nsha256sums=(%q)\n' "$sdist_name" "$sdist_sha256" >>"$build_dir/PKGBUILD"
# --syncdeps installs makedepends and checkdepends too; check() runs the test suite from the sdist.
run_as "$BUILD_USER" "$build_dir" makepkg --syncdeps --install --noconfirm
packages=("$build_dir"/duotape-*.pkg.tar.*)
check_namcap "${packages[0]}"

installed_package_dirs=(/usr/lib/python3.*/site-packages/duotape)
installed_package_dir="${installed_package_dirs[0]}"
if [[ -z "$(find "$installed_package_dir" -name '*.pyc')" ]]; then
  echo "error: the package's modules are not byte-compiled" >&2
  exit 1
fi
files_after_install="$(find "$installed_package_dir" | sort)"
duotape --version
desktop-file-validate "$INSTALLED_ENTRY"
grep -qx "Exec=/usr/bin/duotape tray" "$INSTALLED_ENTRY"
grep -qx "Exec=/usr/bin/duotape start --from-launcher" "$INSTALLED_ENTRY"
# The icons installed must be exactly the ones the package names: a missing, extra or swapped icon fails here, and
# adding an icon to the package needs no change to this script. Root runs the system Python, as the lines above do.
expected_icon_names="$(python3 -I -B -c "$PRINT_EXPECTED_ICON_NAMES")"
installed_icon_paths=("$INSTALLED_ICON_DIR"/duotape*.svg)
installed_icon_names="$(printf '%s\n' "${installed_icon_paths[@]##*/}" | sed 's/\.svg$//' | sort)"
if [[ "$installed_icon_names" != "$expected_icon_names" ]]; then
  echo "error: the icons in $INSTALLED_ICON_DIR are not the ones the package names (expected on the left)" >&2
  diff -u <(printf '%s\n' "$expected_icon_names") <(printf '%s\n' "$installed_icon_names") >&2 || true
  exit 1
fi
test -f "$INSTALLED_LICENSE_DIR/LICENSE"
test -f "$INSTALLED_LICENSE_DIR/NOTICE"

useradd --create-home "$TEST_USER"
# A login session's runtime folder, so that doctor goes through all its checks instead of stopping at the first.
test_runtime_dir="/run/user/$(id -u "$TEST_USER")"
install -d -o "$TEST_USER" -m 0700 "$test_runtime_dir"
doctor_status=0
doctor_output="$(run_as "$TEST_USER" / env XDG_RUNTIME_DIR="$test_runtime_dir" duotape doctor 2>&1)" ||
  doctor_status=$?
printf '%s\n' "$doctor_output"
if grep -q "Traceback" <<<"$doctor_output" || ((doctor_status != 0 && doctor_status != DOCTOR_FAILURE_STATUS)); then
  echo "error: duotape doctor crashed (exit status $doctor_status)" >&2
  exit 1
fi

# Root can write to the package's folder, but the command (run as root above) must add nothing pacman would miss.
if [[ "$(find "$installed_package_dir" | sort)" != "$files_after_install" ]]; then
  echo "error: running duotape added files to $installed_package_dir" >&2
  exit 1
fi

mapfile -t installed_files < <(pacman -Qlq duotape)
pacman -Rns --noconfirm duotape
for installed_path in "${installed_files[@]}"; do
  # pacman lists shared folders too, such as /usr/bin/, which stay.
  if [[ -e "$installed_path" && ! -d "$installed_path" ]]; then
    echo "error: $installed_path is left after the removal" >&2
    exit 1
  fi
done
if [[ -e "$installed_package_dir" ]]; then
  echo "error: $installed_package_dir is left after the removal" >&2
  exit 1
fi
echo "The AUR package builds, installs, runs and is removed cleanly."
