#!/usr/bin/env bash
# Install the wheel from dist/ with pipx as an unprivileged user, as the README says, set up and remove the launcher
# entry, then uninstall it and check that nothing is left. Run it as root in a Debian or Ubuntu container.
#
# duotape's folders are trial ones, and pipx keeps its environments outside them, so anything left in them after
# uninstall-desktop is duotape's. The container has no gsettings, so the GNOME shortcut, which is a separate command,
# is never reached; the memory backend is set in case anything gets past that.
set -euo pipefail

readonly TEST_USER="duotape-tester"
readonly TEST_PATH="/usr/bin:/bin"

export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q --no-install-recommends pipx python3-gi gir1.2-glib-2.0 desktop-file-utils

if ! id "$TEST_USER" >/dev/null 2>&1; then
  useradd --create-home "$TEST_USER"
fi
test_home="$(getent passwd "$TEST_USER" | cut -d: -f6)"
wheels=(dist/duotape-*-py3-none-any.whl)
install -o "$TEST_USER" -m 0644 "${wheels[0]}" "$test_home/"

# shellcheck disable=SC2016  # The variables expand in the inner shell, as the test user.
runuser -u "$TEST_USER" -- env -i HOME="$test_home" PATH="$test_home/.local/bin:$TEST_PATH" LANG=C.UTF-8 \
  XDG_DATA_HOME="$test_home/trial/data" XDG_CONFIG_HOME="$test_home/trial/config" GSETTINGS_BACKEND=memory \
  PIPX_HOME="$test_home/pipx" \
  bash -euo pipefail -c '
    pipx install --system-site-packages --python /usr/bin/python3 "$HOME"/duotape-*-py3-none-any.whl
    duotape --version
    duotape install-desktop
    entry="$XDG_DATA_HOME/applications/duotape.desktop"
    desktop-file-validate "$entry"
    grep -qx "Exec=$HOME/.local/bin/duotape tray" "$entry"
    grep -qx "Exec=$HOME/.local/bin/duotape start --from-launcher" "$entry"
    duotape uninstall-desktop --purge-config
    # mimeinfo.cache is the desktop'"'"'s index of every application, which update-desktop-database rewrites.
    left_behind="$(find "$XDG_DATA_HOME" "$XDG_CONFIG_HOME" -type f ! -name mimeinfo.cache 2>/dev/null)"
    if [[ -n "$left_behind" ]]; then
      printf "error: uninstall-desktop left files behind:\n%s\n" "$left_behind" >&2
      exit 1
    fi
    pipx uninstall duotape
    if [[ -e "$HOME/.local/bin/duotape" ]]; then
      echo "error: pipx uninstall left the duotape command" >&2
      exit 1
    fi
  '
echo "pipx installs the wheel, the launcher entry comes and goes, and pipx removes it cleanly."
