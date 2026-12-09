"""Printouts: sizes, distinct types, and real scannable QR codes."""
import zxingcpp
from PIL import Image

from pass_app import render
from pass_app.printers import escpos_raster_bytes, make_adapter


def decode(img):
    return [r.text for r in zxingcpp.read_barcodes(img.convert("L"))]


def test_receipt_widths_and_card_size():
    imgs = [render.task_slip(code="SABC234", task="Wipe the counter", project="Kitchen", step=2, steps=3),
            render.retro_slip(project="Kitchen", done_tasks=["a", "b"], form_url="http://x/retro/1", code="SR2D3F4"),
            render.reminder_slip(title="Meds", when="8:30 PM"),
            render.notification_slip(title="Washer done"),
            render.void_notice(code="SABC234", task="t", project="p")]
    assert all(i.width == render.RECEIPT_W for i in imgs)
    card = render.card_label(code="CABC234", title="A very long project title " * 4, steps=3)
    assert card.size == (render.CARD_W, render.CARD_H)


def test_qr_codes_scan_back():
    assert decode(render.task_slip(code="SXYZ789", task="t", project="p")) == ["SXYZ789"]
    assert decode(render.card_label(code="CKG65TH", title="Reset the kitchen counter", steps=3)) == ["CKG65TH"]
    assert decode(render.retro_slip(project="p", done_tasks=["t"], form_url="http://h:8787/retro/3",
                                    code="S2345AB")) == ["http://h:8787/retro/3"]


def test_reminder_and_notification_have_no_qr_unless_checkoff():
    assert decode(render.reminder_slip(title="Meds")) == []
    assert decode(render.notification_slip(title="Hi")) == []
    assert decode(render.reminder_slip(title="Bins", code="SBINS22")) == ["SBINS22"]


def test_escpos_raster_bytes():
    img = Image.new("L", (576, 10), 255)
    img.putpixel((0, 0), 0)
    data = escpos_raster_bytes(img)
    assert data.startswith(b"\x1b@\x1dv0\x00") and data.endswith(b"\x1dV\x42\x00")
    hdr = data[2:10]
    assert hdr[4:6] == bytes([72, 0]) and hdr[6:8] == bytes([10, 0])  # 72 bytes/row, 10 rows
    assert data[10] == 0x80                                         # first pixel black


def test_escpos_adapter_sends_to_socket():
    import socket
    import threading
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    got = bytearray()

    def serve():
        conn, _ = srv.accept()
        while chunk := conn.recv(65536):
            got.extend(chunk)
        conn.close()
    t = threading.Thread(target=serve)
    t.start()
    a = make_adapter(f"escpos://127.0.0.1:{srv.getsockname()[1]}")
    img = render.notification_slip(title="hello")
    a.send(None, img)
    t.join(5)
    srv.close()
    assert bytes(got) == escpos_raster_bytes(img)
