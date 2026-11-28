# shotclip

A small Lightshot-style screenshot tool for Ubuntu (GNOME, Wayland or X11), written in Python + GTK3.

Press the shortcut → the screen freezes → drag a region → annotate → copy or save.

## Features

- Frozen, dimmed screen; drag to select, live `W × H` size label, resize handles, move the selection
- Tools: pen, line, arrow, rectangle, marker, text (multi-line, any layout), color picker, undo
- Mouse wheel changes thickness; Shift snaps lines/arrows to 45°
- Multi-monitor and HiDPI aware: the image is saved at the monitor's real resolution
- Screen capture through `xdg-desktop-portal` on Wayland (no dialog after the first permission), root window on X11

| Key | Action |
| --- | --- |
| Ctrl+C / Enter | Copy to clipboard and close |
| Ctrl+S | Save as PNG/JPG (remembers the folder) |
| Ctrl+Z | Undo |
| Ctrl+A | Select the whole monitor |
| Esc / right click | Close (right click first drops the active tool) |

## Install

```bash
sudo apt install python3-gi-cairo wl-clipboard   # xclip instead of wl-clipboard on X11
./install.sh --bind Print
```

`install.sh` copies the script to `~/.local/bin/shotclip`, adds an app-menu entry and, with `--bind KEY`,
a GNOME custom keyboard shortcut. No background process is needed: GNOME launches shotclip on the key press.

Settings (color, width, save folder) live in `~/.config/shotclip/config.json`.
