"""TSPL (Polono PL80E label printer), ESC/POS (network receipt printer), adapter config."""
import socket
import threading
import time

import zxingcpp
from PIL import Image, ImageDraw

from pass_app import render
from pass_app.addon import options_to_env
from pass_app.printers import (Cups, EscPosNetwork, PngOnly, Printers, Tspl, _send_tcp,
                               describe_tspl, escpos_raster_bytes, make_adapter, thin_solids,
                               to_1bit, tspl_bitmap_job, tspl_diag_job)


def parse_tspl(job: bytes):
    """-> (header text before the first BITMAP, [(x, y, wb, h, mode, data)], tail)."""
    bands, i = [], job.index(b"BITMAP ")
    header = job[:i].decode()
    while job.startswith(b"BITMAP ", i):
        j = i
        for _ in range(5):
            j = job.index(b",", j) + 1
        x, y, wb, h, mode = (int(v) for v in job[i + 7:j - 1].decode().split(","))
        data = job[j:j + wb * h]
        assert len(data) == wb * h and job[j + wb * h:j + wb * h + 2] == b"\r\n"
        bands.append((x, y, wb, h, mode, data))
        i = j + wb * h + 2
    return header, bands, job[i:]


def assemble(bands, wb, h, white=0xFF):
    """Rebuild the full label bitmap from BITMAP bands (missing bands = white)."""
    buf = bytearray([white]) * (wb * h)
    for x, y, bwb, bh, _, data in bands:
        assert x == 0 and bwb == wb
        buf[y * wb:(y + bh) * wb] = data
    return bytes(buf)


HEAD = ("\r\nSIZE 100 mm,150 mm\r\nGAP 3 mm,0 mm\r\nDIRECTION 0,0\r\nREFERENCE 0,0\r\n"
        "SET TEAR ON\r\nSPEED 3\r\nDENSITY 8\r\nCLS\r\n")


def test_tspl_header_matches_pl80e_filter_and_bands():
    img = Image.new("L", (800, 1200), 255)
    img.putpixel((5, 5), 0)
    img.putpixel((5, 1100), 0)
    header, bands, tail = parse_tspl(tspl_bitmap_job(img))
    assert header == HEAD                        # leading CRLF resync, Polono header order
    assert tail == b"PRINT 1,1\r\n"
    # 1198 rows (2 kept clear at the bottom edge) in 200-row bands; all-white bands skipped
    assert [(b[1], b[3]) for b in bands] == [(0, 200), (1000, 198)]
    assert all(b[2] == 100 and b[4] == 1 for b in bands)
    single = parse_tspl(tspl_bitmap_job(img, band_rows=0))[1]
    assert [(b[1], b[2], b[3]) for b in single] == [(0, 100, 1198)]


def test_tspl_polarity_bit0_is_a_dot_and_invert_option():
    img = Image.new("L", (800, 1200), 255)
    img.putpixel((0, 0), 0)          # one black dot, top-left
    img.putpixel((15, 0), 0)         # last bit of byte 1
    _, bands, _ = parse_tspl(tspl_bitmap_job(img))
    data = bands[0][5]
    assert data[0] == 0b01111111 and data[1] == 0b11111110 and set(data[2:]) == {0xFF}
    _, inv, _ = parse_tspl(tspl_bitmap_job(img, invert=True))
    assert len(inv) == 1 and inv[0][5][0] == 0b10000000 and inv[0][5][1] == 0b00000001
    assert set(inv[0][5][2:]) == {0x00}


def test_tspl_options_and_fit_other_sizes():
    img = Image.new("L", (812, 1218), 0)
    job = tspl_bitmap_job(img, width_mm=101.6, height_mm=152.4, gap_mm=2, density=10, speed=4,
                          copies=2, band_rows=300, thin=0)
    header, bands, tail = parse_tspl(job)
    assert "SIZE 101.6 mm,152.4 mm" in header and "GAP 2 mm,0 mm" in header
    assert "DENSITY 10" in header and "SPEED 4" in header
    assert [(b[2], b[3]) for b in bands] == [(101, 300)] * 4 + [(101, 17)]   # 1217 rows
    assert tail == b"PRINT 1,2\r\n"


def test_thin_solids_hatches_big_black_areas_only():
    img = Image.new("L", (800, 300), 255)
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, 799, 99], fill=0)          # full-width solid bar: must be thinned
    d.rectangle([0, 150, 299, 249], fill=0)       # 37% wide block: rows under the limit
    bw = thin_solids(to_1bit(img), 0.5)
    px = bw.convert("L").tobytes()
    row = lambda y: px[y * 800:(y + 1) * 800].count(0) / 800
    assert row(0) == 1.0 and row(99) == 1.0       # 2-dot solid rim kept: crisp edges
    assert 0.49 <= row(50) <= 0.52                # interior hatched to ~50%
    assert row(200) == 300 / 800                  # narrower block untouched
    assert thin_solids(to_1bit(img), 0) is not None and \
        thin_solids(to_1bit(img), 0).convert("L").tobytes() == to_1bit(img).convert("L").tobytes()


def test_card_has_no_solid_header_and_low_heater_load():
    card = render.card_label(code="CKG65TH", title="Reset the kitchen counter", steps=3)
    _, bands, _ = parse_tspl(tspl_bitmap_job(card))
    full = assemble(bands, 100, 1198)
    back = Image.frombytes("1", (800, 1198), full).convert("L").tobytes()
    rows = [back[y * 800:(y + 1) * 800].count(0) / 800 for y in range(1198)]
    assert sum(r > 0.5 for r in rows) <= 16       # only the thin border/rule lines
    assert max(sum(r > 0.5 for r in rows[y:y + 24]) for y in range(0, 1174)) <= 8  # no thick bars


def test_tspl_card_bitmap_still_scans():
    """Decode the BITMAP bands back into pixels: the card's QR must survive the trip."""
    card = render.card_label(code="CKG65TH", title="Reset the kitchen counter", steps=3)
    assert card.size == (800, 1200)   # native PL80E dot grid
    _, bands, _ = parse_tspl(tspl_bitmap_job(card))
    back = Image.frombytes("1", (800, 1198), assemble(bands, 100, 1198))   # 1 = white, same as PIL
    assert [r.text for r in zxingcpp.read_barcodes(back.convert("L"))] == ["CKG65TH"]


def test_tspl_diag_jobs():
    assert tspl_diag_job("text") == (
        b"\r\nSIZE 100 mm,150 mm\r\nGAP 3 mm,0 mm\r\nCLS\r\nBOX 40,40,760,330,4\r\n"
        b'TEXT 72,80,"3",0,2,2,"THE PASS TEST"\r\nTEXT 72,180,"2",0,1,1,"TSPL text diagnostic"\r\n'
        b'TEXT 72,230,"2",0,1,1,"d=- s=-"\r\nPRINT 1\r\n')
    bm = tspl_diag_job("bitmap", density=6, speed=2)
    assert b"SPEED 2\r\nDENSITY 6\r\nCLS" in bm and bm.count(b"BITMAP") == 1
    _, bands, tail = parse_tspl(bm)
    assert [(b[0], b[1], b[2], b[3]) for b in bands] == [(300, 400, 25, 200)] and tail == b"PRINT 1\r\n"
    assert b"BAR 0,400,800,40\r\n" in tspl_diag_job("solid")
    d = describe_tspl(tspl_bitmap_job(render.card_label(code="CABC234", title="t")))
    assert "SIZE 100 mm,150 mm | GAP 3 mm,0 mm" in d and "BITMAP 0,0,100,200,1,<20000 bytes>" in d
    assert d.endswith("PRINT 1,1 | ")  or d.endswith("PRINT 1,1")


def test_tspl_writes_to_device_node(tmp_path):
    dev = tmp_path / "lp0"
    dev.write_bytes(b"")
    a = make_adapter(f"tspl:{dev}?density=12&speed=3&gap_mm=2.5&band_rows=100&thin=0.4")
    assert isinstance(a, Tspl) and a.job_opts == {"density": 12, "speed": 3, "gap_mm": 2.5,
                                                  "band_rows": 100, "thin": 0.4}
    assert a.watch == 0 and not a.is_node
    assert make_adapter("tspl:/dev/usb/lp0").watch == 5.0
    img = render.card_label(code="CABC234", title="t")
    res = a.send(None, img)
    assert dev.read_bytes() == tspl_bitmap_job(img, density=12, speed=3, gap_mm=2.5, band_rows=100, thin=0.4)
    assert "wrote" in res and a.status()["ok"]


def test_tspl_detects_printer_reset_after_job(tmp_path):
    """The PL80E failure mode: write succeeds, then the printer reboots and drops off USB."""
    dev = tmp_path / "lp0"
    dev.write_bytes(b"")
    a = Tspl(device=str(dev), watch=2.0, retries=1)

    def unplug():
        while dev.exists() and dev.stat().st_size == 0:
            time.sleep(0.01)
        time.sleep(0.3)
        dev.unlink()
    threading.Thread(target=unplug, daemon=True).start()
    res = a.send_raw(tspl_diag_job("text"), raise_on_drop=False)
    assert res["ok"] is False and 0.2 <= res["dropped_after_s"] < 2.0
    assert "dropped off USB" in res["result"]
    dev.write_bytes(b"")
    threading.Thread(target=unplug, daemon=True).start()
    p = Printers(tmp_path / "out", label_uri=f"tspl:{dev}?watch=2&retries=1", start_worker=False)
    p.output("label", "card", render.card_label(code="CABC234", title="t"), "x")
    assert p.history[-1]["ok"] is False and "reset" in p.history[-1]["result"]


def test_label_diagnostic_endpoint(make_client, tmp_path):
    dev = tmp_path / "lp0"
    dev.write_bytes(b"")
    c = make_client(start_workers=False, label_printer=f"tspl:{dev}?density=10&speed=5")
    r = c.post("/api/printers/label-diagnostic", json={"variant": "text"}).json()
    assert r["ok"] and r["variant"] == "text" and "BITMAP" not in r["job"]
    assert dev.read_bytes() == tspl_diag_job("text")
    dev.write_bytes(b"")
    r = c.post("/api/printers/label-diagnostic", json={"variant": "bitmap"}).json()
    assert r["ok"] and "BITMAP 300,400,25,200,1,<5000 bytes>" in r["job"]
    dev.write_bytes(b"")
    r = c.post("/api/printers/label-diagnostic",
               json={"variant": "card", "density": 6, "speed": 2, "band_rows": 0}).json()
    assert r["ok"] and "SPEED 2 | DENSITY 6" in r["job"] and "BITMAP 0,0,100,1198,1," in r["job"]
    assert c.post("/api/printers/label-diagnostic", json={"variant": "nope"}).status_code == 400
    assert c.core.printers.history[-1]["file"] == "diagnostic:card"
    png = make_client(start_workers=False)
    assert png.post("/api/printers/label-diagnostic", json={}).status_code == 400   # not tspl


def test_tspl_missing_device_fails_cleanly(tmp_path):
    a = Tspl(device=str(tmp_path / "nope"), retries=1)
    st = a.status()
    assert st["ok"] is False
    p = Printers(tmp_path / "out", label_uri=f"tspl:{tmp_path / 'nope'}?retries=1", start_worker=False)
    path = p.output("label", "card", render.card_label(code="CABC234", title="t"), "x")
    assert path.exists() and p.history[-1]["ok"] is False   # PNG kept, failure recorded


def _sink():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    got = []

    def serve():
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            buf = bytearray()
            while chunk := conn.recv(65536):
                buf.extend(chunk)
            got.append(bytes(buf))
            conn.close()
    threading.Thread(target=serve, daemon=True).start()
    return srv, got


def test_tspl_over_tcp():
    srv, got = _sink()
    a = make_adapter(f"tspl://127.0.0.1:{srv.getsockname()[1]}")
    img = render.card_label(code="CABC234", title="t")
    a.send(None, img)
    srv.close()
    assert got[0] == tspl_bitmap_job(img)


def test_escpos_job_for_576_slips_and_cut_modes():
    img = Image.new("L", (576, 10), 255)
    img.putpixel((0, 0), 0)
    data = escpos_raster_bytes(img)
    assert data.startswith(b"\x1b@\x1dv0\x00") and data.endswith(b"\x1bd\x03\x1dV\x42\x00")
    assert data[6:10] == bytes([72, 0, 10, 0]) and data[10] == 0x80
    assert escpos_raster_bytes(img, cut="full").endswith(b"\x1dV\x41\x00")
    assert len(escpos_raster_bytes(img, cut="none", feed=0)) == 2 + 8 + 72 * 10   # no feed, no cut
    tall = Image.new("L", (576, 600), 255)
    assert escpos_raster_bytes(tall, band=256).count(b"\x1dv0\x00") == 3   # 256+256+88
    wide = escpos_raster_bytes(Image.new("L", (800, 100), 255), width=576)
    assert wide[6:8] == bytes([72, 0])                                     # scaled to 576


def test_escpos_adapter_uri_and_send():
    a = make_adapter("escpos://192.168.1.87?cut=full&width=512")
    assert isinstance(a, EscPosNetwork) and (a.host, a.port, a.cut, a.width) == ("192.168.1.87", 9100, "full", 512)
    srv, got = _sink()
    a = make_adapter(f"escpos://127.0.0.1:{srv.getsockname()[1]}")
    slip = render.task_slip(code="SABC234", task="Wipe the counter", project="Kitchen")
    a.send(None, slip)
    srv.close()
    assert got[0] == escpos_raster_bytes(slip, width=576)


def test_escpos_retries_then_reports_unreachable():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()   # nothing listening -> refused
    try:
        _send_tcp("127.0.0.1", port, b"x", timeout=1, retries=2)
        assert False
    except ConnectionError as e:
        assert "after 2 tries" in str(e)


def test_cups_and_png_adapters():
    c = make_adapter("cups://PL80E@172.30.32.1:631")
    assert isinstance(c, Cups) and c.cmd("/x.png") == ["lp", "-h", "172.30.32.1:631", "-d", "PL80E",
                                                        "-o", "fit-to-page", "/x.png"]
    assert isinstance(make_adapter("png"), PngOnly)


def test_addon_options_to_env():
    env = options_to_env({
        "receipt_printer": "escpos", "receipt_host": "192.168.1.87", "receipt_port": 9100,
        "receipt_cut": "partial", "label_printer": "tspl_usb", "label_device": "/dev/usb/lp0",
        "label_density": 10, "label_speed": 5, "label_gap_mm": 3, "label_invert": False,
        "label_band_rows": 200, "label_thin": 0.5,
        "base_url": "http://192.168.1.92:8787", "token": "t", "webhooks": ["https://a/b", " "],
        "mid_task": "note"})
    assert env["PASS_RECEIPT_PRINTER"] == "escpos://192.168.1.87:9100?cut=partial&width=576"
    assert env["PASS_LABEL_PRINTER"].startswith(
        "tspl:/dev/usb/lp0?density=10&speed=5&band_rows=200&thin=0.5&gap_mm=3&invert=0")
    assert env["PASS_WEBHOOKS"] == "https://a/b" and env["PASS_DB"] == "/data/pass.db"
    a = make_adapter(env["PASS_LABEL_PRINTER"])
    assert isinstance(a, Tspl) and a.device == "/dev/usb/lp0" and a.job_opts["invert"] is False
    assert a.job_opts["band_rows"] == 200 and a.job_opts["thin"] == 0.5 and a.watch == 5.0
    assert "density=8&speed=3" in options_to_env({"label_printer": "tspl_usb"})["PASS_LABEL_PRINTER"]
    assert options_to_env({"label_printer": "cups", "cups_queue": "PL80E",
                           "cups_server": "172.30.32.1:631"})["PASS_LABEL_PRINTER"] == "cups://PL80E@172.30.32.1:631"
    assert options_to_env({"receipt_printer": "png"})["PASS_RECEIPT_PRINTER"] == "png"


def test_printer_endpoints(client):
    st = client.get("/api/printers").json()
    assert st["devices"]["receipt"]["adapter"] == "png" and st["devices"]["label"]["ok"]
    r = client.post("/api/printers/test", json={"device": "label"}).json()
    assert r["png"].endswith(".png")
    assert client.post("/api/printers/test", json={"device": "fax"}).status_code == 400


def test_ingress_prefix_on_retro_pages(h):
    p = h.project("P", ["x"])
    h.finish(h.scan(p["code"])["slip_code"])
    hdr = {"X-Ingress-Path": "/api/hassio_ingress/abc"}
    page = h.c.get(f"/retro/{p['id']}", headers=hdr).text
    assert f'action="/api/hassio_ingress/abc/retro/{p["id"]}"' in page
    r = h.c.post(f"/retro/{p['id']}", content="went_well=ok", follow_redirects=False,
                 headers={**hdr, "Content-Type": "application/x-www-form-urlencoded"})
    assert r.headers["location"] == f"/api/hassio_ingress/abc/retro/{p['id']}"
