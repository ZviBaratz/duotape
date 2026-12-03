#!/usr/bin/env bash
# Build the sdist, the wheel and the Debian package into dist/, from the checkout, and check that PyPI will accept the
# first two. Needs uv, git and dpkg-deb. Every file is dated from the commit, so a rebuild gives the same bytes.
set -euo pipefail

readonly TWINE_VERSION="7.0.0"
readonly DIST_DIR="dist"
# Maintainer files that belong to the repository, not to the source distribution.
readonly MAINTAINER_PATHS_PATTERN='^duotape-[^/]+/(CLAUDE\.md|\.pre-commit-config\.yaml|\.github(/.*)?)$'

SOURCE_DATE_EPOCH="$(git log -1 --format=%ct)"
export SOURCE_DATE_EPOCH

rm -rf "$DIST_DIR"
uv build --out-dir "$DIST_DIR"
if tar -tzf "$DIST_DIR"/duotape-*.tar.gz | grep -E "$MAINTAINER_PATHS_PATTERN"; then
  echo "error: the sdist holds the maintainer files listed above" >&2
  exit 1
fi
python_distributions=("$DIST_DIR"/duotape-*.tar.gz "$DIST_DIR"/duotape-*-py3-none-any.whl)
# --strict checks the metadata and also fails on warnings; it does not render the Markdown README.
uvx "twine==$TWINE_VERSION" check --strict "${python_distributions[@]}"
wheels=("$DIST_DIR"/duotape-*-py3-none-any.whl)
python3 packaging/deb/build_deb.py "${wheels[0]}" --output-dir "$DIST_DIR"
ls -l "$DIST_DIR"
