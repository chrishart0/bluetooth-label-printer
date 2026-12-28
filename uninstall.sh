#!/bin/sh
set -eu
data=${XDG_DATA_HOME:-"$HOME/.local/share"}
app="$data/bluetooth-label-printer"
rm -f "$data/applications/bluetooth-label-printer.desktop" \
    "$app/label_printer.py" "$app/LICENSE" "$app/uninstall.sh"
rmdir "$app" 2>/dev/null || true
if command -v update-desktop-database >/dev/null && [ -d "$data/applications" ]; then
    update-desktop-database "$data/applications"
fi
echo "Removed Bluetooth Label Printer. Saved printer preferences are kept."
