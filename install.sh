#!/bin/sh
# Install into the current user's XDG data directory.
set -eu
cd "$(dirname "$0")"
data=${XDG_DATA_HOME:-"$HOME/.local/share"}
app="$data/bluetooth-label-printer"
desktop="$data/applications/bluetooth-label-printer.desktop"
if ! /usr/bin/python3 -c 'import gi, socket; gi.require_version("Gtk", "3.0"); from gi.repository import Gtk; from PIL import Image, ImageOps; assert hasattr(Image, "Resampling") and hasattr(socket, "AF_BLUETOOTH")' ||
   ! test -x /usr/bin/pdfinfo || ! test -x /usr/bin/pdftoppm; then
    echo "Install the Python, GTK, Pillow and Poppler dependencies listed in README.md." >&2
    exit 1
fi
previous=$(xdg-mime query default application/pdf 2>/dev/null || true)
install -d "$app/assets" "$data/applications"
install -m 644 wired.py "$app/wired.py"
install -m 644 assets/*.svg assets/style.css "$app/assets/"
install -m 755 label_printer.py "$app/label_printer.py"
install -m 644 LICENSE "$app/LICENSE"
install -m 755 uninstall.sh "$app/uninstall.sh"
/usr/bin/python3 - "$app/label_printer.py" "$desktop" <<'PY'
from pathlib import Path
import sys
from gi.repository import GLib
entry = GLib.KeyFile()
def field(name, value):
    entry.set_string("Desktop Entry", name, value)
field("Type", "Application")
field("Name", "Bluetooth Label Printer")
field("Comment", "Print PDF shipping labels and packing slips on a Y813BT over Bluetooth or USB")
path = sys.argv[1].replace("%", "%%")
for char in ('\\', '"', '$', chr(96)):
    path = path.replace(char, '\\' + char)
field("Exec", f'/usr/bin/python3 "{path}" %f')
field("Icon", str(Path(sys.argv[1]).parent / "assets" / "y813bt.svg"))
field("StartupWMClass", "bluetooth-label-printer")
field("Actions", "Reconnect;")
entry.set_string("Desktop Action Reconnect","Name","Reconnect printer")
entry.set_string("Desktop Action Reconnect","Exec",f'/usr/bin/python3 "{path}" --reconnect')
field("Terminal", "false")
field("Categories", "Utility;GTK;")
field("Keywords", "Shipping;Thermal;Bluetooth;USB;Y813BT;TSPL;Labels;PDF;")
field("MimeType", "application/pdf;")
entry.save_to_file(sys.argv[2])
PY
if command -v update-desktop-database >/dev/null; then
    update-desktop-database "$data/applications"
fi
if [ -n "$previous" ] && [ "$(xdg-mime query default application/pdf)" != "$previous" ]; then
    xdg-mime default "$previous" application/pdf
fi
echo "Installed Bluetooth Label Printer. Open it from the applications menu."
