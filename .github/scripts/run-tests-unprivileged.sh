#!/usr/bin/env bash
# Run the test suite as an unprivileged user, from a copy of the checkout in that user's home. Run it as root in a CI
# container, from the checkout; arguments go to pytest.
#
# Root ignores file modes, so as root the tests of owner-only and read-only files would pass or fail for the wrong
# reason. duotape itself never runs as root. The environment is cleared, so nothing from the CI runner leaks in.
set -euo pipefail

readonly TEST_USER="duotape-tester"
readonly TEST_PATH="/usr/local/bin:/usr/bin:/bin"

checkout_dir="$(pwd)"
if ! id "$TEST_USER" >/dev/null 2>&1; then
  useradd --create-home "$TEST_USER"
fi
test_home="$(getent passwd "$TEST_USER" | cut -d: -f6)"
rm -rf "$test_home/duotape"
cp -a "$checkout_dir" "$test_home/duotape"
chown -R "$TEST_USER:" "$test_home/duotape"
# shellcheck disable=SC2016  # $@ expands in the inner shell, which receives the arguments.
runuser -u "$TEST_USER" -- env -i HOME="$test_home" PATH="$TEST_PATH" LANG=C.UTF-8 \
  bash -c 'cd "$HOME/duotape" && python3 -m pytest -q -p no:cacheprovider "$@"' run-tests "$@"
