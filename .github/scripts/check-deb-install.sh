#!/usr/bin/env bash
# Install the Debian package from dist/ as a user would, check that it runs, then purge it and check that nothing is
# left. Run it as root in a Debian or Ubuntu container, from the checkout.
set -euo pipefail

readonly TEST_USER="duotape-tester"
readonly INSTALLED_PACKAGE_DIR="/usr/lib/python3/dist-packages/duotape"
readonly INSTALLED_ENTRY="/usr/share/applications/duotape.desktop"
# What the package recommends and suggests: their names must exist on this distribution.
readonly RECOMMENDED_PACKAGES=(gir1.2-notify-0.7 xdg-utils)
readonly SUGGESTED_PACKAGE="obs-studio"
# doctor reports failures with 1: there is no PipeWire or user session in a container. A traceback is never fine.
readonly DOCTOR_FAILURE_STATUS=1

export DEBIAN_FRONTEND=noninteractive
debs=(dist/duotape_*_all.deb)
apt-get update -q
# apt resolves every Depends; the recommended packages are named so that a misspelt one fails here.
apt-get install -y -q --no-install-recommends "./${debs[0]}" "${RECOMMENDED_PACKAGES[@]}" desktop-file-utils
apt-cache show "$SUGGESTED_PACKAGE" >/dev/null

dpkg --verify duotape
# postinst byte-compiled the modules, since an ordinary user cannot write bytecode there.
if [[ -z "$(find "$INSTALLED_PACKAGE_DIR" -name '*.pyc')" ]]; then
  echo "error: the package was not byte-compiled at install" >&2
  exit 1
fi
files_after_install="$(find "$INSTALLED_PACKAGE_DIR" | sort)"
duotape --version
desktop-file-validate "$INSTALLED_ENTRY"
grep -qx "Exec=/usr/bin/duotape tray" "$INSTALLED_ENTRY"
grep -qx "Exec=/usr/bin/duotape start --from-launcher" "$INSTALLED_ENTRY"

if ! id "$TEST_USER" >/dev/null 2>&1; then
  useradd --create-home "$TEST_USER"
fi
test_home="$(getent passwd "$TEST_USER" | cut -d: -f6)"
# A login session's runtime folder, so that doctor goes through all its checks instead of stopping at the first.
test_runtime_dir="/run/user/$(id -u "$TEST_USER")"
install -d -o "$TEST_USER" -m 0700 "$test_runtime_dir"
doctor_status=0
doctor_output="$(runuser -u "$TEST_USER" -- env -i HOME="$test_home" PATH=/usr/bin:/bin LANG=C.UTF-8 \
  XDG_RUNTIME_DIR="$test_runtime_dir" duotape doctor 2>&1)" || doctor_status=$?
printf '%s\n' "$doctor_output"
if grep -q "Traceback" <<<"$doctor_output" || ((doctor_status != 0 && doctor_status != DOCTOR_FAILURE_STATUS)); then
  echo "error: duotape doctor crashed (exit status $doctor_status)" >&2
  exit 1
fi

# Root can write to dpkg's folder, but the command (run as root above) writes nothing there that prerm would miss.
if [[ "$(find "$INSTALLED_PACKAGE_DIR" | sort)" != "$files_after_install" ]]; then
  echo "error: running duotape added files to $INSTALLED_PACKAGE_DIR" >&2
  exit 1
fi

apt-get purge -y -q duotape
for installed_path in "$INSTALLED_PACKAGE_DIR" /usr/bin/duotape "$INSTALLED_ENTRY" /usr/share/doc/duotape; do
  if [[ -e "$installed_path" ]]; then
    echo "error: $installed_path is left after the purge" >&2
    exit 1
  fi
done
echo "The package installs, runs and purges cleanly."
