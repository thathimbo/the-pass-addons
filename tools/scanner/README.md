# Barcode scanner → HTC

Scans drive everything now: a card scan prints the next step's slip, a slip scan starts its timer,
and scanning the slip again ends it early. So the scanner should go straight to HTC, without a
browser page that has to keep focus.

One reader, `pass-scanner.py`, does this anywhere. It is a byte-for-byte copy of
`addon/app/pass_app/hidscan.py` (a test keeps them identical). Pure Python 3 standard library, no pip installs.

## Two scanner modes

| Mode | What the dongle looks like | Where it works | Device setting |
|---|---|---|---|
| **Keyboard** (factory default) | a USB keyboard | Linux (HA box, island Linux machine) | `auto`, `usb:VVVV:PPPP`, `name:TEXT` |
| **Serial** ("USB COM", "virtual serial", "CDC") | `/dev/ttyACM0` on Linux, `/dev/cu.usbmodem…` on a Mac | Linux **and macOS** | `serial:auto` or `serial:/dev/...` |

You switch a scanner between modes by scanning a setup barcode from its manual. Look for
"USB COM port", "USB virtual serial" or "USB CDC" (and "USB HID keyboard" to go back). Serial mode
takes no keystrokes from anything, so it is the only no-focus option on a Mac.

Every code must end with Enter (keyboard mode) or a line ending (serial mode). Both are the
default on nearly every scanner. In keyboard mode the scanner must use the US layout.

## A. Dongle in the HA box (recommended)

The add-on reads the scanner itself and calls the scan loop directly. There is no extra machine,
and it survives reboots.

1. Plug the dongle into the HA box and restart the add-on.
2. Open `http://192.168.1.92:8787/api/health`. The `scanner` block shows what was picked
   (`device`, `name`, `grabbed`) and everything it can see (`seen`, with USB ids).
3. If `auto` didn't pick it, the dongle probably has a generic name like "2.4G Receiver". Find its
   line in `seen` and set the add-on option `scanner_device: usb:VVVV:PPPP` from that line. Avoid
   the line of your real keyboard or mouse receiver. Pinning by USB id is also the safest choice
   for any wireless dongle.
4. For serial mode, set `scanner_device: serial:auto`. The add-on maps serial ports (`uart: true`).

## B. Dongle in another Linux machine (the island computer, an old Pi)

Run the reader there as a systemd service. It POSTs `{"code": ...}` to `http://192.168.1.92:8787/api/scan`
(with `X-Pass-Token` if `PASS_TOKEN` is set). If HTC is unreachable it queues up to 50 scans and
retries every 5 s, for up to 10 minutes.

```bash
# from this folder, on your computer
scp pass-scanner.py pass-scanner.service pass-scanner.env pi@<machine>:/tmp/

# on that machine
sudo install -m 755 /tmp/pass-scanner.py /usr/local/bin/pass-scanner.py
sudo install -m 644 /tmp/pass-scanner.env /etc/default/pass-scanner
sudo install -m 644 /tmp/pass-scanner.service /etc/systemd/system/pass-scanner.service
python3 /usr/local/bin/pass-scanner.py --list          # which device is the scanner? ("<== picked")
sudo python3 /usr/local/bin/pass-scanner.py --print    # scan a card: the code prints; Ctrl-C
sudo systemctl daemon-reload && sudo systemctl enable --now pass-scanner
journalctl -u pass-scanner -f                          # each scan logs "-> started / timer_started ..."
```

If an older scanner service runs on that machine, stop it first so two readers don't fight over
the grab (`systemctl list-units --type=service | grep -i scan`). `pass-scanner.user.service` is a
per-user alternative that needs no root, as long as the user can read `/dev/input` (the `input` group).

If `--list` marks nothing, set `PASS_SCANNER_DEVICE=usb:VVVV:PPPP` (or `name:...`) in
`/etc/default/pass-scanner`, then run `sudo systemctl restart pass-scanner`.

## C. Dongle in the Mac

Put the scanner in **serial mode** first (see above). Then:

```bash
mkdir -p ~/.local/bin && install -m 755 pass-scanner.py ~/.local/bin/pass-scanner.py
python3 ~/.local/bin/pass-scanner.py --list --device serial:auto     # shows /dev/cu.usbmodem… <== picked
python3 ~/.local/bin/pass-scanner.py --print --device serial:auto    # scan a card: the code prints; Ctrl-C
sed "s|__HOME__|$HOME|g" com.htc.pass-scanner.plist > ~/Library/LaunchAgents/com.htc.pass-scanner.plist
launchctl load ~/Library/LaunchAgents/com.htc.pass-scanner.plist
tail -f ~/Library/Logs/htc-scanner.log
```

Edit `PASS_URL` in the plist if HTC isn't at `192.168.1.92:8787`. To stop it, run
`launchctl unload ~/Library/LaunchAgents/com.htc.pass-scanner.plist`.

If the scanner stays in keyboard mode on the Mac, keep `/projector` or `/scanner` open and focused
in a browser. Both pages accept scans typed by a scanner.

## Double reads

Some wireless scanners send one read twice. HTC ignores the same code arriving again within 2 s
(`duplicate_ignored` in the scan log). Without that, a double-read slip would start its timer and
end it straight away, and a double-read card would print a slip and put it right back.
