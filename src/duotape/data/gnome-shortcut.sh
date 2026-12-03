#!/usr/bin/env bash
# The GNOME-specific layer: one custom keyboard shortcut that runs `duotape toggle`.
# Replace this file for another desktop; duotape itself does not depend on GNOME.
# `duotape gnome-shortcut …` runs it with the launcher of the running installation.
#
# Usage: gnome-shortcut.sh install --launcher PATH [--binding '<Super><Alt>r']
#        gnome-shortcut.sh check [--binding '<Super><Alt>r']   (read-only: is the key free?)
#        gnome-shortcut.sh uninstall                           (does nothing when there is no duotape shortcut)
set -euo pipefail

readonly MEDIA_KEYS_SCHEMA="org.gnome.settings-daemon.plugins.media-keys"
readonly CUSTOM_KEYBINDING_SCHEMA="org.gnome.settings-daemon.plugins.media-keys.custom-keybinding"
readonly KEYBINDING_PATH="/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/duotape/"
readonly DEFAULT_BINDING="<Super><Alt>r"
readonly SHORTCUT_NAME="duotape toggle"

fail() { printf 'error: %s\n' "$*" >&2; exit 1; }

# Succeed when this desktop has GNOME's media-keys settings, where custom shortcuts live.
# grep reads the whole list (no -q): stopping at the match would break gsettings' pipe, and pipefail would fail.
has_gnome_media_keys() {
  gsettings list-schemas | grep -x -F "$MEDIA_KEYS_SCHEMA" >/dev/null
}

# Print the custom keybinding paths, one per line (nothing when the list is empty), or fail the script when the list
# cannot be read: taken as empty, it would be written back without the user's other shortcuts. Call it as
# paths="$(read_custom_paths)" outside any condition, so that set -e stops the caller as well.
read_custom_paths() {
  gsettings get "$MEDIA_KEYS_SCHEMA" custom-keybindings | python3 -c '
import ast, sys
text = sys.stdin.read().strip().removeprefix("@as ")
try:
    paths = ast.literal_eval(text)
except (SyntaxError, ValueError):
    paths = None
if not isinstance(paths, list):
    sys.exit(f"unexpected value {text!r}")
for path in paths:
    if path:
        print(path)' || fail "cannot read GNOME's list of custom shortcuts"
}

# Print the paths of a list from read_custom_paths, except duotape's and empty ones.
other_custom_paths() {
  grep -v -x -F -e "$KEYBINDING_PATH" -e '' <<<"$1" || true
}

# Write the custom keybinding list from paths given as arguments.
write_custom_paths() {
  local paths_literal
  paths_literal="$(python3 -c 'import sys; print(repr(sys.argv[1:]))' "$@")"
  gsettings set "$MEDIA_KEYS_SCHEMA" custom-keybindings "$paths_literal"
}

# Quote one word the way GNOME splits a shortcut's command (like a POSIX shell), so a path with a space stays whole.
quote_for_command() {
  python3 -c 'import shlex, sys; print(shlex.quote(sys.argv[1]))' "$1"
}

# Print where a binding is already used (built-in shortcuts and other custom ones), if anywhere.
find_binding_conflicts() {
  local binding="$1" custom_paths="$2" normalized custom_path custom_binding
  normalized="$(printf '%s' "$binding" | tr '[:upper:]' '[:lower:]')"
  gsettings list-recursively | tr '[:upper:]' '[:lower:]' | grep -F "'$normalized'" || true
  while IFS= read -r custom_path; do
    [[ -z "$custom_path" || "$custom_path" == "$KEYBINDING_PATH" ]] && continue
    custom_binding="$(gsettings get "$CUSTOM_KEYBINDING_SCHEMA:$custom_path" binding | tr '[:upper:]' '[:lower:]')"
    if [[ "$custom_binding" == "'$normalized'" ]]; then
      printf 'custom shortcut %s\n' "$custom_path"
    fi
  done <<<"$custom_paths"
}

install_shortcut() {
  local binding="$1" launcher="$2" custom_paths conflicts command
  [[ -n "$launcher" ]] || fail "install needs --launcher PATH (run it as: duotape gnome-shortcut install)"
  [[ -x "$launcher" ]] || fail "$launcher is not an executable duotape command"
  has_gnome_media_keys || fail "this desktop has no GNOME media-keys settings; see the README for other desktops"
  custom_paths="$(read_custom_paths)"
  conflicts="$(find_binding_conflicts "$binding" "$custom_paths")"
  [[ -z "$conflicts" ]] || fail "$binding is already used by: $conflicts — pick another with --binding"
  command="$(quote_for_command "$launcher") toggle"
  local existing_paths=()
  mapfile -t existing_paths < <(other_custom_paths "$custom_paths")
  write_custom_paths "${existing_paths[@]}" "$KEYBINDING_PATH"
  gsettings set "$CUSTOM_KEYBINDING_SCHEMA:$KEYBINDING_PATH" name "$SHORTCUT_NAME"
  gsettings set "$CUSTOM_KEYBINDING_SCHEMA:$KEYBINDING_PATH" command "$command"
  gsettings set "$CUSTOM_KEYBINDING_SCHEMA:$KEYBINDING_PATH" binding "$binding"
  echo "GNOME shortcut $binding → $command"
}

uninstall_shortcut() {
  local custom_paths remaining_paths=()
  # Nothing is written unless duotape's shortcut is registered: another desktop's settings stay as they are.
  if ! has_gnome_media_keys; then
    echo "no duotape shortcut to remove"
    return
  fi
  custom_paths="$(read_custom_paths)"
  if ! grep -x -F "$KEYBINDING_PATH" >/dev/null <<<"$custom_paths"; then
    echo "no duotape shortcut to remove"
    return
  fi
  mapfile -t remaining_paths < <(other_custom_paths "$custom_paths")
  write_custom_paths "${remaining_paths[@]}"
  for key in name command binding; do
    gsettings reset "$CUSTOM_KEYBINDING_SCHEMA:$KEYBINDING_PATH" "$key"
  done
  echo "GNOME shortcut removed"
}

command -v gsettings >/dev/null || fail "gsettings not found (this script is for GNOME)"
action="${1:-}"
shift || true
binding="$DEFAULT_BINDING"
launcher=""
while (($# > 0)); do
  case "$1" in
    --binding) binding="$2"; shift 2 ;;
    --launcher) launcher="$2"; shift 2 ;;
    *) fail "unknown option: $1" ;;
  esac
done
case "$action" in
  install) install_shortcut "$binding" "$launcher" ;;
  uninstall) uninstall_shortcut ;;
  check)
    has_gnome_media_keys || fail "this desktop has no GNOME media-keys settings; see the README for other desktops"
    custom_paths="$(read_custom_paths)"
    conflicts="$(find_binding_conflicts "$binding" "$custom_paths")"
    if [[ -n "$conflicts" ]]; then fail "$binding is already used by: $conflicts"; fi
    echo "$binding is free"
    ;;
  *) fail "usage: $0 install --launcher PATH [--binding '<Super><Alt>r'] | check [--binding …] | uninstall" ;;
esac
