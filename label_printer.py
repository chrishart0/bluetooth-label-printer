#!/usr/bin/python3
"""Preview and print PDF pages on a Y813BT over Bluetooth or USB."""

import contextlib
import errno
import select
import wired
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
gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gdk, GdkPixbuf, Gio, GLib, Gtk, Pango  # noqa: E402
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
    if isinstance(link, (wired.Direct, wired.Queue)):
        link.send(data)
        return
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


def controller_generation():
    # rfkill's sequence number changes when the PCIe driver is reloaded.
    try:
        return tuple(
            sorted(str(p) for p in Path("/sys/class/bluetooth").glob("hci*/rfkill*"))
        )
    except OSError:
        return ()


def preferences():
    try:
        values = json.loads(CONFIG.read_text())
        address, paper = values["address"], values["paper"]
        if (
            isinstance(address, str)
            and (not address or MAC.fullmatch(address))
            and paper in PAPERS
        ):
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


def discover(cancel=None, seconds=7):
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
        (cancel or Event()).wait(seconds)
        return printer_candidates(objects())
    finally:
        call(adapter, "org.bluez.Adapter1", "StopDiscovery")


def scan_for_printer(cancel, seconds):
    try:
        discover(cancel, seconds)
    except (OSError, GLib.Error):
        cancel.wait(1)


class MissingPrinter(OSError):
    pass


def connect_with_retry(connection, cancel, progress):
    # Only connection setup may be attempted again. This function never sends data.
    for attempt in range(1, 4):
        if cancel.is_set():
            return
        progress(f"Connecting to Y813BT  •  Attempt {attempt} of 3")
        try:
            connection.connect()
            if cancel.is_set():
                connection.close()
            return
        except OSError as exc:
            if cancel.is_set():
                return
            if "Another window" in str(exc):
                raise
            if (
                exc.errno
                in (errno.ENETDOWN, errno.EAFNOSUPPORT, errno.EACCES, errno.EPERM)
                or attempt == 3
            ):
                raise
            progress("Searching for Y813BT… Wake the printer and close the phone app.")
            scan_for_printer(cancel, attempt * 2 + 1)


class PrinterLink:
    """Keep a single transport locked for the full batch."""

    def __init__(self):
        self.address = ""
        self.link = None
        self.guard = None

    @property
    def is_usb(self):
        return isinstance(self.link, (wired.Direct, wired.Queue))

    def connect_usb(self, selected=None):
        self.close()
        if not wired.signature():
            raise wired.USBError("Plug in the powered printer with a USB data cable.")
        guard = (
            Path(GLib.get_user_runtime_dir()) / "bluetooth-label-printer.lock"
        ).open("a")
        try:
            try:
                fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise wired.USBError("Another window is using the printer.") from None
            self.link = wired.open_usb(selected)
            self.guard = guard
        except BaseException:
            guard.close()
            raise

    def alive(self):
        if self.is_usb:
            if self.link.alive():
                return True
            self.close()
            return False
        if self.link is None:
            return False
        poll = select.poll()
        poll.register(self.link, select.POLLERR | select.POLLHUP | select.POLLNVAL)
        if poll.poll(0):
            self.close()
            return False
        return True

    def close(self):
        link, self.link = self.link, None
        guard, self.guard = self.guard, None
        if link is not None:
            link.close()
        if guard is not None:
            guard.close()

    def connect(self):
        if not MAC.fullmatch(self.address):
            raise MissingPrinter("Choose a Bluetooth printer first.")
        self.close()
        lock = Path(GLib.get_user_runtime_dir()) / "bluetooth-label-printer.lock"
        with contextlib.ExitStack() as stack:
            guard = stack.enter_context(lock.open("a"))
            try:
                fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise OSError("Another window is using the printer.") from None
            link = stack.enter_context(
                socket.socket(
                    socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM
                )
            )
            link.settimeout(15)
            link.connect((self.address, CHANNEL))
            self.guard, self.link = guard, link
            stack.pop_all()


def send_job(pdf, pages, settings, stop, report, connection, paper):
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
        sent = 0
        page = None
        try:
            if not connection.alive():
                return "Connection lost. No labels sent. Reconnect to retry."
            link = connection.link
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
            connection.close()
            if page is None:
                return f"Could not connect to the printer. {error}"
            return (
                f"Interrupted on page {page} after {sent} complete labels. "
                f"Check the paper before retrying. {error}"
            )
    skipped = len(pages) - sent
    message = f"Sent {sent} label{'s' if sent != 1 else ''} to Y813BT."
    if skipped:
        message += f" Skipped {skipped} blank page{'s' if skipped != 1 else ''}."
    return message


ASSETS = Path(__file__).resolve().parent / "assets"


def style(widget, *classes):
    for name in classes:
        widget.get_style_context().add_class(name)
    return widget


def text_label(text, cls="muted", x=0):
    return style(Gtk.Label(label=text, xalign=x), cls)


def box(vertical=False, gap=0, **kw):
    return Gtk.Box(
        orientation=Gtk.Orientation.VERTICAL
        if vertical
        else Gtk.Orientation.HORIZONTAL,
        spacing=gap,
        **kw,
    )


def add(row, widget, expand=False):
    row.pack_start(widget, expand, expand, 0)
    return widget


def art(filename, size):
    image = Gtk.Image.new_from_gicon(
        Gio.FileIcon.new(Gio.File.new_for_path(str(ASSETS / (filename + ".svg")))),
        Gtk.IconSize.DIALOG,
    )
    image.set_pixel_size(size)
    return image


def symbol(name, size=16):
    image = Gtk.Image.new_from_icon_name(name + "-symbolic", Gtk.IconSize.BUTTON)
    image.set_pixel_size(size)
    return image


def button(caption, icon, tip, *classes):
    btn = style(Gtk.Button(), *classes)
    if caption:
        btn.set_label(caption)
    else:
        style(btn, "iconbtn")
    if icon:
        btn.set_image(symbol(icon))
        btn.set_always_show_image(True)
    btn.set_tooltip_text(tip)
    btn.get_accessible().set_name(caption or tip)
    return btn


def dynamic(widget):
    widget.show_all()
    widget.set_no_show_all(True)
    widget.hide()
    return widget


class LabelWindow(Gtk.ApplicationWindow):
    def __init__(self, app=None):
        super().__init__(application=app, title="Y813BT Label Printer")
        self.set_icon_from_file(str(ASSETS / "y813bt.svg"))
        style(self, "labelapp")
        css = Gtk.CssProvider()
        css.load_from_path(str(ASSETS / "style.css"))
        Gtk.StyleContext.add_provider_for_screen(
            self.get_screen(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )
        self.set_default_size(730, 550)
        self.connect("delete-event", lambda *_: self.sending)
        self.connect("key-press-event", self.key_press)
        self.pdf = self.source = self.label = None
        self.count = 0
        self.settings = {}
        self.sending = self.loading = False
        self.stop = Event()
        self.fit_source = 0
        self.zoom_level = 1.0
        self.drawn = None
        root = style(box(True), "shell")
        self.add(root)
        header = Gtk.HeaderBar(show_close_button=True)
        header.set_custom_title(Gtk.Label(label=""))
        self.set_titlebar(header)
        brand = box(gap=10)
        add(brand, art("y813bt", 28))
        add(brand, text_label("Label Printer", "brand"))
        header.pack_start(brand)
        self.choose = dynamic(
            button("Open PDF", "document-open", "Open another PDF  ·  Ctrl+O", "subtle")
        )
        self.choose.connect("clicked", self.open_file)
        header.pack_end(self.choose)
        self.setup_connection(root)

        self.welcome = style(box(True, margin=22), "welcome")
        add(root, self.welcome, True)
        hero = add(
            self.welcome,
            box(
                True,
                halign=Gtk.Align.CENTER,
                valign=Gtk.Align.CENTER,
                margin_top=16,
                margin_bottom=22,
            ),
            True,
        )
        picture = add(hero, Gtk.Image.new_from_file(str(ASSETS / "labels.svg")))
        picture.set_margin_bottom(12)
        title = add(hero, text_label("Drop a PDF here", "hero", 0.5))
        title.set_margin_bottom(7)
        self.lead = add(
            hero,
            text_label(
                "Preview and print shipping labels or packing slips.", "lead", 0.5
            ),
        )
        self.lead.set_margin_bottom(22)
        self.browse = button(
            "Open PDF", "document-open", "Choose a PDF  ·  Ctrl+O", "primary"
        )
        self.browse.set_halign(Gtk.Align.CENTER)
        self.browse.connect("clicked", self.open_file)
        add(hero, self.browse)
        self.content = add(root, box(), True)
        self.workspace = style(box(True), "workspace")
        add(self.content, self.workspace, True)
        self.scroller = Gtk.ScrolledWindow()
        self.scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        self.scroller.set_min_content_width(340)
        self.scroller.set_min_content_height(300)
        self.scroller.set_shadow_type(Gtk.ShadowType.NONE)
        add(self.workspace, self.scroller, True)
        self.image = style(
            Gtk.Image(halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER, margin=24),
            "paper",
        )
        self.scroller.add(self.image)
        self.scroller.get_child().set_shadow_type(Gtk.ShadowType.NONE)
        self.scroller.connect("size-allocate", self.resize_preview)
        toolbar = add(
            self.workspace, box(gap=6, halign=Gtk.Align.CENTER, margin_bottom=15)
        )
        self.minus = add(toolbar, button(None, "zoom-out", "Zoom out", "subtle"))
        self.fit = add(
            toolbar,
            button(
                "Fit", "zoom-fit-best", "Fit the whole label in the preview", "subtle"
            ),
        )
        self.plus = add(toolbar, button(None, "zoom-in", "Zoom in", "subtle"))
        self.minus.connect("clicked", self.zoom, -1)
        self.plus.connect("clicked", self.zoom, 1)
        self.fit.connect("clicked", self.zoom, 0)

        side = style(box(True, gap=15), "sidebar")
        side.set_size_request(264, -1)
        add(self.content, side)
        add(side, text_label("DOCUMENT", "eyebrow"))
        doc = add(side, box(gap=9))
        add(
            doc,
            symbol("application-pdf", 20)
            if Gtk.IconTheme.get_default().has_icon("application-pdf-symbolic")
            else symbol("x-office-document", 18),
        )
        self.name = add(doc, text_label("", "filetitle"), True)
        self.name.set_width_chars(15)
        self.name.set_max_width_chars(20)
        self.name.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
        self.controls = add(side, box(True, gap=15))
        page_row = add(self.controls, box(gap=8))
        add(page_row, text_label("Page", "regiontitle"), True)
        self.page = Gtk.SpinButton.new_with_range(1, 1, 1)
        self.page.set_numeric(True)
        self.page.set_width_chars(3)
        self.page.set_alignment(0.5)
        self.page.set_tooltip_text("Page number  ·  Page Up / Page Down")
        self.page.connect("value-changed", self.load_page)
        add(page_row, self.page)
        self.total = add(page_row, text_label("of 1"))
        add(self.controls, style(Gtk.Separator(), "line"))
        add(self.controls, text_label("LAYOUT", "eyebrow"))
        crop = add(self.controls, box(True, gap=7))
        add(crop, text_label("Label area", "regiontitle"))
        self.region = add(crop, Gtk.ComboBoxText())
        for name in REGIONS:
            self.region.append_text(name)
        self.region.set_active(0)
        self.region.connect("changed", self.preview)
        self.region.set_tooltip_text(
            "Auto fit trims empty margins and rotates each page to fit."
        )
        self.flip = style(Gtk.ToggleButton(label="Flip 180°"), "rotate")
        self.flip.set_image(symbol("object-rotate-right"))
        self.flip.set_always_show_image(True)
        self.flip.connect("toggled", self.preview)
        add(self.controls, self.flip)
        self.orientation_row = add(self.controls, box(gap=8))
        add(self.orientation_row, text_label("Orientation", "secondarytext"), True)
        self.orientation = add(self.orientation_row, text_label("Upright", "notice"))
        self.status = add(side, text_label("", "notice"))
        self.status.set_line_wrap(True)
        self.status.set_max_width_chars(26)
        self.status.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.status.set_selectable(True)
        self.status.set_no_show_all(True)
        self.status.connect(
            "notify::label", lambda w, p: w.set_visible(bool(w.get_text()))
        )
        self.meter = add(side, dynamic(Gtk.ProgressBar()))
        add(side, box(), True)
        actions = add(side, box(True, gap=9))
        self.print_button = add(
            actions,
            button(
                "Print all", "printer", "Print all nonblank pages  ·  Ctrl+P", "primary"
            ),
        )
        self.print_button.connect("clicked", self.start_print, True)
        self.current = add(
            actions,
            dynamic(button("Print this page", None, "Print only the page on screen")),
        )
        self.current.connect("clicked", self.start_print, False)
        self.cancel = add(
            actions,
            dynamic(
                button(
                    "Stop after this label",
                    "process-stop",
                    "Finish this label, then stop",
                    "stop",
                )
            ),
        )
        self.cancel.connect("clicked", self.request_stop)
        dynamic(self.content)

        footer = add(root, style(box(gap=9), "footer"))
        add(
            footer,
            symbol("paper", 15)
            if Gtk.IconTheme.get_default().has_icon("paper-symbolic")
            else symbol("document-page-setup", 15),
        )
        self.paper = add(footer, Gtk.ComboBoxText())
        for key in PAPERS:
            self.paper.append_text(key)
        self.paper.set_active(list(PAPERS).index(self.saved_paper))
        self.paper.set_tooltip_text("Choose the label size loaded in your printer")
        self.paper.get_accessible().set_name("Label size")
        self.paper.connect("changed", self.paper_changed)
        add(footer, text_label("·", "small"))
        add(footer, text_label("203 dpi", "small"))
        add(footer, box(), True)
        self.transport_icon = add(footer, symbol("bluetooth-active", 15))
        self.transport_label = add(footer, text_label("Automatic", "small"))
        self.update_transport_label()
        self.drag_dest_set(Gtk.DestDefaults.ALL, [], Gdk.DragAction.COPY)
        self.drag_dest_add_uri_targets()
        self.connect("drag-data-received", self.dropped)
        self.connect("drag-motion", self.drag_motion)
        self.connect("drag-leave", self.drag_leave)
        self.update_controls()

    def setup_connection(self, root):
        self.connection = PrinterLink()
        self.connection.address, self.saved_paper = preferences()
        self.picking = False
        self.usb_seen = wired.signature()
        self.usb_choice = None
        self.mode_changed = False
        self.usb_options = {}
        self.usb_failed = False
        self.cancel_connect = Event()
        self.adapter_id = controller_generation()
        self.want_connection = self.pending_print = self.connecting = self.attempted = (
            self.closed
        ) = False
        self.connect("destroy", self.shutdown)
        panel = add(root, style(box(gap=13), "printerbar"))
        add(panel, art("printer", 48))
        details = add(panel, box(True, gap=4, valign=Gtk.Align.CENTER), True)
        add(details, text_label("Y813BT", "device"))
        line = add(details, box(gap=6))
        self.indicator = add(line, Gtk.Label())
        self.state = add(line, text_label("", "state"))
        self.state.set_tooltip_text("Bluetooth Classic  •  " + self.connection.address)
        self.detail = add(details, text_label("", "small"))
        self.detail.set_no_show_all(True)
        self.detail.connect(
            "notify::label", lambda w, _: w.set_visible(bool(w.get_text()))
        )
        self.detail.set_ellipsize(Pango.EllipsizeMode.END)
        self.detail.set_lines(2)
        self.detail.set_max_width_chars(38)
        self.detail.set_line_wrap(True)
        self.detail.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.mode = Gtk.ComboBoxText()
        for key, label in [("auto", "Auto"), ("usb", "USB"), ("bt", "Bluetooth")]:
            self.mode.append(key, label)
        self.mode.set_active_id("auto")
        self.mode.set_valign(Gtk.Align.CENTER)
        self.mode.get_accessible().set_name("Printer connection")
        self.mode.set_tooltip_text(
            "Auto prefers a connected Y813BT USB printer and otherwise uses Bluetooth."
        )
        self.mode.connect("changed", self.change_mode)
        self.devices = add(
            panel,
            button(
                None, "bluetooth-active", "Find or change Bluetooth printer", "subtle"
            ),
        )
        self.devices.set_valign(Gtk.Align.CENTER)
        self.devices.connect("clicked", self.choose_bluetooth)
        add(panel, self.mode)
        self.help_button = add(
            panel,
            dynamic(button(None, "help-about", "Bluetooth connection help", "subtle")),
        )
        self.help_button.set_valign(Gtk.Align.CENTER)
        self.help_button.connect("clicked", self.connection_help)
        self.retry = add(
            panel, button("Connect", "view-refresh", "Connect to the saved Y813BT")
        )
        self.retry.set_valign(Gtk.Align.CENTER)
        self.retry.connect("clicked", self.toggle_connection)
        self.disconnect_button = add(
            panel,
            dynamic(
                button(
                    None, "system-shutdown", "Disconnect from this printer", "subtle"
                )
            ),
        )
        self.disconnect_button.set_valign(Gtk.Align.CENTER)
        self.disconnect_button.connect("clicked", self.disconnect_printer)
        self.show_state("Disconnected", "")
        self.monitor_id = GLib.timeout_add(850, self.monitor)

    def drag_motion(self, *_):
        if not self.sending and not self.pending_print:
            for area in (self.welcome, self.workspace):
                area.get_style_context().add_class("over")
        return False

    def drag_leave(self, *_):
        for area in (self.welcome, self.workspace):
            area.get_style_context().remove_class("over")

    def dropped(self, widget, context, x, y, data, info, stamp):
        self.drag_leave()
        if self.sending or self.pending_print:
            return
        paths = [
            Gio.File.new_for_uri(uri).get_path() for uri in (data.get_uris() or [])
        ]
        if len(paths) != 1 or not paths[0] or Path(paths[0]).suffix.lower() != ".pdf":
            self.feedback("Drop one PDF file at a time.")
            return
        self.open_pdf(Path(paths[0]))

    def feedback(self, message):
        target = self.lead if self.pdf is None else self.status
        target.set_text(message)
        style(target, "alert")

    def key_press(self, widget, event):
        if event.state & Gdk.ModifierType.CONTROL_MASK:
            if event.keyval in (Gdk.KEY_o, Gdk.KEY_O) and self.choose.get_sensitive():
                self.open_file()
                return True
            if (
                event.keyval in (Gdk.KEY_p, Gdk.KEY_P)
                and self.pdf
                and self.print_button.get_sensitive()
            ):
                self.start_print(None, True)
                return True
            if self.pdf and event.keyval in (
                Gdk.KEY_plus,
                Gdk.KEY_equal,
                Gdk.KEY_minus,
                Gdk.KEY_0,
            ):
                self.zoom(None, {Gdk.KEY_minus: -1, Gdk.KEY_0: 0}.get(event.keyval, 1))
                return True
        if (
            self.pdf
            and self.controls.get_sensitive()
            and event.keyval in (Gdk.KEY_Page_Up, Gdk.KEY_Page_Down)
        ):
            self.page.set_value(
                self.page.get_value() + (1 if event.keyval == Gdk.KEY_Page_Down else -1)
            )
            return True
        return False

    def zoom(self, button, direction):
        self.zoom_level = (
            1 if not direction else min(3, max(0.5, self.zoom_level + direction * 0.25))
        )
        self.draw_preview()

    def resize_preview(self, *_):
        if self.fit_source or self.label is None or self.closed:
            return
        self.fit_source = GLib.timeout_add(55, self.draw_preview)

    def draw_preview(self):
        if self.fit_source:
            GLib.source_remove(self.fit_source)
            self.fit_source = 0
        if self.closed or self.label is None:
            return False
        width = max(220, self.scroller.get_allocated_width() - 52)
        height = max(300, self.scroller.get_allocated_height() - 52)
        dots_x, dots_y = self.paper_size().dots
        scale = min(width / dots_x, height / dots_y) * self.zoom_level
        dims = (round(dots_x * scale), round(dots_y * scale))
        if self.drawn == (id(self.label), dims):
            return False
        self.drawn = (id(self.label), dims)
        self.minus.set_sensitive(self.zoom_level > 0.5)
        self.plus.set_sensitive(self.zoom_level < 3)
        self.fit.set_label("Fit" if self.zoom_level == 1 else f"{self.zoom_level:.0%}")
        thumb = self.label.convert("RGB").resize(dims, Image.Resampling.LANCZOS)
        pix = GdkPixbuf.Pixbuf.new_from_bytes(
            GLib.Bytes.new(thumb.tobytes()),
            GdkPixbuf.Colorspace.RGB,
            False,
            8,
            *dims,
            dims[0] * 3,
        )
        self.image.set_from_pixbuf(pix)
        return False

    def shutdown(self, *_):
        self.closed = True
        if self.fit_source:
            GLib.source_remove(self.fit_source)
            self.fit_source = 0
        self.cancel_connect.set()
        GLib.source_remove(self.monitor_id)
        self.connection.close()

    def show_state(self, state, detail):
        online = state == "Connected"
        color = {
            "Connected": "#6ee0b0",
            "Connecting…": "#e9c586",
            "Waiting for USB": "#e9c586",
            "Connection failed": "#ffac9b",
            "Connection lost": "#ffac9b",
        }.get(state, "#b8b9c7")
        self.indicator.set_markup(f'<span foreground="{color}" size="small">●</span>')
        self.state.set_markup(f'<span foreground="{color}">{state}</span>')
        self.retry.set_image(
            symbol("process-stop" if self.connecting else "view-refresh")
        )
        self.retry.set_tooltip_text(
            "Cancel connection"
            if self.connecting
            else "Reconnect to the saved printer"
            if online or self.attempted
            else "Connect to this printer"
        )
        if online or state == "Disconnected":
            detail = ""
        if online and not self.connection.is_usb and self.connection.address:
            detail = "Bluetooth  ·  " + self.connection.address[-5:]
        elif online and self.connection.is_usb:
            detail = "USB"
        app = self.get_application()
        if app and app.lookup_action("connection"):
            app.lookup_action("connection").set_state(GLib.Variant("s", state))
        self.detail.set_text(detail)
        if state != "Connection failed":
            self.detail.set_tooltip_text(None)
        self.retry.set_label(
            "Cancel"
            if self.connecting
            else ("Reconnect" if online or self.attempted else "Connect")
        )
        self.update_transport_label()
        self.disconnect_button.set_visible(online)
        self.help_button.set_visible(
            state in ("Connection failed", "Connection lost", "Waiting for USB")
        )
        self.retry.set_sensitive(not self.sending)
        self.disconnect_button.set_sensitive(not self.sending)

    def update_transport_label(self):
        if not hasattr(self, "transport_label"):
            return
        active = self.mode.get_active_id()
        usb = self.connection.is_usb or active == "usb"
        label = (
            "USB cable"
            if usb
            else "Bluetooth Classic"
            if self.connection.link is not None or active == "bt"
            else "Automatic"
        )
        icon = (
            "drive-removable-media-symbolic"
            if usb
            else "bluetooth-active-symbolic"
            if label == "Bluetooth Classic"
            else "network-transmit-receive-symbolic"
        )
        self.transport_icon.set_from_icon_name(icon, Gtk.IconSize.BUTTON)
        self.transport_icon.set_pixel_size(15)
        self.transport_label.set_text(label)
        app = self.get_application()
        if app and app.lookup_action("transport"):
            app.lookup_action("transport").set_state(
                GLib.Variant("s", label if self.connection.link else "Disconnected")
            )
        self.state.set_tooltip_text(
            "USB  •  Y813BT"
            if usb
            else "Bluetooth Classic  •  " + self.connection.address
        )
        self.help_button.set_tooltip_text(
            "USB connection help"
            if self.usb_failed or usb
            else "Bluetooth connection help"
        )

    def change_mode(self, *_):
        if self.sending or self.pending_print:
            return
        self.usb_choice = None
        self.usb_options = {}
        if self.connecting:
            self.mode_changed = True
            self.cancel_connect.set()
            self.detail.set_text("Switching connection…")
            return
        self.connect_printer()

    def paper_size(self):
        return PAPERS[self.paper.get_active_text()]

    def remember(self):
        try:
            save_preferences(self.connection.address, self.paper.get_active_text())
        except OSError:
            self.feedback("Could not save printer preferences.")

    def paper_changed(self, *_):
        self.remember()
        self.zoom_level = 1
        self.preview()

    def choose_bluetooth(self, *_):
        if self.connecting or self.sending or self.picking:
            return
        self.picking = True
        dlg = Gtk.Dialog(
            title="Choose a Bluetooth printer", transient_for=self, modal=True
        )
        dlg.add_button("Cancel", Gtk.ResponseType.CANCEL)
        accept = dlg.add_button("Connect", Gtk.ResponseType.OK)
        accept.get_style_context().add_class("suggested-action")
        body = dlg.get_content_area()
        body.set_border_width(18)
        body.set_spacing(12)
        body.add(
            Gtk.Label(
                label="Choose your Y813BT or enter its Bluetooth Classic address.",
                xalign=0,
            )
        )
        row = box(gap=8)
        body.add(row)
        devices = add(row, Gtk.ComboBoxText.new_with_entry(), True)
        entry = devices.get_child()
        entry.set_placeholder_text("Bluetooth address")
        entry.set_text(self.connection.address)
        refresh = add(row, Gtk.Button(label="Scan"))
        info = Gtk.Label(label="", xalign=0, wrap=True, max_width_chars=50)
        body.add(info)
        stop = Event()

        def selected():
            parts = entry.get_text().upper().split()
            return parts[-1] if parts else ""

        def changed(*_):
            accept.set_sensitive(bool(MAC.fullmatch(selected())))

        def results(printers, error):
            if stop.is_set():
                return False
            refresh.set_sensitive(True)
            previous = entry.get_text()
            devices.remove_all()
            for address, name in sorted(printers.items(), key=lambda item: item[1]):
                devices.append(address, f"{name}  {address}")
            entry.set_text(previous)
            if not previous and len(printers) == 1:
                devices.set_active(0)
            info.set_text(
                error
                or (
                    "Select the correct printer before connecting."
                    if printers
                    else "No printer found. Wake the printer and scan again."
                )
            )
            changed()
            return False

        def scan(*_):
            refresh.set_sensitive(False)
            info.set_text("Scanning for Bluetooth printers…")

            def work():
                try:
                    printers = discover(stop)
                    GLib.idle_add(results, printers, "")
                except (GLib.Error, OSError) as exc:
                    GLib.idle_add(results, {}, str(exc))

            Thread(target=work, daemon=True).start()

        entry.connect("changed", changed)
        refresh.connect("clicked", scan)
        changed()
        dlg.show_all()
        scan()
        result = dlg.run()
        address = selected()
        stop.set()
        dlg.destroy()
        self.picking = False
        if result == Gtk.ResponseType.OK and MAC.fullmatch(address):
            self.connection.address = address
            if self.mode.get_active_id() == "usb":
                self.mode.set_active_id("bt")
            else:
                self.connect_printer()

    def choose_usb(self):
        if self.closed or self.mode.get_active_id() != "usb" or not self.usb_options:
            return False
        dialog = Gtk.Dialog(
            title="Choose a USB printer", transient_for=self, modal=True
        )
        dialog.add_button("Cancel", Gtk.ResponseType.CANCEL)
        ok = dialog.add_button("Use this printer", Gtk.ResponseType.OK)
        ok.set_sensitive(False)
        content = dialog.get_content_area()
        content.set_spacing(12)
        content.set_border_width(18)
        content.add(
            Gtk.Label(
                label="Select your Y813BT only. Other printers may use a different print language.",
                xalign=0,
                wrap=True,
                max_width_chars=45,
            )
        )
        choices = Gtk.ComboBoxText()
        for uri, name in self.usb_options.items():
            choices.append(
                uri, name + "  ·  " + wired.unquote(uri).removeprefix("usb://")[:68]
            )
        choices.connect(
            "changed", lambda c: ok.set_sensitive(c.get_active_id() is not None)
        )
        content.add(choices)
        dialog.show_all()
        self.mode.set_sensitive(False)
        result = dialog.run()
        self.mode.set_sensitive(True)
        choice = choices.get_active_id()
        dialog.destroy()
        if (
            result == Gtk.ResponseType.OK
            and choice
            and not self.sending
            and not self.connecting
        ):
            self.usb_choice = choice
            self.connect_printer()

    def monitor(self):
        if self.closed:
            return False
        if self.picking or self.connecting or self.sending or not self.want_connection:
            return True
        if self.mode.get_active_id() != "bt":
            seen = wired.signature()
            if seen != self.usb_seen:
                self.usb_seen = seen
                self.usb_choice = None
                self.usb_options = {}
                if self.connection.is_usb or self.mode.get_active_id() == "usb" or seen:
                    self.connect_printer()
                    return True
            if self.mode.get_active_id() == "usb" and self.connection.link is None:
                return True
        if self.connection.link is not None and not self.connection.alive():
            self.connect_printer()
        elif self.connection.link is None:
            current = controller_generation()
            if current and current != self.adapter_id:
                self.adapter_id = current
                GLib.timeout_add(3000, self.after_reset)
        return True

    def after_reset(self):
        if (
            self.want_connection
            and not self.closed
            and not self.connecting
            and not self.sending
            and self.connection.link is None
        ):
            self.connect_printer()
        return False

    def toggle_connection(self, *_):
        if (
            not self.connecting
            and not self.connection.address
            and self.mode.get_active_id() != "usb"
            and (self.mode.get_active_id() == "bt" or not wired.signature())
        ):
            self.choose_bluetooth()
            return
        if self.connecting:
            self.want_connection = False
            self.cancel_connect.set()
            self.retry.set_sensitive(False)
            self.detail.set_text("Canceling connection…")
        else:
            self.connect_printer()

    def disconnect_printer(self, *_):
        if self.sending:
            return
        if self.connecting:
            self.toggle_connection()
            return
        self.want_connection = False
        self.connection.close()
        self.attempted = False
        self.show_state("Disconnected", "The printer is available to other devices.")
        self.update_controls()

    def connecting_status(self, message):
        if not self.closed and self.connecting and not self.cancel_connect.is_set():
            self.detail.set_text(message)
        return False

    def connect_printer(self, button=None, then_print=None):
        if self.connecting or self.sending or self.picking:
            return
        self.cancel_connect.clear()
        self.want_connection = True
        self.pending_print = then_print is not None
        mode = self.mode.get_active_id()
        self.usb_seen = wired.signature()
        self.usb_failed = False
        self.usb_options = {}
        try_usb = mode == "usb" or (mode == "auto" and bool(self.usb_seen))
        if not try_usb and not self.connection.address:
            self.connection.close()
            self.pending_print = False
            self.show_state(
                "Choose printer", "Scan for Bluetooth or plug in your Y813BT."
            )
            self.retry.set_label("Scan")
            self.retry.set_tooltip_text("Find or change Bluetooth printer")
            self.update_controls()
            if then_print is not None:
                self.choose_bluetooth()
                self.status.set_text("Check the selected printer, then press Print.")
            return
        self.adapter_id = controller_generation()
        self.connecting = self.attempted = True
        self.connection.close()
        self.show_state(
            "Connecting…", "Checking USB…" if try_usb else "Opening Bluetooth…"
        )
        self.update_controls()

        def worker():
            error = None
            try:
                if try_usb:
                    try:
                        self.connection.connect_usb(self.usb_choice)
                    except OSError as usb_error:
                        if mode == "usb":
                            if isinstance(usb_error, wired.USBError):
                                raise
                            raise wired.USBError(str(usb_error)) from usb_error
                        GLib.idle_add(
                            self.connecting_status, "USB unavailable. Trying Bluetooth…"
                        )
                if (
                    self.connection.link is None
                    and mode != "usb"
                    and not self.cancel_connect.is_set()
                ):
                    if not self.connection.address:
                        raise MissingPrinter(
                            "Use the Bluetooth button or select USB to choose a device."
                        )
                    connect_with_retry(
                        self.connection,
                        self.cancel_connect,
                        lambda msg: GLib.idle_add(self.connecting_status, msg),
                    )
            except OSError as exc:
                error = exc
            if self.closed:
                self.connection.close()
                return
            GLib.idle_add(self.connected, error, then_print)

        Thread(target=worker, daemon=True).start()

    def connected(self, error, then_print):
        self.connecting = False
        self.pending_print = False
        if self.mode_changed and not self.closed:
            self.mode_changed = False
            self.connection.close()
            self.connect_printer()
            return False
        if self.cancel_connect.is_set() and not self.closed:
            self.disconnect_printer()
            if then_print is not None:
                self.status.set_text("Canceled. No labels sent.")
            return False
        if self.closed:
            self.connection.close()
            return False
        if error:
            detail = "Wake the printer, close the phone app and reconnect."
            if isinstance(error, wired.USBError):
                self.usb_failed = True
                detail = str(error)
                if isinstance(error, wired.ChoosePrinter):
                    self.usb_options = error.options
            elif isinstance(error, MissingPrinter):
                detail = str(error)
            elif error.errno in (
                errno.ENETDOWN,
                errno.ENODEV,
                errno.EAFNOSUPPORT,
                errno.EADDRNOTAVAIL,
            ):
                detail = "Check that Bluetooth is on, then reconnect."
            elif "Another window" in str(error):
                detail = str(error)
            elif isinstance(error, TimeoutError):
                detail = "Bluetooth timed out. Check the adapter and printer."
            self.show_state(
                "Waiting for USB"
                if self.usb_failed and not self.usb_seen
                else "Connection failed",
                detail,
            )
            if self.usb_options and then_print is None:
                GLib.idle_add(self.choose_usb)
            self.detail.set_tooltip_text(str(error))
            if then_print is not None:
                self.status.set_text("No labels sent. Reconnect and press Print again.")
        else:
            self.detail.set_tooltip_text(None)
            self.show_state("Connected", "")
            self.remember()
        self.update_controls()
        if not error and then_print is not None:
            self.start_print(None, then_print)
        return False

    def connection_help(self, *_):
        if self.usb_options:
            self.choose_usb()
            return
        if self.usb_failed or self.mode.get_active_id() == "usb":
            dialog = Gtk.MessageDialog(
                transient_for=self,
                modal=True,
                message_type=Gtk.MessageType.INFO,
                buttons=Gtk.ButtonsType.CLOSE,
                text="Connect your Y813BT by USB",
            )
            dialog.format_secondary_text(
                "Turn on the printer and plug in a USB data cable. A charging-only cable cannot carry labels. Try another port if it does not appear.\n\nIf Ubuntu asks for a printer, use Settings → Printers to add the USB device. Choose USB here to select a printer with a generic name. Auto prefers a recognized Y813BT cable and uses Bluetooth when unplugged."
            )
            dialog.run()
            dialog.destroy()
            return
        dialog = Gtk.MessageDialog(
            transient_for=self,
            modal=True,
            message_type=Gtk.MessageType.INFO,
            buttons=Gtk.ButtonsType.CLOSE,
            text="Reconnect your Y813BT",
        )
        dialog.format_secondary_text(
            "1. Turn on Bluetooth and wake the printer.\n"
            "2. Close FlashLabel Pro on your phone.\n"
            "3. Restart the printer, then click Reconnect.\n\n"
            "Use the Bluetooth button to scan or enter a different address. If your adapter stops responding, check your system Bluetooth settings."
        )
        dialog.show_all()
        dialog.run()
        dialog.destroy()

    def update_controls(self):
        idle = not (self.sending or self.connecting)
        self.retry.set_sensitive(
            not self.sending and not (self.connecting and self.cancel_connect.is_set())
        )
        self.disconnect_button.set_sensitive(idle)
        ready = self.pdf is not None and idle
        can_open = not self.sending and not self.pending_print
        self.devices.set_sensitive(idle)
        self.paper.set_sensitive(can_open)
        self.mode.set_sensitive(can_open)
        self.choose.set_sensitive(can_open)
        self.browse.set_sensitive(can_open)
        self.choose.set_visible(self.pdf is not None)
        self.welcome.set_visible(self.pdf is None)
        self.content.set_visible(self.pdf is not None)
        self.meter.set_visible(self.sending)
        self.print_button.set_visible(not self.sending)
        self.controls.set_sensitive(ready)
        self.print_button.set_sensitive(
            ready and (self.count > 1 or self.label is not None)
        )
        self.current.set_visible(self.count > 1 and not self.sending)
        self.current.set_sensitive(ready and self.label is not None)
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
        if self.sending or self.pending_print:
            return
        try:
            pdf = path.read_bytes()
            count = page_count(pdf)
        except PDF_ERRORS:
            self.feedback("Could not open this PDF. Choose an unlocked PDF file.")
            return
        self.pdf = self.source = self.label = None
        self.settings.clear()
        self.count = 0
        self.image.clear()
        self.name.set_text(path.name)
        self.name.set_tooltip_text(path.name)
        self.lead.get_style_context().remove_class("alert")
        self.status.get_style_context().remove_class("alert")
        self.zoom_level = 1
        self.drawn = None
        self.total.set_text("of 0")
        self.print_button.set_label("Print all")
        self.update_controls()
        self.count = count
        self.page.set_range(1, self.count)
        self.page.set_value(1)
        self.total.set_text(f"of {self.count}")
        self.print_button.set_label(
            f"Print all {self.count}" if self.count > 1 else "Print label"
        )
        self.pdf = pdf
        display = self.get_display()
        monitor = (
            display.get_monitor_at_window(self.get_window())
            if self.get_window()
            else display.get_monitor(0)
        )
        workarea = monitor.get_workarea()
        w, h = self.get_size()
        if not self.is_maximized():
            self.resize(
                max(w, min(934, workarea.width - 56)),
                max(h, min(788, workarea.height - 80)),
            )
        self.load_page()

    def load_page(self, *_):
        if self.pdf is None or self.sending:
            return
        self.source = self.label = None
        self.drawn = None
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
        self.status.get_style_context().remove_class("alert")
        self.drawn = None
        self.update_controls()
        if self.label is None:
            self.image.clear()
            self.orientation.set_text("—")
            self.status.set_text("This area is blank and will be skipped.")
            return
        self.draw_preview()
        self.orientation.set_text("Rotated " + str(angle) + "°" if angle else "Upright")
        self.status.set_text("")

    def request_stop(self, *_):
        self.stop.set()
        self.cancel.set_sensitive(False)
        self.status.set_text("Stopping after the current label…")

    def progress(self, message):
        if not self.stop.is_set():
            count = re.search(r"Sending label (\d+) of (\d+)", message)
            if count:
                self.meter.set_fraction((int(count[1]) - 0.5) / int(count[2]))
                message = f"Sending label {count[1]} of {count[2]}…"
            else:
                self.meter.pulse()
            self.status.set_text(message)
        return False

    def start_print(self, button, all_pages):
        if self.sending or self.connecting or self.pdf is None:
            return
        if not self.connection.alive():
            self.connect_printer(then_print=all_pages)
            return
        pages = (
            range(1, self.count + 1) if all_pages else [self.page.get_value_as_int()]
        )
        paper = self.paper_size()
        settings = self.settings.copy()
        self.stop.clear()
        self.sending = True
        self.meter.set_fraction(0)
        self.status.get_style_context().remove_class("alert")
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
                    self.connection,
                    paper,
                )
            except Exception as error:
                message = f"Printing stopped. Check the paper before retrying. {error}"
            GLib.idle_add(self.finish, message)

        Thread(target=transmit, daemon=True).start()

    def finish(self, message):
        self.sending = False
        if not self.connection.alive():
            self.show_state("Connection lost", "Check the printer and reconnect.")
        self.update_controls()
        self.status.set_text(message)
        if not message.startswith("Sent "):
            style(self.status, "alert")
        return False


class LabelApp(Gtk.Application):
    def __init__(self):
        super().__init__(
            application_id="io.github.chrishart0.BluetoothLabelPrinter",
            flags=Gio.ApplicationFlags.HANDLES_OPEN,
        )

    def do_startup(self):
        Gtk.Application.do_startup(self)
        for name in ("reconnect", "disconnect"):
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", self.change_connection)
            self.add_action(action)
        status = Gio.SimpleAction.new_stateful(
            "connection", None, GLib.Variant("s", "Disconnected")
        )
        status.set_enabled(False)
        self.add_action(status)
        transport = Gio.SimpleAction.new_stateful(
            "transport", None, GLib.Variant("s", "Disconnected")
        )
        transport.set_enabled(False)
        self.add_action(transport)

    def change_connection(self, action, _parameter):
        win = self.get_active_window()
        if not win:
            self.activate()
            return
        win.present()
        if action.get_name() == "reconnect":
            win.connect_printer()
        else:
            win.disconnect_printer()

    def do_activate(self):
        win = self.get_active_window()
        if not win:
            win = LabelWindow(self)
            win.show_all()
            win.connect_printer()
        win.present()

    def do_open(self, files, count, hint):
        self.activate()
        win = self.get_active_window()
        if win.sending or win.pending_print:
            message = Gtk.MessageDialog(
                transient_for=win,
                modal=True,
                message_type=Gtk.MessageType.INFO,
                buttons=Gtk.ButtonsType.OK,
                text="The printer is busy.",
            )
            message.format_secondary_text(
                "Open this PDF again when the current operation finishes."
            )
            message.run()
            message.destroy()
            return
        if files and files[0].get_path():
            win.open_pdf(Path(files[0].get_path()))
            if count > 1:
                win.status.set_text(
                    "Only the first file opened. Open one PDF at a time."
                )


if __name__ == "__main__":
    GLib.set_prgname("bluetooth-label-printer")
    GLib.set_application_name("Y813BT Label Printer")
    app = LabelApp()
    if sys.argv[1:] == ["--reconnect"]:
        app.register()
        if app.get_is_remote():
            app.activate_action("reconnect", None)
            Gio.bus_get_sync(Gio.BusType.SESSION, None).flush_sync(None)
            sys.exit(0)
        sys.argv.pop()
    sys.exit(app.run(sys.argv))
