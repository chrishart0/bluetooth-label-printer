# Y813BT Label Printer for Linux · Bluetooth & USB

Print PDF shipping labels and packing slips from your Linux desktop. Drop in a PDF, check each page against the size of your roll, then print one label or the whole batch.

[Download for Linux](https://github.com/chrishart0/bluetooth-label-printer/releases/latest) · [Install on Ubuntu](#install-on-ubuntu) · [Sample PDF](examples/sample-labels.pdf) · [16-second video](https://github.com/chrishart0/bluetooth-label-printer/releases/download/v0.2.0/y813bt-linux-demo.mp4)

[![Demo of the Linux app opening a PDF, fitting a landscape packing slip, zooming in on a QR code and choosing one page or all three](docs/demo.gif)](https://github.com/chrishart0/bluetooth-label-printer/releases/download/v0.2.0/y813bt-linux-demo.mp4)

If you use **FlashLabel Pro** on Android or iPhone, this independent desktop app lets you work directly from your laptop. Bluetooth printing works without a CUPS queue. USB support is experimental.

## Install on Ubuntu

Install the desktop, Bluetooth and PDF tools using your package manager.

```sh
sudo apt update
sudo apt install bluez python3-gi gir1.2-gtk-3.0 python3-pil poppler-utils desktop-file-utils xdg-utils librsvg2-common git
```

For USB printing, also install the local CUPS tools.

```sh
sudo apt install cups cups-client python3-cups
```

[Download the latest ZIP](https://github.com/chrishart0/bluetooth-label-printer/releases/latest), extract it and run `sh install.sh` inside the extracted directory. Or install from Git.

```sh
git clone https://github.com/chrishart0/bluetooth-label-printer.git
cd bluetooth-label-printer
./install.sh
```

Run the installer as your normal user. It adds **Bluetooth Label Printer** to the applications menu and the PDF **Open With** menu. Your default PDF viewer stays in place. To update, close the app and rerun the installer from the new version.

## Connect your printer

<img src="docs/connect.png" alt="First launch with Scan, the Bluetooth device picker, Auto connection mode and the drop area for a PDF" width="610">

| Mode | How it works |
| --- | --- |
| **Auto** | Prefers a recognized Y813BT over USB. With the cable unplugged, it uses your saved Bluetooth printer. |
| **Bluetooth** | Click **Scan** or the Bluetooth icon beside the mode menu. Pick your printer or enter its Bluetooth Classic address and choose **Connect**. |
| **USB** | Plug in the powered printer with a data cable. If the name is generic, select the USB device that belongs to your Y813BT. This mode stays wired. |

Check the connection indicator and the active transport in the lower right. Use **Reconnect** if the printer has been asleep. The power icon releases the connection so another device can use the printer.

## Preview a real batch layout

Open the [three-page sample](examples/sample-labels.pdf) to try the workflow with fictional data. Opening a PDF never starts printing.

<table>
<tr>
<td width="50%"><a href="docs/ubuntu-print-preview.png"><img src="docs/ubuntu-print-preview.png" alt="Portrait shipping label with a sample barcode and the 100 × 150 mm paper control"></a></td>
<td width="50%"><a href="docs/packing-slip.png"><img src="docs/packing-slip.png" alt="Landscape packing slip automatically rotated 90 degrees to fit the same label roll"></a></td>
</tr>
<tr>
<td><strong>Page 1 · Shipping label</strong><br>Check the barcode and the stock size.</td>
<td><strong>Page 2 · Packing slip</strong><br>Auto fit rotates the slip independently.</td>
</tr>
</table>

1. Choose the size printed on your roll in the lower left. **100 × 150 mm** and **4 × 6 in** are separate presets.
2. Step through the pages. **Auto fit** trims white space and rotates each page. **Whole page** keeps the original margins. Both scale the artwork to the selected paper.
3. Use **Flip 180°** if the artwork is upside down. Use the zoom controls to inspect small text or the QR code on page 3. Zoom changes only the preview.
4. Choose **Print this page** for a test or **Print all 3** for the batch. Check the printed dimensions and scan your barcodes before using real postage.

For Shopify packing slips or carrier labels, save the PDF and right-click it in your file manager. Choose **Open With → Bluetooth Label Printer**. The app skips blank pages and prints one label per nonblank page. If several labels share one sheet, select each half or corner under **Label area** and print it separately.

## Compatibility

| Component | Support |
| --- | --- |
| Physically tested | Y813BT on Ubuntu, Bluetooth Classic, 203 dpi, 100 × 150 mm stock |
| USB · experimental | Linux USB printer device or a local CUPS 2.x USB queue. Tested with simulated devices. A physical cable test is still pending. |
| Other presets tested in software | 4 × 6, 4 × 4, 3 × 2 and 2 × 1 inches |
| Bluetooth | BlueZ, serial profile (SPP), RFCOMM channel 1 |
| Printer language | TSPL bitmap commands at 8 dots/mm |
| Desktop | Linux, GTK 3, Python 3.10+, Pillow 9.1+, Poppler |

Both [KNAON](https://knaon.com/pages/knaon-y813-bt-user-manual) and [NULLTONEX](https://nulltonex.com/pages/technical-guide) document the Y813BT. Check the model number on your printer. Firmware can vary. Other TSPL printers are unverified. BLE-only and Wi-Fi connections are unsupported.

## Troubleshooting

**The printer is missing from Scan.** Wake the printer and disconnect your phone from it. Scan for about seven seconds. The app filters out names ending in `-LE`. Check `bluetoothctl show` for `Powered: yes` and `bluetoothctl devices` for the Classic address. The tested printer worked without manual pairing.

**USB is waiting or unavailable.** Try a data cable and another port. The app uses a writable Linux USB printer device when available. Otherwise it checks the local CUPS service for a matching USB queue. If none exists, it can create a non-shared raw queue for the detected printer. If that fails, add the device under **Settings → Printers** and reconnect. USB jobs may appear in your local print queue.

**Printing stopped.** Connection setup retries happen before sending label data. The app does not automatically replay an interrupted label. Check the last physical label and any pending USB queue jobs before trying again. **Stop after this label** stops subsequent pages. The printer may already have buffered data.

## Privacy and removal

PDFs are rendered locally. The app remembers the Bluetooth address and paper size in `~/.config/bluetooth-label-printer/settings.json` by default. Large batches may use temporary spool files. CUPS manages its own queue and job history.

Run `./uninstall.sh` from the source folder or `~/.local/share/bluetooth-label-printer/uninstall.sh` on a default installation. This keeps your preferences and any system printer queues.

## Development

Run the sample directly from the source folder or run the tests without a printer.

```sh
/usr/bin/python3 label_printer.py examples/sample-labels.pdf
/usr/bin/python3 -m unittest discover -s tests -v
```

[Report a compatibility result or bug](https://github.com/chrishart0/bluetooth-label-printer/issues) with your printer model, connection type, distribution, paper size and what happened with the sample PDF. Remove Bluetooth addresses and customer information from logs and screenshots.

The screenshots and walkthrough use the GTK app with a simulated printer and fictional shipping data. Thanks to [prodocik's Xprinter Linux driver](https://github.com/prodocik/xprinter-xp-v3-linux) for helping with early printer experiments.

[MIT License](LICENSE)
