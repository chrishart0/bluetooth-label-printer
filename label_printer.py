#!/usr/bin/python3
"""Preview and print PDF pages on the local Y813BT over Bluetooth."""

import fcntl
import io
import json
import os
import re
import socket
import subprocess
import sys
import termios
import time
from array import array
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile, SpooledTemporaryFile
from threading import Event, Thread

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import GdkPixbuf, Gio, GLib, Gtk, Pango  # noqa: E402
from PIL import Image, ImageOps  # noqa: E402

CHANNEL = 1
MAC = re.compile(r"(?:[A-F0-9]{2}:){5}[A-F0-9]{2}")
CONFIG = Path(GLib.get_user_config_dir()) / "bluetooth-label-printer" / "settings.json"


@dataclass(frozen=True)
class Paper:
    width: float
    height: float

    @property
    def dots(self):
        # 203 dpi head, eight dots per mm. Round down to a full byte.
        return int(self.width) * 8, round(self.height * 8)


PAPERS = {
    "100 × 150 mm": Paper(100, 150),
    "4 × 6 in": Paper(101.6, 152.4),
    "4 × 4 in": Paper(101.6, 101.6),
    "3 × 2 in": Paper(76.2, 50.8),
    "2 × 1 in": Paper(50.8, 25.4),
}
DEFAULT_PAPER = next(iter(PAPERS))
REGIONS = [
    "Auto fit",
    "Whole page",
    "Top half",
    "Bottom half",
    "Left half",
    "Right half",
    "Top left",
    "Top right",
    "Bottom left",
    "Bottom right",
]
DEFAULT = ("Auto fit", False)
PDF_ERRORS = (OSError, ValueError, subprocess.SubprocessError)


def page_count(pdf):
    info = subprocess.check_output(
        ["/usr/bin/pdfinfo", "-"],
        input=pdf,
        env=dict(os.environ, LC_ALL="C"),
        timeout=15,
        stderr=subprocess.PIPE,
    )
    pages = re.search(rb"^Pages:\s+(\d+)", info, re.MULTILINE)
    if not pages or not int(pages[1]):
        raise ValueError("Could not read the PDF page count.")
    return int(pages[1])


def render_pdf(pdf, page):
    data = subprocess.check_output(
        [
            "/usr/bin/pdftoppm",
            "-f",
            str(page),
            "-l",
            str(page),
            "-singlefile",
            "-scale-to",
            "2600",
            "-gray",
            "-",
        ],
        input=pdf,
        timeout=30,
        stderr=subprocess.PIPE,
    )
    with Image.open(io.BytesIO(data)) as image:
        return image.copy()


def layout(image, region, flipped, paper):
    width, height = paper.dots
    # Measure the artwork before rotating. A landscape slip can occupy the
    # top of an otherwise blank portrait sheet.
    if region == "Auto fit":
        box = image.point(lambda p: 255 if p < 230 else 0).getbbox()
        if box is None:
            return None, 0
        cropped = image.crop(box)
    else:
        w, h = image.size
        left = w // 2 if "right" in region.lower() else 0
        right = w // 2 if "left" in region.lower() else w
        top = h // 2 if "Bottom" in region else 0
        bottom = h // 2 if "Top" in region else h
        cropped = image.crop((left, top, right, bottom))

    angle = 90 if (cropped.width - cropped.height) * (width - height) < 0 else 0
    if flipped:
        angle += 180
    if angle:
        cropped = cropped.rotate(angle, expand=True)
    margin = min(20, min(width, height) // 40) if region == "Auto fit" else 8
    fitted = ImageOps.contain(
        cropped, (width - 2 * margin, height - 2 * margin), Image.Resampling.LANCZOS
    )
    label = Image.new("L", (width, height), 255)
    label.paste(fitted, ((width - fitted.width) // 2, (height - fitted.height) // 2))
    mono = label.point(lambda p: 255 if p >= 160 else 0, "1")
    if mono.getextrema()[0] == 255:
        return None, angle
    return mono, angle


def bitmap_blocks(ink, x=0, y=0):
    """Split the packed raster into disjoint byte-aligned blocks, skipping white space."""
    bounds = ink.getbbox()
    if bounds is None:
        return b""
    x += bounds[0]
    y += bounds[1]
    ink = ink.crop(bounds)
    w, h = ink.size
    header = f"BITMAP {x * 8},{y},{w},{h},1,".encode("ascii")
    whole = header + ImageOps.invert(ink).tobytes() + b"\r\n"
    if w * h < 512:
        return whole
    # Keep solid areas together. Split long edges to isolate margins and gaps.
    if w * 8 > h:
        dx, dy = w // 2, 0
        first = ink.crop((0, 0, dx, h))
    else:
        dx, dy = 0, h // 2
        first = ink.crop((0, 0, w, dy))
    second = ink.crop((dx, dy, w, h))
    parts = bitmap_blocks(first, x, y) + bitmap_blocks(second, x + dx, y + dy)
    return parts if len(parts) + 64 < len(whole) else whole


def print_data(label, paper):
    width, height = paper.dots
    if label.mode != "1" or label.size != (width, height):
        raise ValueError("Expected a monochrome shipping label.")
    # Each pixel of 'packed' represents one byte (eight horizontal dots).
    packed = Image.frombytes("L", (width // 8, height), label.tobytes())
    blocks = bitmap_blocks(ImageOps.invert(packed))
    setup = f"\r\nSIZE {paper.width:g} mm,{paper.height:g} mm\r\nCLS\r\n".encode(
        "ascii"
    )
    return setup + blocks + b"PRINT 1,1\r\n"


def send_label(link, data):
    # RFCOMM handles flow control. On Linux Bluetooth sockets TIOCOUTQ
    # returns available send space. Wait only while bytes are queued.
    capacity = link.getsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF)
    link.sendall(data)
    free = array("i", [0])
    deadline = time.monotonic() + 15
    while True:
        fcntl.ioctl(link, termios.TIOCOUTQ, free, True)
        if free[0] >= capacity:
            return
        if time.monotonic() >= deadline:
            raise TimeoutError("Bluetooth send queue stalled")
        time.sleep(0.01)


def send_job(pdf, pages, settings, stop, report, address, paper):
    if not MAC.fullmatch(address):
        raise ValueError("Select a Bluetooth printer first.")
    # Render every selected page before using paper. Large batches spill to
    # an anonymous temporary file instead of retaining full page images.
    entries = []
    with SpooledTemporaryFile(max_size=8 * 1024 * 1024) as spool:
        for page in pages:
            if stop.is_set():
                return "Canceled before printing."
            report(f"Preparing page {page}…")
            try:
                label, _ = layout(
                    render_pdf(pdf, page), *settings.get(page, DEFAULT), paper
                )
                if label is not None:
                    data = print_data(label, paper)
                    entries.append((page, spool.write(data)))
            except PDF_ERRORS:
                return f"Could not prepare page {page}. No labels sent."
        if not entries:
            return "The selected pages are blank. No labels sent."
        if stop.is_set():
            return "Canceled before printing."
        spool.seek(0)
        report(f"Connecting to {address}…")
        lock = (
            Path(GLib.get_user_runtime_dir())
            / f"bluetooth-label-printer-{address}.lock"
        )
        sent = 0
        page = None
        try:
            with lock.open("a") as handle:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return "Another window is printing. Wait for it to finish."
                with socket.socket(
                    socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM
                ) as link:
                    link.settimeout(15)
                    link.connect((address, CHANNEL))
                    for page, size in entries:
                        if stop.is_set():
                            return f"Stopped after {sent} of {len(entries)} labels. Next page: {page}."
                        report(
                            f"Sending label {sent + 1} of {len(entries)}  •  PDF page {page}"
                        )
                        data = spool.read(size)
                        if len(data) != size:
                            raise OSError("Could not read the prepared label")
                        # Finish the current raster before honoring a stop request.
                        send_label(link, data)
                        sent += 1
        except OSError as error:
            if page is None:
                return f"Could not connect. Check Bluetooth and close FlashLabel Pro on your phone. {error}"
            return (
                f"Interrupted on page {page} after {sent} complete labels. "
                f"Check the paper before retrying. {error}"
            )
    skipped = len(pages) - sent
    message = f"Sent {sent} label{'s' if sent != 1 else ''} to {address}."
    if skipped:
        message += f" Skipped {skipped} blank page{'s' if skipped != 1 else ''}."
    return message


def preferences():
    try:
        values = json.loads(CONFIG.read_text())
        address, paper = values["address"], values["paper"]
        if isinstance(address, str) and MAC.fullmatch(address) and paper in PAPERS:
            return address, paper
    except (ValueError, OSError, TypeError, KeyError):
        pass
    return "", DEFAULT_PAPER


def save_preferences(address, paper):
    CONFIG.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with NamedTemporaryFile("w", dir=CONFIG.parent, delete=False) as temp:
        json.dump({"address": address, "paper": paper}, temp)
    Path(temp.name).replace(CONFIG)


def printer_candidates(objects):
    printers = {}
    for interfaces in objects.values():
        device = interfaces.get("org.bluez.Device1", {})
        address = device.get("Address", "").upper()
        name = device.get("Name") or device.get("Alias", "")
        if not MAC.fullmatch(address) or name.upper().endswith("-LE"):
            continue
        if device.get("AddressType") == "random":
            continue
        if device.get("Icon") == "printer" or re.search(
            "Y813BT|KNAON|NULLTONEX", name, re.IGNORECASE
        ):
            printers[address] = name or "Printer"
    return printers


def discover():
    bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)

    def call(path, interface, method):
        return bus.call_sync(
            "org.bluez",
            path,
            interface,
            method,
            None,
            None,
            Gio.DBusCallFlags.NONE,
            10000,
            None,
        ).unpack()

    def objects():
        return call("/", "org.freedesktop.DBus.ObjectManager", "GetManagedObjects")[0]

    current = objects()
    adapter = next(
        (
            path
            for path, interfaces in current.items()
            if interfaces.get("org.bluez.Adapter1", {}).get("Powered")
        ),
        None,
    )
    if not adapter:
        raise OSError("Turn on Bluetooth, then click Scan.")
    call(adapter, "org.bluez.Adapter1", "StartDiscovery")
    try:
        time.sleep(7)
        return printer_candidates(objects())
    finally:
        call(adapter, "org.bluez.Adapter1", "StopDiscovery")


class LabelWindow(Gtk.Window):
    def __init__(self):
        super().__init__(title="Bluetooth Label Printer")
        self.set_icon_name("printer")
        self.set_default_size(640, 700)
        self.connect("destroy", Gtk.main_quit)
        self.connect("delete-event", lambda *_: self.sending)
        self.pdf = self.source = self.label = None
        self.settings = {}
        self.count = 0
        self.sending = self.loading = self.scanning = False
        self.stop = Event()
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, margin=14)
        self.add(root)
        header = Gtk.HeaderBar(title="Bluetooth Label Printer", show_close_button=True)
        self.set_titlebar(header)
        self.choose = Gtk.Button(label="Open PDF…")
        self.choose.connect("clicked", self.open_file)
        header.pack_start(self.choose)
        self.print_button = Gtk.Button(label="Print all")
        self.print_button.get_style_context().add_class("suggested-action")
        self.print_button.connect("clicked", self.start_print, True)
        header.pack_end(self.print_button)
        saved_address, saved_paper = preferences()
        self.devices = Gtk.Box(spacing=8)
        root.pack_start(self.devices, False, False, 0)
        self.printers = Gtk.ComboBoxText.new_with_entry()
        entry = self.printers.get_child()
        entry.set_placeholder_text("Bluetooth address")
        entry.set_text(saved_address)
        entry.set_tooltip_text(
            "Select a discovered printer or type its Bluetooth address."
        )
        self.devices.pack_start(self.printers, True, True, 0)
        self.refresh = Gtk.Button(label="Scan")
        self.refresh.connect("clicked", self.scan)
        self.devices.pack_start(self.refresh, False, False, 0)
        self.paper = Gtk.ComboBoxText()
        for name in PAPERS:
            self.paper.append_text(name)
        self.paper.set_active(list(PAPERS).index(saved_paper))
        self.devices.pack_start(self.paper, False, False, 0)

        self.name = Gtk.Label(label="Open a PDF to preview its labels.")
        self.name.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
        root.pack_start(self.name, False, False, 0)
        self.controls = Gtk.Box(spacing=8)
        root.pack_start(self.controls, False, False, 0)
        self.controls.pack_start(Gtk.Label(label="Page"), False, False, 0)
        self.page = Gtk.SpinButton.new_with_range(1, 1, 1)
        self.page.set_numeric(True)
        self.page.connect("value-changed", self.load_page)
        self.controls.pack_start(self.page, False, False, 0)
        self.total = Gtk.Label(label="of 1")
        self.controls.pack_start(self.total, False, False, 0)
        self.region = Gtk.ComboBoxText()
        for name in REGIONS:
            self.region.append_text(name)
        self.region.set_active(0)
        self.region.connect("changed", self.preview)
        self.controls.pack_start(self.region, True, True, 0)
        self.flip = Gtk.ToggleButton(label="Flip 180°")
        self.flip.connect("toggled", self.preview)
        self.controls.pack_start(self.flip, False, False, 0)
        self.image = Gtk.Image.new_from_icon_name(
            "document-open-symbolic", Gtk.IconSize.DIALOG
        )
        root.pack_start(self.image, True, True, 0)
        self.status = Gtk.Label(
            label="Choose a printer or enter its Bluetooth address."
        )
        self.status.set_line_wrap(True)
        self.status.set_max_width_chars(55)
        self.status.set_justify(Gtk.Justification.CENTER)
        root.pack_start(self.status, False, False, 0)
        self.current = Gtk.Button(label="Print this page only", halign=Gtk.Align.CENTER)
        self.current.connect("clicked", self.start_print, False)
        self.current.set_no_show_all(True)
        root.pack_start(self.current, False, False, 0)
        self.cancel = Gtk.Button(
            label="Stop after current label", halign=Gtk.Align.CENTER
        )
        self.cancel.connect("clicked", self.request_stop)
        self.cancel.set_no_show_all(True)
        root.pack_start(self.cancel, False, False, 0)
        self.printers.get_child().connect("changed", self.update_controls)
        self.paper.connect("changed", self.preview)
        self.update_controls()
        if not saved_address:
            self.scan()

    def paper_size(self):
        return PAPERS[self.paper.get_active_text()]

    def address(self):
        text = self.printers.get_child().get_text().strip().upper()
        return text.split()[-1] if text else ""

    def scan(self, *_):
        if self.scanning or self.sending:
            return
        self.scanning = True
        self.refresh.set_label("Scanning…")
        self.update_controls()

        def run():
            try:
                result = discover()
                GLib.idle_add(self.found, result, "")
            except (GLib.Error, OSError) as error:
                GLib.idle_add(self.found, {}, str(error))

        Thread(target=run, daemon=True).start()

    def found(self, printers, error):
        previous = self.address()
        self.printers.remove_all()
        for address, name in sorted(printers.items()):
            self.printers.append(address, f"{name}  {address}")
        if previous in printers:
            self.printers.set_active_id(previous)
        elif previous:
            self.printers.get_child().set_text(previous)
        elif len(printers) == 1:
            self.printers.set_active(0)
        else:
            self.printers.get_child().set_text("")
        self.scanning = False
        self.refresh.set_label("Scan")
        self.update_controls()
        if error:
            self.status.set_text(error)
        elif not printers:
            self.status.set_text(
                "No printer found. Turn it on and scan again, or enter its Bluetooth address."
            )
        elif self.address() not in printers:
            self.status.set_text("Choose a printer from the list.")
        elif self.pdf is None:
            self.status.set_text("Choose a PDF and check the paper size.")

    def update_controls(self, *_):
        self.devices.set_sensitive(not self.sending and not self.scanning)
        can_send = bool(MAC.fullmatch(self.address())) and not self.scanning
        ready = self.pdf is not None and not self.sending
        self.choose.set_sensitive(not self.sending)
        self.controls.set_sensitive(ready)
        self.print_button.set_sensitive(
            can_send and ready and (self.count > 1 or self.label is not None)
        )
        self.current.set_visible(self.count > 1 and not self.sending)
        self.current.set_sensitive(can_send and ready and self.label is not None)
        self.cancel.set_visible(self.sending)
        self.cancel.set_sensitive(not self.stop.is_set())

    def open_file(self, *_):
        dialog = Gtk.FileChooserNative.new(
            "Open a PDF", self, Gtk.FileChooserAction.OPEN, "Open", "Cancel"
        )
        pdf = Gtk.FileFilter()
        pdf.set_name("PDF files")
        pdf.add_mime_type("application/pdf")
        dialog.add_filter(pdf)
        if dialog.run() == Gtk.ResponseType.ACCEPT:
            self.open_pdf(Path(dialog.get_filename()))
        dialog.destroy()

    def open_pdf(self, path):
        if self.sending:
            return
        self.pdf = self.source = self.label = None
        self.settings.clear()
        self.count = 0
        self.image.clear()
        self.name.set_text(path.name)
        self.total.set_text("of 0")
        self.print_button.set_label("Print all")
        self.update_controls()
        try:
            # Keep previews and printing on the same revision of the file.
            pdf = path.read_bytes()
            self.count = page_count(pdf)
        except PDF_ERRORS:
            self.status.set_text(
                "Could not open this PDF. Choose an unlocked PDF file."
            )
            return
        self.page.set_range(1, self.count)
        self.page.set_value(1)
        self.total.set_text(f"of {self.count}")
        self.print_button.set_label(
            f"Print all {self.count}" if self.count > 1 else "Print label"
        )
        self.pdf = pdf
        self.load_page()

    def load_page(self, *_):
        if self.pdf is None or self.sending:
            return
        self.source = self.label = None
        self.image.clear()
        page = self.page.get_value_as_int()
        region, flipped = self.settings.get(page, DEFAULT)
        self.loading = True
        self.region.set_active(REGIONS.index(region))
        self.flip.set_active(flipped)
        self.loading = False
        try:
            self.source = render_pdf(self.pdf, page)
        except PDF_ERRORS:
            self.status.set_text(f"Could not render page {page}.")
            self.update_controls()
            return
        self.preview()

    def preview(self, *_):
        if self.loading or self.source is None or self.sending:
            return
        choice = (self.region.get_active_text(), self.flip.get_active())
        self.settings[self.page.get_value_as_int()] = choice
        self.label, angle = layout(self.source, *choice, self.paper_size())
        self.update_controls()
        if self.label is None:
            self.image.clear()
            self.status.set_text("This area is blank and will be skipped.")
            return
        thumb = ImageOps.contain(
            self.label.convert("RGB"), (380, 420), Image.Resampling.LANCZOS
        )
        pixbuf = GdkPixbuf.Pixbuf.new_from_bytes(
            GLib.Bytes.new(thumb.tobytes()),
            GdkPixbuf.Colorspace.RGB,
            False,
            8,
            thumb.width,
            thumb.height,
            thumb.width * 3,
        )
        self.image.set_from_pixbuf(pixbuf)
        orientation = "Upright" if angle == 0 else f"Rotated {angle}°"
        self.status.set_text(
            f"{choice[0]}  •  {orientation}  •  Page {self.page.get_value_as_int()} of {self.count}"
        )

    def request_stop(self, *_):
        self.stop.set()
        self.cancel.set_sensitive(False)
        self.status.set_text("Stopping after the current label…")

    def progress(self, message):
        if not self.stop.is_set():
            self.status.set_text(message)
        return False

    def start_print(self, button, all_pages):
        if self.sending or self.pdf is None:
            return
        pages = (
            range(1, self.count + 1) if all_pages else [self.page.get_value_as_int()]
        )
        address = self.address()
        if self.scanning or not MAC.fullmatch(address):
            return
        paper_name = self.paper.get_active_text()
        paper = PAPERS[paper_name]
        settings = self.settings.copy()
        self.stop.clear()
        self.sending = True
        self.update_controls()
        self.status.set_text("Preparing labels…")

        def transmit():
            try:
                message = send_job(
                    self.pdf,
                    pages,
                    settings,
                    self.stop,
                    lambda text: GLib.idle_add(self.progress, text),
                    address,
                    paper,
                )
                if message.startswith("Sent "):
                    try:
                        save_preferences(address, paper_name)
                    except OSError:
                        message += " Could not save preferences."
            except Exception as error:
                message = f"Printing stopped. Check the paper before retrying. {error}"
            GLib.idle_add(self.finish, message)

        Thread(target=transmit, daemon=True).start()

    def finish(self, message):
        self.sending = False
        self.update_controls()
        self.status.set_text(message)
        return False


if __name__ == "__main__":
    window = LabelWindow()
    window.show_all()
    if len(sys.argv) == 2:
        window.open_pdf(Path(sys.argv[1]).resolve())
    Gtk.main()
