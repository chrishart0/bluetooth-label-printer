#!/bin/sh
set -eu
data=${XDG_DATA_HOME:-"$HOME/.local/share"}
app="$data/bluetooth-label-printer"
rm -f "$data/applications/bluetooth-label-printer.desktop" \
    "$app/label_printer.py" "$app/LICENSE" "$app/uninstall.sh"
rm -f "$app/wired.py" "$app/assets/labels.svg" "$app/assets/dots.svg" \
    "$app/assets/printer.svg" "$app/assets/y813bt.svg" "$app/assets/style.css" \
    "$app"/__pycache__/wired.cpython-*.pyc "$app"/__pycache__/label_printer.cpython-*.pyc
rmdir "$app/assets" "$app/__pycache__" 2>/dev/null || true
rmdir "$app" 2>/dev/null || true
if command -v update-desktop-database >/dev/null && [ -d "$data/applications" ]; then
    update-desktop-database "$data/applications"
fi
echo "Removed Bluetooth Label Printer. Saved printer preferences are kept."
