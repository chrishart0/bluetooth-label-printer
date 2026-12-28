"""Exercise PDF rendering and the TSPL stream without printing on paper."""

import re
import unittest
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch

from PIL import Image

import label_printer as app

PDF = (Path(__file__).resolve().parents[1] / "examples/sample-labels.pdf").read_bytes()
PAPER = app.PAPERS[app.DEFAULT_PAPER]
ADDRESS = "02:00:00:00:00:01"


def unpack(job, paper):
    result = Image.new("1", paper.dots, 1)
    offset = job.index(b"CLS\r\n") + 5
    while job.startswith(b"BITMAP ", offset):
        header = re.match(rb"BITMAP (\d+),(\d+),(\d+),(\d+),1,", job[offset:])
        x, y, width, height = map(int, header.groups())
        offset += header.end()
        raster = job[offset : offset + width * height]
        result.paste(Image.frombytes("1", (width * 8, height), raster), (x, y))
        offset += len(raster) + 2
    if job[offset:] != b"PRINT 1,1\r\n":
        raise ValueError("Bad print trailer")
    return result


class PrinterTests(unittest.TestCase):
    def test_raster_round_trip(self):
        self.assertEqual(app.page_count(PDF), 3)
        for page, angle in enumerate((0, 90, 0), 1):
            image = app.render_pdf(PDF, page)
            for paper in app.PAPERS.values():
                label, rotation = app.layout(image, *app.DEFAULT, paper)
                if paper == PAPER:
                    self.assertEqual(rotation, angle)
                data = app.print_data(label, paper)
                self.assertEqual(unpack(data, paper).tobytes(), label.tobytes())

    def test_blank_page(self):
        label, _ = app.layout(Image.new("L", (100, 200), 255), *app.DEFAULT, PAPER)
        self.assertIsNone(label)

    def test_classic_printer_only(self):
        devices = {
            str(i): {
                "org.bluez.Device1": {"Name": name, "Address": f"02:00:00:00:00:0{i}"}
            }
            for i, name in enumerate(["Y813BT-DEMO-LE", "Y813BT-DEMO", "Speakers"])
        }
        self.assertEqual(app.printer_candidates(devices), {ADDRESS: "Y813BT-DEMO"})

    def test_batch(self):
        conn = Mock()
        with patch.object(app, "send_label") as send:
            app.send_job(PDF, range(1, 4), {}, Event(), lambda msg: None, conn, PAPER)
            self.assertEqual(send.call_count, 3)
            for page, call in enumerate(send.call_args_list, 1):
                expected, _ = app.layout(app.render_pdf(PDF, page), *app.DEFAULT, PAPER)
                self.assertIs(call.args[0], conn.link)
                self.assertEqual(call.args[1], app.print_data(expected, PAPER))

    def test_stop_between_labels(self):
        stop = Event()
        with patch.object(app, "send_label", side_effect=lambda *_: stop.set()) as send:
            result = app.send_job(
                PDF, [1, 2], {}, stop, lambda msg: None, Mock(), PAPER
            )
            self.assertIn("Next page: 2", result)
            self.assertEqual(send.call_count, 1)

    def test_no_replay(self):
        conn = Mock()
        with patch.object(app, "send_label", side_effect=BrokenPipeError()) as send:
            result = app.send_job(
                PDF, [1, 2], {}, Event(), lambda msg: None, conn, PAPER
            )
            self.assertIn("Interrupted on page 1", result)
            self.assertEqual(send.call_count, 1)
            conn.close.assert_called_once()
            conn.connect.assert_not_called()

    def test_preflight_retry(self):
        conn = Mock()
        conn.connect.side_effect = [OSError("offline"), None]
        with patch.object(app, "scan_for_printer") as scan:
            app.connect_with_retry(conn, Event(), lambda msg: None)
        self.assertEqual(conn.connect.call_count, 2)
        scan.assert_called_once()
        conn.link.sendall.assert_not_called()

    def test_bluetooth_address(self):
        import tempfile

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(app.GLib, "get_user_runtime_dir", return_value=tmp),
            patch.object(app.socket, "socket") as sock,
        ):
            conn = app.PrinterLink()
            with self.assertRaises(app.MissingPrinter):
                conn.connect()
            sock.assert_not_called()
            conn.address = ADDRESS
            conn.connect()
            sock.return_value.__enter__.return_value.connect.assert_called_once_with(
                (ADDRESS, 1)
            )
            conn.close()
