"""Local USB printer discovery and byte-preserving Y813BT transport."""

from dataclasses import dataclass
import contextlib
import errno
import hashlib
import os
from pathlib import Path
import re
import select
import stat
import subprocess
from tempfile import NamedTemporaryFile
import time
from urllib.parse import unquote

try:
    import cups
except ImportError:
    cups = None

SYS = Path("/sys/bus/usb/devices")
NODES = Path("/dev/usb")
SOCKET = "/run/cups/cups.sock"
MODEL = re.compile(r"(?<![A-Z0-9])Y[ _-]?813[ _-]?BT(?![A-Z0-9])", re.I)


class USBError(OSError):
    pass


class ChoosePrinter(USBError):
    def __init__(self, options):
        self.options = options
        super().__init__("Choose the USB device that belongs to your Y813BT.")


def read(path):
    try:
        return path.read_text(errors="replace").strip()
    except OSError:
        return ""


@dataclass(frozen=True)
class Interface:
    path: Path
    generation: str
    name: str
    node: str

    def present(self):
        return (
            self.path.is_dir() and read(self.path.parent / "devnum") == self.generation
        )


def interfaces():
    """Enumerate attached printer interfaces, independent of installed queues."""
    devices = []
    for path in SYS.glob("*:*"):
        if (
            read(path / "bInterfaceClass") != "07"
            or read(path / "bInterfaceSubClass") != "01"
        ):
            continue
        try:
            path = path.resolve(strict=True)
        except OSError:
            continue
        root = path.parent
        generation = read(root / "devnum")
        if not generation:
            continue
        name = " ".join(
            filter(
                None,
                (
                    read(root / "manufacturer"),
                    read(root / "product"),
                    read(path / "ieee1284_id"),
                ),
            )
        )
        nodes = list(path.glob("usbmisc/lp[0-9]*")) + list(path.glob("usb/lp[0-9]*"))
        node = nodes[0].name if len(nodes) == 1 else ""
        devices.append(Interface(path, generation, name, node))
    return tuple(sorted(devices, key=lambda x: str(x.path)))


def signature():
    return tuple((str(dev.path), dev.generation) for dev in interfaces())


def local_server():
    if not cups:
        raise USBError("USB printing needs the Ubuntu python3-cups package.")
    try:
        return cups.Connection(host=SOCKET)
    except (RuntimeError, cups.IPPError, OSError) as exc:
        raise USBError("The local CUPS printing service is unavailable.") from exc


def live_devices(server):
    try:
        devices = server.getDevices(include_schemes=["usb"], timeout=5)
    except (RuntimeError, cups.IPPError, OSError) as exc:
        raise USBError(
            "CUPS could not scan USB printers. Check the cable and try again."
        ) from exc
    found = {}
    for uri, attrs in devices.items():
        if not uri.startswith("usb://"):
            continue
        desc = (
            attrs.get("device-make-and-model")
            or attrs.get("device-info")
            or "USB printer"
        )
        ident = attrs.get("device-id", "")
        name = unquote(uri).split("?")[0].removeprefix("usb://").replace("/", " ")
        found[uri] = (desc, bool(MODEL.search(f"{desc} {ident} {name}")))
    return found


def get_queue(server, uri):
    """Only use a local queue pointing at this exact physical USB URI."""
    existing = server.getPrinters()
    matches = [
        name for name, attrs in existing.items() if attrs.get("device-uri") == uri
    ]
    if matches:
        name = next(
            (n for n in matches if existing[n].get("printer-state") != 5), matches[0]
        )
        if existing[name].get("printer-state") == 5:
            raise USBError("The USB queue is paused. Resume it in Ubuntu Printers.")
        return name
    name = "Y813BT-USB-" + hashlib.sha256(uri.encode()).hexdigest()[:10]
    if name.lower() in {n.lower() for n in existing}:
        raise USBError("The USB queue name is already in use. Review Ubuntu Printers.")
    try:
        subprocess.run(
            [
                "/usr/sbin/lpadmin",
                "-h",
                SOCKET,
                "-p",
                name,
                "-E",
                "-v",
                uri,
                "-m",
                "raw",
                "-D",
                "Y813BT USB label printer",
                "-o",
                "printer-is-shared=false",
                "-o",
                "printer-error-policy=abort-job",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=12,
            check=True,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        raise USBError(
            "Add the USB printer in Ubuntu Settings → Printers, then reconnect."
        ) from exc
    if server.getPrinters().get(name, {}).get("device-uri") != uri:
        raise USBError("USB printer setup was not confirmed. Check Ubuntu Printers.")
    return name


class Direct:
    def __init__(self, dev):
        self.device = dev
        self.fd = None
        if not dev.present() or not re.fullmatch(r"lp[0-9]+", dev.node):
            raise USBError("USB device is no longer available.")
        fd = os.open(
            NODES / dev.node, os.O_WRONLY | os.O_NONBLOCK | os.O_CLOEXEC | os.O_NOFOLLOW
        )
        try:
            info = os.fstat(fd)
            expected = f"{os.major(info.st_rdev)}:{os.minor(info.st_rdev)}"
            if (
                not stat.S_ISCHR(info.st_mode)
                or not dev.present()
                or not any(
                    read(dev.path / x / dev.node / "dev") == expected
                    for x in ("usbmisc", "usb")
                )
            ):
                raise USBError("Printer identity changed. Reconnect before printing.")
            self.fd = fd
        except BaseException:
            os.close(fd)
            raise

    def alive(self):
        return self.fd is not None and self.device.present()

    def close(self):
        if self.fd is not None:
            fd, self.fd = self.fd, None
            os.close(fd)

    def send(self, data):
        remaining = memoryview(data)
        deadline = time.monotonic() + 30
        poller = select.poll()
        poller.register(self.fd, select.POLLOUT)
        while remaining:
            if not self.alive():
                raise USBError("USB cable disconnected.")
            if time.monotonic() > deadline:
                raise USBError("USB transfer timed out.")
            try:
                n = os.write(self.fd, remaining)
            except BlockingIOError:
                poller.poll(150)
                continue
            if not n:
                raise USBError("Printer stopped accepting data.")
            remaining = remaining[n:]


class Queue:
    def __init__(self, uri, queue, devices):
        self.uri = uri
        self.name = queue
        self.devices = devices
        self.closed = False

    def alive(self):
        return not self.closed and self.devices == signature()

    def close(self):
        self.closed = True

    def send(self, data):
        if not self.alive():
            raise USBError("USB connection changed. Reconnect and check the paper.")
        server = local_server()
        job = None
        try:
            info = server.getPrinters().get(self.name, {})
            if info.get("device-uri") != self.uri or info.get("printer-state") == 5:
                raise USBError("USB queue changed or paused. Check Ubuntu Printers.")
            with NamedTemporaryFile(suffix=".prn") as spool:
                spool.write(data)
                spool.flush()
                job = server.printFile(
                    self.name,
                    spool.name,
                    "Y813BT label",
                    {
                        "document-format": "application/vnd.cups-raw",
                        "copies": "1",
                        "job-sheets": "none,none",
                    },
                )
            deadline = time.monotonic() + 45
            while True:
                attrs = server.getJobAttributes(
                    job, requested_attributes=["job-state", "job-state-reasons"]
                )
                state = attrs.get("job-state")
                if state == cups.IPP_JOB_COMPLETED:
                    return
                if (
                    state not in (cups.IPP_JOB_PROCESSING, cups.IPP_JOB_PENDING)
                    or not self.alive()
                    or time.monotonic() > deadline
                ):
                    raise USBError(f"Check USB print job {job} in Ubuntu Printers.")
                time.sleep(0.16)
        except (RuntimeError, cups.IPPError, OSError) as exc:
            if job:
                with contextlib.suppress(cups.IPPError, RuntimeError, OSError):
                    server.cancelJob(job)
            if isinstance(exc, USBError):
                raise
            raise USBError(
                "USB job interrupted. Check the local print queue before retrying."
            ) from exc


def open_usb(selected=None):
    attached = interfaces()
    if not attached:
        raise USBError("Plug in the powered printer with a USB data cable.")
    before = signature()
    matches = [dev for dev in attached if MODEL.search(dev.name)]
    if not selected and len(matches) == 1 and matches[0].node:
        try:
            return Direct(matches[0])
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EPERM, errno.ENOENT, errno.EBUSY):
                raise USBError("Could not open the USB printer. Reconnect it.") from exc
    server = local_server()
    found = live_devices(server)
    known = [uri for uri, (_, match) in found.items() if match]
    if before != signature():
        raise USBError("The USB devices changed. Reconnect and try again.")
    if selected:
        if selected not in found:
            raise USBError("Selected printer disconnected. Check the cable.")
        uri = selected
    elif len(known) == 1:
        uri = known[0]
    elif found:
        raise ChoosePrinter({k: v[0] for k, v in found.items()})
    else:
        raise USBError(
            "No USB printer found by CUPS. Check the data cable or try another port."
        )
    try:
        name = get_queue(server, uri)
    except (RuntimeError, cups.IPPError) as exc:
        raise USBError("Cannot access the USB queue. Check Ubuntu Printers.") from exc
    if before != signature():
        raise USBError("USB device changed. Reconnect before printing.")
    return Queue(uri, name, before)
