"""Keyboard-wedge scanner read straight from evdev (no browser focus)."""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from pass_app import hidscan
from pass_app.hidscan import (EV_KEY, KEY_ENTER, KEY_LEFTSHIFT, KeyDecoder, Poster, ScannerReader,
                              events_for_text, iter_events, list_devices, pack_event, parse_key_bitmap,
                              pick_device)

ROOT = Path(__file__).resolve().parents[2]


def decode_all(data: bytes, dec=None):
    dec = dec or KeyDecoder()
    return [c for t, ty, co, va in iter_events(data) if (c := dec.feed(ty, co, va, t))]


def test_decoder_pass_codes_and_shifted_symbols():
    for text in ("P4K7XQ2", "S9ZZ23A", "http://192.168.1.92:8787/retro/12", "a-b_c.d?code=XYZ"):
        assert decode_all(events_for_text(text)) == [text]


def test_two_scans_back_to_back():
    data = events_for_text("PABCDEF", t0=10) + events_for_text("SGHJKMN", t0=11)
    assert decode_all(data) == ["PABCDEF", "SGHJKMN"]


def test_repeat_and_release_ignored_and_keypad_digits():
    d = KeyDecoder()
    feed = [(EV_KEY, 30, 1), (EV_KEY, 30, 2), (EV_KEY, 30, 0),       # a (+autorepeat)
            (EV_KEY, 79, 1), (EV_KEY, 79, 0),                         # keypad 1
            (0, 0, 0),                                                # EV_SYN
            (EV_KEY, 96, 1)]                                          # keypad Enter
    out = [d.feed(*e, t=1.0) for e in feed]
    assert out[-1] == "a1" and not any(out[:-1])


def test_shift_held_across_keys_and_capslock():
    d = KeyDecoder()
    seq = [(KEY_LEFTSHIFT, 1), (30, 1), (30, 0), (48, 1), (48, 0), (KEY_LEFTSHIFT, 0),
           (58, 1), (58, 0), (46, 1), (46, 0), (KEY_ENTER, 1)]
    out = [d.feed(EV_KEY, c, v, t=1.0) for c, v in seq]
    assert out[-1] == "ABC"                                           # caps lock uppercases c


def test_stale_partial_is_dropped():
    d = KeyDecoder(idle_reset=1.0)
    d.feed(EV_KEY, 30, 1, t=0.0)                                      # stray "a"
    for i, c in enumerate((25, 2)):                                   # "p1" two seconds later
        d.feed(EV_KEY, c, 1, t=2.0 + i * 0.01)
    assert d.feed(EV_KEY, KEY_ENTER, 1, t=2.1) == "p1"


def test_empty_enter_gives_nothing():
    assert KeyDecoder().feed(EV_KEY, KEY_ENTER, 1, t=0) is None


def test_event_struct_roundtrip():
    raw = pack_event(1234.5, EV_KEY, 30, 1)
    assert len(raw) == hidscan.EVENT_SIZE
    (t, ty, co, va), = iter_events(raw)
    assert (ty, co, va) == (EV_KEY, 30, 1) and abs(t - 1234.5) < 1e-6


def test_key_bitmap_parse():
    bpl = hidscan.struct.calcsize("l") * 8
    bits = parse_key_bitmap(f"{1 << 2:x} {(1 << 28) | (1 << 30):x}")   # word1 bit2, word0 bits 28,30
    assert bits == {28, 30, bpl + 2}


def _fake_sysfs(tmp_path, devs):
    for ev, name, keyboard in devs:
        d = tmp_path / "sys" / ev / "device"
        (d / "capabilities").mkdir(parents=True)
        (d / "name").write_text(name + "\n")
        (d / "capabilities" / "key").write_text(f"{(1 << 28) | (1 << 30):x}\n" if keyboard else "0\n")
        (d / "id").mkdir()
        (d / "id" / "vendor").write_text("0c2e\n")
        (d / "id" / "product").write_text("0b61\n")
        (tmp_path / "dev").mkdir(exist_ok=True)
        (tmp_path / "dev" / ev).write_bytes(b"")
    return str(tmp_path / "sys"), str(tmp_path / "dev")


def test_auto_picks_scanner_never_a_plain_keyboard(tmp_path):
    sysr, devr = _fake_sysfs(tmp_path, [("event0", "Logitech USB Keyboard", True),
                                        ("event1", "Honeywell Barcode Scanner Consumer", False),
                                        ("event2", "Honeywell Barcode Scanner", True)])
    devs = list_devices(sysr, devr)
    assert pick_device("auto", devs).path.endswith("event2")
    assert pick_device("name:logitech", devs).path.endswith("event0")
    assert pick_device("usb:0c2e:0b61", devs).path.endswith("event0")
    sysr2, devr2 = _fake_sysfs(tmp_path / "k", [("event0", "Logitech USB Keyboard", True)])
    assert pick_device("auto", list_devices(sysr2, devr2)) is None


def test_reader_consumes_device_and_calls_handler(tmp_path):
    dev = tmp_path / "event7"
    dev.write_bytes(events_for_text("PQRSTVW") + events_for_text("S234567", t0=2000))
    got = []
    r = ScannerReader(got.append, spec=str(dev))
    r.consume_path(str(dev))                     # regular file: grab fails softly, EOF ends
    assert got == ["PQRSTVW", "S234567"]
    assert r.status.scans == 2 and r.status.last_code == "S234567" and not r.status.grabbed


def test_addon_scanner_drives_the_real_scan_loop(make_client, tmp_path):
    """Server-side reader -> core.scan: same result as the browser POST."""
    c = make_client(start_workers=False)
    p = c.post("/api/projects", json={"title": "Wipe counters", "tasks": ["Wipe counters"]}).json()
    c.post(f"/api/projects/{p['id']}/print-card")
    dev = tmp_path / "event3"
    dev.write_bytes(events_for_text(p["code"]))
    results = []
    ScannerReader(lambda code: results.append(c.core.scan(code)), spec=str(dev)).consume_path(str(dev))
    assert results[0]["action"] == "started"
    assert c.get("/api/state").json()["last_scan"]["code"] == p["code"]


def test_health_reports_scanner_off_by_default(client):
    assert client.get("/api/health").json()["scanner"]["spec"].startswith("off")


def test_addon_options_map_scanner():
    from pass_app.addon import options_to_env
    assert options_to_env({})["PASS_SCANNER_DEVICE"] == "auto"
    assert options_to_env({"scanner_device": "off"})["PASS_SCANNER_DEVICE"] == ""
    e = options_to_env({"scanner_device": "name:Barcode", "scanner_grab": False})
    assert e["PASS_SCANNER_DEVICE"] == "name:Barcode" and e["PASS_SCANNER_GRAB"] == "0"


def test_daemon_poster_posts_json_with_token():
    seen = []

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            seen.append((self.path, json.loads(body), self.headers.get("X-Pass-Token")))
            out = json.dumps({"ok": True, "action": "started", "message": "ok"}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        post = Poster(f"http://127.0.0.1:{srv.server_port}", token="TESTTOKEN")
        post("PABCDEF")
        assert seen == [("/api/scan", {"code": "PABCDEF"}, "TESTTOKEN")] and not post.q
    finally:
        srv.shutdown()


def test_daemon_poster_queues_when_pass_is_down():
    post = Poster("http://127.0.0.1:9", timeout=0.5)      # discard port: refused
    post("PABCDEF")
    assert [c for _, c in post.q] == ["PABCDEF"]


def test_daemon_copy_matches_addon_module():
    daemon = ROOT.parent / "tools" / "scanner" / "pass-scanner.py"
    assert daemon.exists(), daemon                       # repo layout: addon/ and tools/ side by side
    assert daemon.read_bytes() == (ROOT / "app" / "pass_app" / "hidscan.py").read_bytes()


# ------------------------------------------------------------------ serial mode (USB COM dongle)
import os  # noqa: E402

from conftest import Helper  # noqa: E402
from pass_app.hidscan import LineDecoder, parse_serial_spec, pick_serial  # noqa: E402


def test_line_decoder():
    d = LineDecoder()
    assert d.feed(b"\x02S234567\x03\r\nC2") == ["S234567"]       # STX/ETX wrapper, CRLF
    assert d.feed(b"22222\r") == ["C222222"]                       # split across reads, CR only
    assert d.feed(b"\n\n") == []                                   # blank lines ignored
    assert d.feed(b"RETRO:4") == [] and d.flush() == ["RETRO:4"]  # no terminator: taken when quiet
    assert d.flush() == []


def test_serial_spec():
    assert parse_serial_spec("serial:auto") == ("auto", 9600)
    assert parse_serial_spec("serial:") == ("auto", 9600)
    assert parse_serial_spec("serial:/dev/ttyACM0@115200") == ("/dev/ttyACM0", 115200)
    assert parse_serial_spec("serial:/dev/cu.usbmodem14101") == ("/dev/cu.usbmodem14101", 9600)
    assert pick_serial("auto", ["/dev/ttyACM0", "/dev/ttyACM1"]) == "/dev/ttyACM0"
    assert pick_serial("auto", []) is None
    assert pick_serial("/nope/ttyX", []) is None


def _pty():
    master, slave = os.openpty()
    return master, slave, os.ttyname(slave)


def test_serial_reader_reads_lines_from_a_tty():
    master, slave, path = _pty()
    got = []
    r = ScannerReader(got.append, spec=f"serial:{path}")
    t = threading.Thread(target=r.consume_serial, args=(path, 9600), daemon=True)
    t.start()
    time.sleep(0.2)
    os.write(master, b"S234567\r\nC222222\r\n")
    os.write(master, b"SABCDEF")                      # no line ending at all
    deadline = time.time() + 3
    while len(got) < 3 and time.time() < deadline:
        time.sleep(0.05)
    r.stop()
    t.join(2)
    os.close(master)
    os.close(slave)
    assert got == ["S234567", "C222222", "SABCDEF"]
    assert r.status.connected and r.status.scans == 3 and r.status.grabbed is False


def test_addon_serial_scanner_drives_the_scan_loop(make_client):
    master, slave, path = _pty()
    c = make_client(start_workers=True, scanner_device=f"serial:{path}")
    try:
        h = Helper(c)
        p = h.project("Serial", ["one"])
        deadline = time.time() + 5
        while not c.get("/api/health").json()["scanner"].get("connected") and time.time() < deadline:
            time.sleep(0.05)
        os.write(master, (p["code"] + "\r\n").encode())
        while h.get(p["id"])["tasks"][0]["status"] != "in_progress" and time.time() < deadline:
            time.sleep(0.05)
        assert h.get(p["id"])["tasks"][0]["status"] == "in_progress"
        sc = c.get("/api/health").json()["scanner"]
        assert sc["device"] == path and sc["last_code"] == p["code"]
    finally:
        c.app.state.scanner.stop()
        os.close(master)
        os.close(slave)
