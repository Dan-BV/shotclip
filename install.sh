#!/usr/bin/env bash
# Install shotclip for the current user.
#   ./install.sh                 install the command + app menu entry
#   ./install.sh --bind Print    also bind a GNOME keyboard shortcut (e.g. Print, '<Ctrl>Print')
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"

missing=()
python3 -c "import gi; gi.require_foreign('cairo')" 2>/dev/null || missing+=(python3-gi-cairo)
command -v wl-copy >/dev/null || missing+=(wl-clipboard)
if ((${#missing[@]})); then
  echo "Missing packages: ${missing[*]}"
  echo "Run: sudo apt install ${missing[*]}"
  exit 1
fi

install -Dm755 "$here/shotclip.py" "$HOME/.local/bin/shotclip"
install -Dm644 /dev/stdin "$HOME/.local/share/applications/shotclip.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=shotclip
Comment=Select an area of the screen, annotate, copy or save
Exec=$HOME/.local/bin/shotclip
Icon=applets-screenshooter
Categories=Utility;Graphics;
EOF
echo "Installed: ~/.local/bin/shotclip"

if [[ "${1:-}" == "--bind" ]]; then
  key="${2:?usage: --bind KEY}"
  base=org.gnome.settings-daemon.plugins.media-keys
  path=/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/shotclip/
  list=$(gsettings get $base custom-keybindings)
  if [[ "$list" != *"$path"* ]]; then
    if [[ "$list" == "@as []" || "$list" == "[]" ]]; then list="['$path']"
    else list="${list%]}, '$path']"; fi
    gsettings set $base custom-keybindings "$list"
  fi
  gsettings set $base.custom-keybinding:$path name 'shotclip'
  gsettings set $base.custom-keybinding:$path command "$HOME/.local/bin/shotclip"
  gsettings set $base.custom-keybinding:$path binding "$key"
  echo "Shortcut $key -> shotclip (if another shortcut uses $key, change that one in Settings > Keyboard)"
fi
