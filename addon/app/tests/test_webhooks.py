import hashlib
import hmac
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

from conftest import Helper


def test_outbound_webhooks_fire_with_signature(make_client):
    got = []

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            got.append((dict(self.headers), body))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    c = make_client(start_workers=True)
    url = f"http://127.0.0.1:{srv.server_port}/hook"
    w = c.post("/api/webhooks", json={"url": url, "events": "task.*,project.closed", "secret": "k"})
    assert w.status_code == 201
    h = Helper(c)
    p = h.project("P", ["x"])
    h.finish(h.scan(p["code"])["slip_code"])
    c.post(f"/api/projects/{p['id']}/retro", json={})
    c.core.events.drain()
    srv.shutdown()
    types = [json.loads(b)["event"] for _, b in got]
    assert "task.created" in types and "task.started" in types and "task.done" in types
    assert "project.closed" in types and "scan.received" not in types   # filter respected
    hdrs, body = got[0]
    sig = hmac.new(b"k", body, hashlib.sha256).hexdigest()
    assert hdrs["X-Pass-Signature"] == "sha256=" + sig
    done = next(json.loads(b) for _, b in got if json.loads(b)["event"] == "task.done")
    assert done["data"]["task"]["status"] == "done" and done["data"]["project"]["code"] == p["code"]
    assert c.get("/api/webhooks/deliveries").json()[0]["status_code"] == 200
    assert c.delete(f"/api/webhooks/{w.json()['id']}").json()["ok"]


def test_event_feed_pollable(client):
    h = Helper(client)
    h.project("P", ["x"])
    ev = client.get("/api/events").json()
    assert [e["event"] for e in ev][:2] == ["project.created", "task.created"]
    assert client.get(f"/api/events?since_id={ev[-1]['id']}").json() == []
