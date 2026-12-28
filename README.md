# Y813BT Bluetooth Label Printer for Linux

Print PDF shipping labels and packing slips from Ubuntu over Bluetooth. Open a PDF, preview how each page will fit on your thermal labels, then print one page or the whole batch. No USB cable, CUPS setup or phone required.

If you use **FlashLabel Pro** on Android or iPhone, this independent Linux app gives you a similar way to find a nearby Y813BT and print PDFs from your laptop.

[Download the latest release](https://github.com/chrishart0/bluetooth-label-printer/releases/latest) · [Install on Ubuntu](#install-on-ubuntu) · [Try the sample PDF](examples/sample-labels.pdf)

<img src="docs/ubuntu-print-preview.png" alt="Ubuntu preview of a sample PDF shipping label in Bluetooth Label Printer with a Y813BT selected" width="520">

## Install on Ubuntu

Use a Linux desktop with Bluetooth Classic, Python 3.10 or newer, GTK 3, Pillow 9.1 or newer and Poppler. The installer uses the system Python at `/usr/bin/python3`.

```sh
sudo apt update
sudo apt install bluez python3-gi gir1.2-gtk-3.0 python3-pil poppler-utils desktop-file-utils xdg-utils git
git clone https://github.com/chrishart0/bluetooth-label-printer.git
cd bluetooth-label-printer
./install.sh
```

If you downloaded the release archive, install the same dependencies, extract the archive and run `sh install.sh` inside the extracted folder. Run the installer as your normal user. It adds **Bluetooth Label Printer** to the applications menu and the PDF **Open With** menu. You can keep your usual PDF viewer.

## Connect a Y813BT and print a PDF

1. Load the labels, turn on the printer and enable Bluetooth on the laptop. Disconnect FlashLabel Pro if your phone is using the printer.
2. Open **Bluetooth Label Printer**. The first launch scans for nearby printers. Select your Y813BT, or enter its Bluetooth Classic address. The tested unit worked without manual pairing.
3. Select the size printed on your roll. The default is **100 × 150 mm**. Choose **4 × 6 in** for true 4x6 inch stock.
4. Open the [three-page demo PDF](examples/sample-labels.pdf). Preview the parcel label, landscape packing slip and QR insert. Opening a file never starts printing.
5. Choose **Print this page only** for a test or **Print all 3** for the complete sample. Check the printed size and scan any barcodes before using real postage.

To try the preview from the source folder without installing the launcher, run

```sh
/usr/bin/python3 label_printer.py examples/sample-labels.pdf
```

### Multi-page shipping labels and Shopify packing slips

Download your labels or packing slips as a PDF, then right-click it and choose **Open With → Bluetooth Label Printer**. The app reads local files and needs no store login.

- **Auto fit** trims blank margins and rotates each page independently to use the available space. It skips blank pages. Use **Whole page** to keep the original page margins. Both modes scale to the selected paper.
- **Flip 180°** corrects upside-down artwork. You can also select one half or corner of a sheet. Each page remembers its own settings while the PDF is open.
- **Print all** sends one label per nonblank PDF page over a single Bluetooth connection. To print several labels from a single sheet, select and print each region separately.
- **Stop after current label** stops the remaining batch. Labels already buffered by the printer may still appear.

## Printer compatibility

| Feature | Support |
| --- | --- |
| Physical test | Y813BT, 203 dpi, 100 × 150 mm stock, Ubuntu |
| Additional presets tested in software | 4 × 6, 4 × 4, 3 × 2 and 2 × 1 inches |
| Connection | Bluetooth Classic serial profile (SPP), RFCOMM channel 1 via BlueZ |
| Print language | TSPL bitmap commands at 8 dots/mm |

Check the model number on the underside of the printer. Both [KNAON](https://knaon.com/pages/knaon-y813-bt-user-manual) and [NULLTONEX](https://nulltonex.com/pages/technical-guide) document the Y813BT. Firmware can vary. Other TSPL printers are unverified. Bluetooth Low Energy (BLE) only, USB and Wi-Fi connections are unsupported.

### Do I need a Linux printer driver or CUPS?

The app sends TSPL directly to the printer. It works from the PDF **Open With** menu and does not add a system print queue. For a browser or another application, save the document as a PDF first.

### Why is my printer missing or refusing to connect?

- Move the printer near the laptop, close the phone app and click **Scan**. Discovery takes about seven seconds. BlueZ may also return previously seen printers.
- If two entries appear, use the Bluetooth Classic device. The app filters names ending in `-LE`. If needed, check `bluetoothctl devices` and paste the Classic address into the printer field.
- Check `bluetoothctl show` for `Powered: yes`. If the adapter is off, enable Bluetooth in the desktop settings.
- If a batch is interrupted, check the last physical label before retrying. **Sent** means the Bluetooth transfer finished. The app cannot confirm paper feed or print quality.

## Privacy and removal

PDF rendering happens locally. The app saves the last successful Bluetooth address and paper size in `~/.config/bluetooth-label-printer/settings.json` by default. Large jobs may use a temporary spool file during printing.

Run `./uninstall.sh` from the source folder, or run `~/.local/share/bluetooth-label-printer/uninstall.sh` on a default installation. This keeps your preferences. Delete the settings file separately to forget the printer.

## Development

Poppler renders each PDF page. Pillow converts the preview to a monochrome raster. The app splits the raster into TSPL bitmap blocks to avoid sending large white areas and checks the Linux Bluetooth send queue between labels.

Run the tests without a printer or paper from the source folder.

```sh
/usr/bin/python3 -m unittest discover -s tests -v
```

To [report compatibility or a bug](https://github.com/chrishart0/bluetooth-label-printer/issues), include the model, Linux distribution, label size and what happened with the sample PDF. Please remove Bluetooth addresses and customer details from screenshots and logs.

Thanks to [prodocik's Xprinter Linux driver](https://github.com/prodocik/xprinter-xp-v3-linux) for helping with early printer experiments.

## License

The app is available under the [MIT License](LICENSE). The sample PDF contains fictional shipping information.
