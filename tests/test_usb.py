"""Exercise both USB paths without touching a real printer or queue."""

import errno
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import wired

URI = "usb://YXWL/Y813BT?serial=demo"
OTHER = "usb://Other/Printer"
PAYLOAD = bytes(range(256)) * 4


class USBTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.bus = root / "usb"
        self.bus.mkdir()
        self.printer = root / "2-1"
        path = self.printer / "2-1:1.0"
        (path / "usbmisc" / "lp0").mkdir(parents=True)
        (self.bus / path.name).symlink_to(path)
        for name, value in [("bInterfaceClass", "07"), ("bInterfaceSubClass", "01")]:
            (path / name).write_text(value)
        (self.printer / "devnum").write_text("2")
        (self.printer / "product").write_text("Y813BT")
        self.enter_patch(patch.object(wired, "SYS", self.bus))
        self.cups = Mock()
        self.cups.getDevices.return_value = {
            URI: {"device-info": "YXWL Y813BT"},
            OTHER: {"device-info": "Office printer"},
        }
        self.cups.getPrinters.return_value = {
            "thermal": {"device-uri": URI, "printer-state": 3}
        }
        self.enter_patch(patch.object(wired, "local_server", return_value=self.cups))

    def enter_patch(self, p):
        result = p.start()
        self.addCleanup(p.stop)
        return result

    def test_no_printer_or_replacement(self):
        device = wired.interfaces()[0]
        self.assertTrue(device.present())
        (self.printer / "devnum").write_text("3")
        self.assertFalse(device.present())
        (self.bus / "2-1:1.0").unlink()
        with self.assertRaises(wired.USBError):
            wired.open_usb()
        self.cups.getDevices.assert_not_called()

    def test_nonmatching_printers_need_selection(self):
        (self.printer / "product").write_text("Generic printer")
        self.cups.getDevices.return_value = {OTHER: {"device-info": "Generic printer"}}
        with self.assertRaises(wired.ChoosePrinter):
            wired.open_usb()
        self.cups.printFile.assert_not_called()

    def test_direct_writes_include_short_writes(self):
        device = wired.interfaces()[0]
        rfd, wfd = os.pipe()
        self.addCleanup(os.close, rfd)
        target = object.__new__(wired.Direct)
        target.device = device
        target.fd = wfd
        self.addCleanup(target.close)
        write = os.write
        with patch.object(
            wired.os, "write", side_effect=lambda fd, chunk: write(fd, chunk[:73])
        ):
            target.send(PAYLOAD)
        target.close()
        self.assertEqual(os.read(rfd, len(PAYLOAD)), PAYLOAD)

    @unittest.skipUnless(wired.cups, "python3-cups is optional")
    def test_queue_raw_payload_and_device_identity(self):
        with patch.object(
            wired, "Direct", side_effect=PermissionError(errno.EACCES, "denied")
        ):
            target = wired.open_usb()

        def capture(queue, path, title, opts):
            self.assertEqual(queue, "thermal")
            self.assertEqual(opts["document-format"], "application/vnd.cups-raw")
            self.assertEqual(Path(path).read_bytes(), PAYLOAD)
            return 42

        self.cups.printFile.side_effect = capture
        self.cups.getJobAttributes.return_value = {
            "job-state": wired.cups.IPP_JOB_COMPLETED
        }
        target.send(PAYLOAD)
        self.cups.getPrinters.return_value["thermal"]["device-uri"] = OTHER
        with self.assertRaises(wired.USBError):
            target.send(PAYLOAD)
        self.assertEqual(self.cups.printFile.call_count, 1)

    @unittest.skipUnless(wired.cups, "python3-cups is optional")
    def test_failed_queue_job_is_not_retried(self):
        queue = wired.Queue(URI, "thermal", wired.signature())
        self.cups.printFile.return_value = 7
        self.cups.getJobAttributes.return_value = {
            "job-state": wired.cups.IPP_JOB_ABORTED
        }
        with self.assertRaises(wired.USBError):
            queue.send(PAYLOAD)
        self.cups.cancelJob.assert_called_once_with(7)
        self.assertEqual(self.cups.printFile.call_count, 1)
