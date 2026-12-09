#!/usr/bin/env python3
"""Read a USB barcode scanner (wired, or wireless with a USB dongle) for HTC.

Two ways to read it, no browser focus needed for either:

  keyboard mode (the factory default): Linux evdev. The scanner's /dev/input/eventN
    device is opened and grabbed exclusively (EVIOCGRAB), so its keystrokes go only
    to us, never to a console or another app. Key events are decoded (US layout,
    Shift, keypad) into the scanned string, terminated by Enter. Linux only.
  serial mode ("USB COM" / "virtual serial", set by scanning a setup barcode from the
    scanner's manual): the dongle shows up as /dev/ttyACM0 (Linux) or
    /dev/cu.usbmodem... (macOS) and sends each code as a line. Works on Linux and
    macOS, steals no keystrokes. Device spec `serial:auto` or `serial:/dev/...`.

Pure standard library (struct/fcntl/termios/os) so it runs unchanged in two places:

  * inside the HTC add-on (pass_app.web starts a ScannerReader thread that
    calls the scan handler directly), and
  * as a standalone daemon on another machine (`tools/scanner/pass-scanner.py`, a
    byte-for-byte copy of this file), which POSTs each code to HTC's `/api/scan`.

Daemon usage:
  PASS_URL=http://192.168.1.92:8787 python3 pass-scanner.py [--device auto|usb:VVVV:PPPP|name:TEXT|serial:auto]
  python3 pass-scanner.py --list      # show input devices / serial ports and which one would be picked
"""
from __future__ import annotations

import argparse
import collections
import fcntl
import glob
import json
import logging
import os
import re
import select
import struct
import sys
import termios
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Callable, Iterable, Iterator, Optional

log = logging.getLogger("pass.scanner")

# ------------------------------------------------------------------ kernel ABI
EV_KEY = 0x01
# struct input_event { struct timeval time; __u16 type; __u16 code; __s32 value; }
# timeval is two native longs: 24 bytes on 64-bit (HA OS aarch64), 16 on 32-bit armhf.
EVENT_FMT = "llHHi"
EVENT_SIZE = struct.calcsize(EVENT_FMT)
EVIOCGRAB = 0x40044590                       # _IOW('E', 0x90, int)


def EVIOCGNAME(length: int) -> int:          # _IOC(_IOC_READ, 'E', 0x06, len)
    return (2 << 30) | (length << 16) | (0x45 << 8) | 0x06


KEY_ENTER, KEY_KPENTER, KEY_TAB = 28, 96, 15
KEY_LEFTSHIFT, KEY_RIGHTSHIFT, KEY_CAPSLOCK = 42, 54, 58
KEY_A = 30

# US layout: keycode -> (plain, shifted)
_ROWS = {
    2: "1!", 3: "2@", 4: "3#", 5: "4$", 6: "5%", 7: "6^", 8: "7&", 9: "8*", 10: "9(", 11: "0)",
    12: "-_", 13: "=+", 26: "[{", 27: "]}", 39: ";:", 40: "'\"", 41: "`~", 43: "\\|",
    51: ",<", 52: ".>", 53: "/?", 57: "  ",
}
for _codes, _letters in ((range(16, 26), "qwertyuiop"), (range(30, 39), "asdfghjkl"),
                         (range(44, 51), "zxcvbnm")):
    for _c, _l in zip(_codes, _letters):
        _ROWS[_c] = _l + _l.upper()
# keypad (NumLock assumed on, which is what scanners send)
_KEYPAD = {71: "7", 72: "8", 73: "9", 74: "-", 75: "4", 76: "5", 77: "6", 78: "+",
           79: "1", 80: "2", 81: "3", 82: "0", 83: ".", 55: "*", 98: "/"}
KEYMAP: dict[int, tuple[str, str]] = {k: (v[0], v[1]) for k, v in _ROWS.items()}
KEYMAP.update({k: (v, v) for k, v in _KEYPAD.items()})


# ------------------------------------------------------------------ decoder
class KeyDecoder:
    """Turn a stream of evdev key events into scanned strings.

    feed() returns the finished code when a terminator (Enter, optionally Tab)
    arrives, else None. A partial buffer older than `idle_reset` seconds is
    dropped, so a misread can't glue itself onto the next scan.
    """

    def __init__(self, terminators: Iterable[int] = (KEY_ENTER, KEY_KPENTER),
                 idle_reset: float = 1.0, max_len: int = 512):
        self.terminators = set(terminators)
        self.idle_reset = idle_reset
        self.max_len = max_len
        self.shift: set[int] = set()
        self.caps = False
        self.buf: list[str] = []
        self.last_t: Optional[float] = None

    def reset(self):
        self.buf.clear()
        self.shift.clear()
        self.last_t = None

    def feed(self, ev_type: int, code: int, value: int, t: Optional[float] = None) -> Optional[str]:
        if ev_type != EV_KEY:
            return None
        if code in (KEY_LEFTSHIFT, KEY_RIGHTSHIFT):
            (self.shift.add if value else self.shift.discard)(code)
            return None
        if value != 1:                      # 0 = release, 2 = autorepeat: ignore
            return None
        t = time.monotonic() if t is None else t
        if self.buf and self.last_t is not None and t - self.last_t > self.idle_reset:
            self.buf.clear()
        self.last_t = t
        if code == KEY_CAPSLOCK:
            self.caps = not self.caps
            return None
        if code in self.terminators:
            out = "".join(self.buf).strip()
            self.buf.clear()
            return out or None
        pair = KEYMAP.get(code)
        if pair is None or len(self.buf) >= self.max_len:
            return None
        ch = pair[1] if self.shift else pair[0]
        if self.caps and ch.isalpha():
            ch = ch.swapcase()
        self.buf.append(ch)
        return None


def iter_events(data: bytes) -> Iterator[tuple[float, int, int, int]]:
    """Unpack raw input_event bytes -> (timestamp, type, code, value)."""
    for off in range(0, len(data) - EVENT_SIZE + 1, EVENT_SIZE):
        sec, usec, typ, code, val = struct.unpack_from(EVENT_FMT, data, off)
        yield sec + usec / 1e6, typ, code, val


def pack_event(t: float, typ: int, code: int, value: int) -> bytes:
    """Build one raw input_event (used by tests and --selftest)."""
    sec = int(t)
    return struct.pack(EVENT_FMT, sec, int(round((t - sec) * 1e6)), typ, code, value)


def events_for_text(text: str, t0: float = 1000.0, step: float = 0.004) -> bytes:
    """Raw key events a US-layout wedge scanner would send for `text` + Enter."""
    rev = {}
    for code, (plain, shifted) in KEYMAP.items():
        if code in _KEYPAD:
            continue
        rev.setdefault(plain, (code, False))
        rev.setdefault(shifted, (code, True))
    out, t = [], t0
    for ch in text:
        code, shifted = rev[ch]
        if shifted:
            out.append(pack_event(t, EV_KEY, KEY_LEFTSHIFT, 1))
        out += [pack_event(t, EV_KEY, code, 1), pack_event(t + step / 2, EV_KEY, code, 0)]
        if shifted:
            out.append(pack_event(t + step / 2, EV_KEY, KEY_LEFTSHIFT, 0))
        t += step
    out += [pack_event(t, EV_KEY, KEY_ENTER, 1), pack_event(t + step / 2, EV_KEY, KEY_ENTER, 0)]
    return b"".join(out)


# ------------------------------------------------------------------ discovery
SCANNER_HINTS = ("barcode", "scanner", "scan", "kbw", "symbol", "honeywell", "zebra",
                 "datalogic", "netum", "tera", "eyoyo", "inateck", "newland", "opticon",
                 "zebex", "unitech", "nadamoo", "barcod", "qrcode", "imager")


@dataclass
class InputDevice:
    path: str
    name: str = ""
    phys: str = ""
    vendor: str = ""
    product: str = ""
    keyboard_like: bool = False

    @property
    def looks_like_scanner(self) -> bool:
        n = self.name.lower()
        return any(h in n for h in SCANNER_HINTS)


def parse_key_bitmap(text: str) -> set[int]:
    """sysfs capabilities/key: hex words, most significant first, BITS_PER_LONG each."""
    bpl = struct.calcsize("l") * 8
    bits: set[int] = set()
    for i, word in enumerate(reversed(text.split())):
        v = int(word, 16)
        b = 0
        while v:
            if v & 1:
                bits.add(i * bpl + b)
            v >>= 1
            b += 1
    return bits


def _read(p: str) -> str:
    try:
        with open(p) as f:
            return f.read().strip()
    except OSError:
        return ""


def list_devices(sys_root: str = "/sys/class/input", dev_root: str = "/dev/input") -> list[InputDevice]:
    out = []
    for d in sorted(glob.glob(os.path.join(sys_root, "event*")),
                    key=lambda p: int(re.sub(r"\D", "", os.path.basename(p)) or 0)):
        ev = os.path.basename(d)
        dev = os.path.join(d, "device")
        keys = parse_key_bitmap(_read(os.path.join(dev, "capabilities", "key")) or "0")
        out.append(InputDevice(
            path=os.path.join(dev_root, ev), name=_read(os.path.join(dev, "name")),
            phys=_read(os.path.join(dev, "phys")),
            vendor=_read(os.path.join(dev, "id", "vendor")),
            product=_read(os.path.join(dev, "id", "product")),
            keyboard_like={KEY_A, KEY_ENTER} <= keys))
    return out


def pick_device(spec: str, devices: list[InputDevice]) -> Optional[InputDevice]:
    """spec: 'auto' | '/dev/input/...' | 'name:TEXT' | 'usb:VVVV:PPPP'.

    'auto' only ever picks a keyboard-like device whose name looks like a scanner,
    so it never grabs a real keyboard by accident.
    """
    spec = (spec or "auto").strip()
    if spec.startswith("/"):
        real = os.path.realpath(spec)
        for d in devices:
            if os.path.realpath(d.path) == real or d.path == spec:
                return d
        return InputDevice(path=spec, keyboard_like=True) if os.path.exists(spec) else None
    if spec.lower().startswith("name:"):
        want = spec[5:].strip().lower()
        hits = [d for d in devices if want in d.name.lower() and d.keyboard_like]
        return hits[0] if hits else None
    if spec.lower().startswith("usb:"):
        vid, _, pid = spec[4:].lower().partition(":")
        hits = [d for d in devices if d.vendor.lower() == vid and d.product.lower() == pid
                and d.keyboard_like]
        return hits[0] if hits else None
    hits = [d for d in devices if d.keyboard_like and d.looks_like_scanner]
    return hits[0] if hits else None


def grab(fd: int) -> bool:
    try:
        fcntl.ioctl(fd, EVIOCGRAB, 1)
        return True
    except OSError as e:
        log.warning("could not grab scanner exclusively (%s); keystrokes may also reach other apps", e)
        return False


def device_name(fd: int) -> str:
    try:
        buf = bytearray(256)
        fcntl.ioctl(fd, EVIOCGNAME(len(buf)), buf)
        return buf.split(b"\0", 1)[0].decode(errors="replace")
    except OSError:
        return ""


# ------------------------------------------------------------------ serial mode
SERIAL_GLOBS = ("/dev/serial/by-id/*", "/dev/ttyACM*", "/dev/cu.usbmodem*", "/dev/ttyUSB*",
                "/dev/cu.usbserial*", "/dev/cu.SLAB_USBtoUART*", "/dev/cu.wchusbserial*")


def parse_serial_spec(spec: str) -> tuple[str, int]:
    """'serial:auto' | 'serial:/dev/ttyACM0' | 'serial:/dev/ttyACM0@115200' -> (path|'auto', baud)."""
    rest = spec.split(":", 1)[1].strip() if ":" in spec else ""
    path, _, baud = rest.partition("@")
    try:
        b = int(baud) if baud else 9600
    except ValueError:
        b = 9600
    return (path.strip() or "auto"), b


def list_serial_ports(globs: Iterable[str] = SERIAL_GLOBS) -> list[str]:
    seen, out = set(), []
    for g in globs:
        for p in sorted(glob.glob(g)):
            real = os.path.realpath(p)
            if real not in seen:
                seen.add(real)
                out.append(p)
    return out


def pick_serial(want: str, ports: list[str]) -> Optional[str]:
    if want and want != "auto":
        return want if os.path.exists(want) else None
    return ports[0] if ports else None


def open_serial(path: str, baud: int = 9600) -> int:
    """Open a tty raw (8N1, no echo, no line editing) and return the fd."""
    fd = os.open(path, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
    try:
        iflag, oflag, cflag, lflag, ispeed, ospeed, cc = termios.tcgetattr(fd)
        iflag &= ~(termios.IGNBRK | termios.BRKINT | termios.PARMRK | termios.ISTRIP
                   | termios.INLCR | termios.IGNCR | termios.ICRNL | termios.IXON)
        oflag &= ~termios.OPOST
        lflag &= ~(termios.ECHO | termios.ECHONL | termios.ICANON | termios.ISIG | termios.IEXTEN)
        cflag &= ~(termios.CSIZE | termios.PARENB)
        cflag |= termios.CS8 | termios.CLOCAL | termios.CREAD
        speed = getattr(termios, f"B{baud}", termios.B9600)
        cc[termios.VMIN], cc[termios.VTIME] = 0, 0
        termios.tcsetattr(fd, termios.TCSANOW, [iflag, oflag, cflag, lflag, speed, speed, cc])
    except termios.error:
        pass                                                 # not a real tty (tests); read anyway
    return fd


class LineDecoder:
    """Bytes from a serial scanner -> codes. Splits on CR/LF, drops control bytes
    (some scanners wrap codes in STX/ETX), and caps a runaway buffer."""

    def __init__(self, max_len: int = 4096):
        self.buf = b""
        self.max_len = max_len

    @staticmethod
    def _clean(raw: bytes) -> str:
        text = raw.decode("utf-8", "replace")
        return "".join(ch for ch in text if ch.isprintable()).strip()

    def feed(self, data: bytes) -> list[str]:
        self.buf += data
        out = []
        while True:
            m = re.search(rb"[\r\n]", self.buf)
            if not m:
                break
            line, self.buf = self.buf[:m.start()], self.buf[m.end():]
            code = self._clean(line)
            if code:
                out.append(code)
        if len(self.buf) > self.max_len:
            self.buf = b""
        return out

    def flush(self) -> list[str]:
        """No line ending came and the port went quiet: take what's there."""
        code, self.buf = self._clean(self.buf), b""
        return [code] if code else []


# ------------------------------------------------------------------ reader
@dataclass
class ScannerStatus:
    spec: str = "auto"
    device: str = ""
    name: str = ""
    connected: bool = False
    grabbed: bool = False
    scans: int = 0
    last_code: str = ""
    last_at: float = 0.0
    error: str = ""
    seen: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        d = dict(self.__dict__)
        d["last_at"] = (time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(self.last_at))
                        if self.last_at else "")
        return d


class ScannerReader:
    """Find, grab and read the scanner forever; call on_code(code) per scan.

    Survives unplug/replug: on disconnect it goes back to discovery and retries
    every `retry` seconds.
    """

    def __init__(self, on_code: Callable[[str], object], spec: str = "auto",
                 do_grab: bool = True, retry: float = 3.0,
                 sys_root: str = "/sys/class/input", dev_root: str = "/dev/input",
                 decoder: Optional[KeyDecoder] = None):
        self.on_code = on_code
        self.spec = spec or "auto"
        self.do_grab = do_grab
        self.retry = retry
        self.sys_root, self.dev_root = sys_root, dev_root
        self.decoder = decoder or KeyDecoder()
        self.status = ScannerStatus(spec=self.spec)
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._announced = None

    # ---- lifecycle
    def start(self) -> "ScannerReader":
        self._thread = threading.Thread(target=self.run, name="pass-scanner", daemon=True)
        self._thread.start()
        return self

    def stop(self):
        self._stop.set()

    def run(self):
        while not self._stop.is_set():
            devs = list_devices(self.sys_root, self.dev_root)
            self.status.seen = [f"{d.path} {d.name!r} usb:{d.vendor}:{d.product}"
                                + (" [kbd]" if d.keyboard_like else "") for d in devs]
            if self.spec.lower().startswith("serial:"):
                self._run_serial()
                continue
            dev = pick_device(self.spec, devs)
            if dev is None:
                msg = f"no scanner matching {self.spec!r}; input devices: {self.status.seen or 'none'}"
                if self._announced != msg:
                    log.info(msg)
                    self._announced = msg
                self.status.error = "not found"
                self._stop.wait(self.retry)
                continue
            self._announced = None
            try:
                self.consume_path(dev.path, dev.name)
            except OSError as e:
                self.status.error = str(e)
                log.warning("scanner %s: %s", dev.path, e)
            self.status.connected = self.status.grabbed = False
            self._stop.wait(self.retry)

    def consume_path(self, path: str, name: str = ""):
        """Open, grab and read one device until EOF/unplug (synchronous)."""
        fd = os.open(path, os.O_RDONLY)
        try:
            self.status.device, self.status.connected, self.status.error = path, True, ""
            self.status.name = device_name(fd) or name
            self.status.grabbed = grab(fd) if self.do_grab else False
            log.info("reading scanner %s (%s)%s", path, self.status.name or "?",
                     ", grabbed" if self.status.grabbed else "")
            self.decoder.reset()
            pending = b""
            while not self._stop.is_set():
                chunk = os.read(fd, EVENT_SIZE * 64)
                if not chunk:
                    break                                  # EOF (regular file / gone)
                pending += chunk
                usable = len(pending) - len(pending) % EVENT_SIZE
                data, pending = pending[:usable], pending[usable:]
                for t, typ, code, val in iter_events(data):
                    out = self.decoder.feed(typ, code, val, t)
                    if out:
                        self._emit(out)
        finally:
            os.close(fd)

    # ---- serial mode
    def _run_serial(self):
        want, baud = parse_serial_spec(self.spec)
        ports = list_serial_ports()
        self.status.seen = ports
        path = pick_serial(want, ports)
        if path is None:
            msg = f"no serial scanner at {want!r}; serial ports: {ports or 'none'}"
            if self._announced != msg:
                log.info(msg)
                self._announced = msg
            self.status.error = "not found"
            self._stop.wait(self.retry)
            return
        self._announced = None
        try:
            self.consume_serial(path, baud)
        except OSError as e:
            self.status.error = str(e)
            log.warning("serial scanner %s: %s", path, e)
        self.status.connected = False
        self._stop.wait(self.retry)

    def consume_serial(self, path: str, baud: int = 9600, idle: float = 0.15):
        """Open a serial port raw and emit one code per line until it goes away.
        A code with no line ending is taken once the port is quiet for `idle` seconds."""
        fd = open_serial(path, baud)
        try:
            self.status.device, self.status.connected, self.status.error = path, True, ""
            self.status.name, self.status.grabbed = f"serial {baud} baud", False
            log.info("reading serial scanner %s at %d baud", path, baud)
            lines = LineDecoder()
            while not self._stop.is_set():
                ready, _, _ = select.select([fd], [], [], idle)
                if not ready:
                    for code in lines.flush():
                        self._emit(code)
                    continue
                try:
                    chunk = os.read(fd, 1024)
                except BlockingIOError:
                    continue
                except OSError as e:
                    if e.errno == 5:                       # EIO: device unplugged / pty closed
                        break
                    raise
                if not chunk:
                    break
                for code in lines.feed(chunk):
                    self._emit(code)
        finally:
            os.close(fd)

    def _emit(self, code: str):
        self.status.scans += 1
        self.status.last_code, self.status.last_at = code, time.time()
        try:
            self.on_code(code)
        except Exception:                                   # never kill the reader
            log.exception("scan handler failed for %r", code)


# ------------------------------------------------------------------ daemon (remote Pi)
class Poster:
    """POST codes to The Pass; queue briefly (bounded) if it's unreachable."""

    def __init__(self, base_url: str, token: str = "", timeout: float = 5.0,
                 keep: int = 50, max_age: float = 600.0):
        self.url = base_url.rstrip("/") + "/api/scan"
        self.token = token
        self.timeout = timeout
        self.max_age = max_age
        self.q: collections.deque = collections.deque(maxlen=keep)
        self.lock = threading.Lock()
        self.retry_every = 5.0
        threading.Thread(target=self._retry_loop, name="pass-scanner-retry", daemon=True).start()

    def _retry_loop(self):
        while True:
            time.sleep(self.retry_every)
            if self.q:
                with self.lock:
                    self.flush()

    def _post(self, code: str) -> dict:
        req = urllib.request.Request(self.url, data=json.dumps({"code": code}).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        if self.token:
            req.add_header("X-Pass-Token", self.token)
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            return json.loads(r.read() or b"{}")

    def __call__(self, code: str):
        with self.lock:
            self.q.append((time.time(), code))
            self.flush()

    def flush(self):
        while self.q:
            ts, code = self.q[0]
            if time.time() - ts > self.max_age:
                log.warning("dropping stale scan %r (Pass unreachable for %ds)", code, self.max_age)
                self.q.popleft()
                continue
            try:
                res = self._post(code)
                log.info("scan %r -> %s: %s", code, res.get("action"), res.get("message"))
                self.q.popleft()
            except urllib.error.HTTPError as e:      # server answered: don't retry
                log.error("scan %r rejected: HTTP %s %s", code, e.code, e.read()[:200])
                self.q.popleft()
            except (urllib.error.URLError, OSError) as e:
                log.warning("Pass unreachable (%s); %d scan(s) queued", e, len(self.q))
                return


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="USB barcode scanner -> HTC")
    ap.add_argument("--url", default=os.environ.get("PASS_URL", "http://192.168.1.92:8787"))
    ap.add_argument("--token", default=os.environ.get("PASS_TOKEN", ""))
    ap.add_argument("--device", default=os.environ.get("PASS_SCANNER_DEVICE", "auto"),
                    help="auto | /dev/input/eventN | /dev/input/by-id/... | name:TEXT | usb:VVVV:PPPP"
                         " | serial:auto | serial:/dev/ttyACM0[@baud]")
    ap.add_argument("--no-grab", action="store_true",
                    default=os.environ.get("PASS_SCANNER_GRAB", "1") in ("0", "false", "no"))
    ap.add_argument("--list", action="store_true", help="list input devices and exit")
    ap.add_argument("--print", action="store_true", help="print scans instead of POSTing")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    if a.list:
        ports = list_serial_ports()
        if a.device.lower().startswith("serial:") or not os.path.isdir("/sys/class/input"):
            want, baud = parse_serial_spec(a.device if a.device.lower().startswith("serial:")
                                           else "serial:auto")
            pick = pick_serial(want, ports)
            for p in ports:
                print(f"{p}{'  <== picked' if p == pick else ''}")
            if not ports:
                print("no serial ports. Put the scanner in USB COM / virtual serial mode (a setup "
                      "barcode in its manual), plug the dongle in, and run --list again.")
            return 0
        devs = list_devices()
        pick = pick_device(a.device, devs)
        for d in devs:
            mark = "  <== picked" if pick and d.path == pick.path else ""
            print(f"{d.path:22} kbd={'y' if d.keyboard_like else 'n'} usb={d.vendor}:{d.product} "
                  f"{d.name!r}{mark}")
        if not pick:
            print(f"\nnothing matches --device {a.device!r}. Set PASS_SCANNER_DEVICE to "
                  "name:<part of the scanner's name> or its /dev/input/by-id/...-event-kbd path.")
        return 0
    handler = (lambda c: print(c, flush=True)) if a.print else Poster(a.url, a.token)
    reader = ScannerReader(handler, spec=a.device, do_grab=not a.no_grab)
    log.info("HTC scanner daemon: device=%s -> %s", a.device,
             "stdout" if a.print else handler.url)
    try:
        reader.run()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
