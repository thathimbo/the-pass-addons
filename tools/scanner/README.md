# Scanner without a focused browser page

Two ways, same code (`pass-scanner.py` is a byte-for-byte copy of `app/pass_app/hidscan.py`;
a test keeps them identical). Pure Python 3 standard library, no pip installs.

## A. Scanner plugged into the HA Pi (192.168.1.92), recommended

The add-on reads the scanner itself. Apply `addon-0.3.0.patch` to the add-on repo (`git apply` in
`addon-repo/`), push, and update the add-on in HA. What changes:

- `config.yaml` maps `/dev/input/event0..15` and adds `scanner_device: auto`, `scanner_grab: true`, version 0.3.0.
- On start, a background thread finds the scanner (a keyboard-like evdev device whose name looks like a scanner;
  never a plain keyboard), grabs it with `EVIOCGRAB`, decodes keys up to Enter and calls `core.scan(code)`
  directly. The projector shows it on its next 2 s `/api/state` poll.
- `GET /api/health` → `scanner` shows `device`, `name`, `grabbed`, `scans`, `last_code`, `seen` (all input devices).
- If `auto` finds nothing, set `scanner_device: name:<text from seen>` (or `usb:VVVV:PPPP`).

Check after the update: scan something, then `curl -s http://192.168.1.92:8787/api/health`.

## B. Scanner on a different Linux box/Pi

Run the same file as a systemd daemon there. It POSTs `{"code": ...}` to `http://192.168.1.92:8787/api/scan`
(add `X-Pass-Token` if `PASS_TOKEN` is set). If The Pass is unreachable, it queues up to 50 scans and retries
every 5 s for up to 10 minutes.

```bash
# from this folder, on your computer
scp pass-scanner.py pass-scanner.service pass-scanner.env pi@<scanner-pi>:/tmp/

# on the scanner Pi
sudo install -m 755 /tmp/pass-scanner.py /usr/local/bin/pass-scanner.py
sudo install -m 644 /tmp/pass-scanner.env /etc/default/pass-scanner
sudo install -m 644 /tmp/pass-scanner.service /etc/systemd/system/pass-scanner.service
python3 /usr/local/bin/pass-scanner.py --list          # which device is the scanner? ("<== picked")
sudo python3 /usr/local/bin/pass-scanner.py --print    # scan a card: the code prints; Ctrl-C
# If an older scanner daemon is running on that Pi, stop it first so two readers don't fight over the
# grab (look with: systemctl list-units --type=service | grep -i scan).
sudo systemctl daemon-reload && sudo systemctl enable --now pass-scanner
journalctl -u pass-scanner -f                          # each scan logs "-> started / done ..."
```

If `--list` doesn't mark a device, edit `/etc/default/pass-scanner` and set
`PASS_SCANNER_DEVICE=name:<part of the name>` or the `/dev/input/by-id/...-event-kbd` path, then
`sudo systemctl restart pass-scanner`.

## Requirements on the scanner

- Sends Enter after each code (the factory default on nearly every scanner).
- US keyboard layout (what the decoder maps; Pass codes are A-Z/0-9, and retro URLs use `:/.`).
