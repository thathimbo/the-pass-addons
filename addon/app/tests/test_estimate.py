"""v0.4.0: step estimates from Home Assistant's AI (faked here), schema migration,
and side effects (webhooks, paper) only after a commit."""
import json
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from conftest import Helper

from pass_app.db import Database
from pass_app.estimate import Estimator, HAClient, build_prompt, clamp_round, first_number


# ------------------------------------------------------------------ fake Home Assistant
class FakeHA:
    """Answers the two HA endpoints HTC uses. `reply` decides the answer per request."""

    def __init__(self, reply):
        self.calls = []
        fake = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])) or b"{}")
                fake.calls.append({"path": self.path, "auth": self.headers.get("Authorization"),
                                   "body": body})
                code, out = reply(self.path, body)
                data = json.dumps(out).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass

        self.srv = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_port}/api"

    def close(self):
        self.srv.shutdown()


def ai_task_reply(minutes):
    def reply(path, body):
        assert path.startswith("/api/services/ai_task/generate_data")
        return 200, {"changed_states": [], "service_response": {"conversation_id": "x",
                                                                "data": {"minutes": minutes}}}
    return reply


def conversation_reply(text):
    def reply(path, body):
        assert path == "/api/conversation/process"
        return 200, {"response": {"response_type": "action_done",
                                  "speech": {"plain": {"speech": text}}}, "conversation_id": "x"}
    return reply


@pytest.fixture
def ha():
    made = []

    def _make(reply):
        f = FakeHA(reply)
        made.append(f)
        return f
    yield _make
    for f in made:
        f.close()


def tasks_of(h, pid):
    return h.get(pid)["tasks"]


# ------------------------------------------------------------------ parsing
def test_clamp_round_and_number_parsing():
    assert clamp_round(22) == 20 and clamp_round(23) == 25 and clamp_round("40") == 40
    assert clamp_round(1) == 5 and clamp_round(999) == 180
    assert clamp_round(None) is None and clamp_round("soon") is None and clamp_round(-3) is None
    assert first_number("About 20 minutes.") == 20
    assert first_number("1.5 hours") == 90 and first_number("1h 30m") == 90
    assert first_number("no idea") is None


def test_prompt_carries_the_context():
    p = build_prompt({"title": "Sand the shelf", "first_step": "Find the sandpaper",
                      "project_title": "Bookshelf", "project_notes": "pine",
                      "other_steps": ["Stain it", "Hang it"]})
    for s in ("Sand the shelf", "Find the sandpaper", "Bookshelf", "pine", "Stain it", "5-180"):
        assert s in p


# ------------------------------------------------------------------ order: given > AI > default
def test_ai_task_entity_estimates_each_step(make_client, ha):
    fake = ha(ai_task_reply(42))
    c = make_client(start_workers=False, estimate_agent="ai_task.openai_ai_task",
                    ha_url=fake.url, ha_token="tok")
    h = Helper(c)
    p = h.project("Bookshelf", ["Sand it", {"title": "Stain it", "estimate_min": 15}])
    t = tasks_of(h, p["id"])
    assert (t[0]["estimate_min"], t[0]["estimate_source"]) == (40, "ai")      # 42 -> 40
    assert (t[1]["estimate_min"], t[1]["estimate_source"]) == (15, "given")   # no AI call
    assert len(fake.calls) == 1
    call = fake.calls[0]
    assert call["auth"] == "Bearer tok" and call["path"].endswith("?return_response")
    assert call["body"]["entity_id"] == "ai_task.openai_ai_task"
    assert "Sand it" in call["body"]["instructions"] and "Stain it" in call["body"]["instructions"]
    assert call["body"]["structure"]["minutes"]["required"] is True
    r = h.scan(p["code"])
    assert "~40 min" in r["message"]
    ev = [e for e in c.get("/api/events?limit=500").json() if e["event"] == "task.estimated"]
    assert [e["data"]["source"] for e in ev] == ["ai"]
    assert c.get("/api/health").json()["estimates"]["enabled"] is True


def test_conversation_agent(make_client, ha):
    fake = ha(conversation_reply("I'd say about 1 hour."))
    c = make_client(start_workers=False, estimate_agent="conversation.openai_conversation",
                    ha_url=fake.url, ha_token="tok")
    h = Helper(c)
    p = h.project("Taxes", ["Gather the forms"])
    assert tasks_of(h, p["id"])[0]["estimate_min"] == 60
    body = fake.calls[0]["body"]
    assert body["agent_id"] == "conversation.openai_conversation" and "Gather the forms" in body["text"]


def test_capture_and_add_task_get_estimates(make_client, ha):
    fake = ha(conversation_reply("10"))
    c = make_client(start_workers=False, estimate_agent="conversation.x", ha_url=fake.url,
                    ha_token="tok")
    h = Helper(c)
    r = c.post("/api/tasks", json={"title": "Call the dentist"}).json()
    pid = r["project"]["id"] if "project" in r else r["id"]
    assert tasks_of(h, pid)[0]["estimate_min"] == 10
    t = c.post(f"/api/projects/{pid}/tasks", json={"title": "Book it", "estimate_min": 7}).json()
    assert t["estimate_min"] == 5 and t["estimate_source"] == "given"
    t = c.patch(f"/api/tasks/{t['id']}", json={"estimate_min": 33}).json()
    assert t["estimate_min"] == 35 and t["estimate_source"] == "given"


def test_ha_error_falls_back_to_default(make_client, ha):
    fake = ha(lambda path, body: (500, {"message": "agent not found"}))
    c = make_client(start_workers=False, estimate_agent="conversation.gone", ha_url=fake.url,
                    ha_token="tok", estimate_default_min=30)
    h = Helper(c)
    p = h.project("P", ["x"])
    t = tasks_of(h, p["id"])[0]
    assert (t["estimate_min"], t["estimate_source"]) == (30, "default")
    assert "HTTPError" in c.get("/api/health").json()["estimates"]["last_error"]


def test_ai_off_uses_default(client):
    h = Helper(client)
    p = h.project("P", ["x"])
    assert tasks_of(h, p["id"])[0]["estimate_source"] == "default"
    assert client.get("/api/health").json()["estimates"]["agent"] == "off"


def test_slow_ai_slip_prints_with_default_and_keeps_it():
    stored = {}
    gate = threading.Event()

    def slow_ask(client, agent, ctx):
        gate.wait(5)
        return 50

    est = Estimator("conversation.slow", 25, HAClient("http://ha", "tok"),
                    lambda tid, m, src: stored.setdefault(tid, (m, src)), ask=slow_ask)
    t0 = time.time()
    assert est.wait(1, {"title": "x"}, timeout=0.2) == (25, "default")   # slip can't wait forever
    assert time.time() - t0 < 2
    stored[1] = (25, "default")          # what core does at print time
    gate.set()
    est.drain(5)
    assert stored[1] == (25, "default")  # the late answer doesn't change a printed slip


def test_fast_ai_answer_is_used_at_print_time():
    est = Estimator("conversation.fast", 25, HAClient("http://ha", "tok"),
                    lambda *a: None, ask=lambda c, a, ctx: 15)
    assert est.wait(7, {"title": "x"}, timeout=3) == (15, "ai")


def test_slip_print_waits_for_pending_estimate(make_client, ha):
    """Async worker on: the card scan picks up an estimate that lands within the wait."""
    def reply(path, body):
        time.sleep(0.3)
        return conversation_reply("35")(path, body)
    fake = ha(reply)
    c = make_client(start_workers=True, estimate_agent="conversation.x", ha_url=fake.url,
                    ha_token="tok")
    h = Helper(c)
    p = h.project("P", ["x"])
    r = h.scan(p["code"])
    assert r["task"]["estimate_min"] == 35 and r["task"]["estimate_source"] == "ai"


def test_slip_shows_the_estimate(client):
    from pass_app import render
    kw = dict(code="S234567", task="Sand it", project="Bookshelf", step=1, steps=2)
    plain = render.task_slip(**kw)
    timed = render.task_slip(**kw, estimate_min=20)
    assert timed.height > plain.height + 40          # the ~20 MIN line is on the slip
    h = Helper(client)
    p = h.project("P", [{"title": "x", "estimate_min": 20}])
    assert Path(h.scan(p["code"])["printouts"][0]).exists()


# ------------------------------------------------------------------ migration
def test_migrates_a_v0_3_2_database(tmp_path):
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.executescript((Path(__file__).parent / "fixtures" / "schema_v0_3_2.sql").read_text())
    old.execute("INSERT INTO projects(id,code,title,status) VALUES(1,'C222222','Old','todo')")
    old.execute("INSERT INTO tasks(project_id,title,status) VALUES(1,'old step','todo')")
    old.commit()
    old.close()
    db = Database(path)
    task_cols = {r[1] for r in db.conn.execute("PRAGMA table_info(tasks)")}
    proj_cols = {r[1] for r in db.conn.execute("PRAGMA table_info(projects)")}
    assert {"estimate_min", "estimate_source"} <= task_cols and "due" in proj_cols
    assert db.one("SELECT name FROM sqlite_master WHERE name='sessions'")
    t = db.one("SELECT * FROM tasks")
    assert t["title"] == "old step" and t["estimate_min"] is None and t["estimate_source"] == ""
    Database(path)   # opening again is a no-op


def test_old_steps_get_backfilled(make_client, tmp_path):
    c = make_client(start_workers=False)
    core = c.core
    h = Helper(c)
    p = h.project("P", ["a", "b"])
    core.db.run("UPDATE tasks SET estimate_min=NULL, estimate_source=''")
    core._backfill_estimates()
    assert [t["estimate_min"] for t in tasks_of(h, p["id"])] == [25, 25]


# ------------------------------------------------------------------ after commit only
def test_rolled_back_work_sends_no_webhooks_and_no_paper(client):
    core = client.core
    client.post("/api/webhooks", json={"url": "http://127.0.0.1:9/hook", "events": "*"})
    sent = []
    core.printers.dispatch = lambda *a: sent.append(a)
    with pytest.raises(RuntimeError):
        with core.lock, core.db.tx():
            core.events.emit("webhook.test", {"n": 1})
            core._print("receipt", "note", __import__("PIL.Image").Image.new("1", (8, 8)), "x")
            raise RuntimeError("boom")
    assert core.events._q.qsize() == 0 and sent == []
    with core.lock, core.db.tx():
        core.events.emit("webhook.test", {"n": 2})
        core._print("receipt", "note", __import__("PIL.Image").Image.new("1", (8, 8)), "y")
        assert core.events._q.qsize() == 0 and sent == []    # nothing until the commit
    assert core.events._q.qsize() == 1 and len(sent) == 1


def test_failed_scan_leaves_no_trace(client, monkeypatch):
    core = client.core
    h = Helper(client)
    p = h.project("P", ["x"])
    client.post("/api/webhooks", json={"url": "http://127.0.0.1:9/hook", "events": "*"})
    sent = []
    core.printers.dispatch = lambda *a: sent.append(a)

    def broken(*a, **k):
        raise RuntimeError("printer render blew up")
    monkeypatch.setattr("pass_app.render.task_slip", broken)
    with pytest.raises(RuntimeError):
        core.scan(p["code"])
    assert sent == [] and core.events._q.qsize() == 0
    assert h.get(p["id"])["tasks"][0]["status"] == "todo"


# ------------------------------------------------------------------ title-only: AI writes the steps
def test_title_only_project_gets_ai_steps(make_client, ha):
    def reply(path, body):
        if body.get("task_name") == "HTC project breakdown":
            return 200, {"service_response": {"data": {"steps": [
                {"title": "Pull the tax folder off the shelf", "minutes": 5},
                {"title": "Log in to the bank and download the 1099", "minutes": 12},
                {"title": "Open TurboTax and enter the W-2"}]}}}
        return 200, {"service_response": {"data": {"minutes": 20}}}
    fake = ha(reply)
    c = make_client(start_workers=False, estimate_agent="ai_task", ha_url=fake.url, ha_token="tok")
    h = Helper(c)
    p = h.project("Do my taxes", [])
    t = tasks_of(h, p["id"])
    assert [x["title"] for x in t][0] == "Pull the tax folder off the shelf" and len(t) == 3
    assert [(x["estimate_min"], x["estimate_source"]) for x in t] == [(5, "given"), (10, "given"), (20, "ai")]


def test_breakdown_conversation_json_and_failure_fallback(make_client, ha):
    fake = ha(conversation_reply('Sure! {"steps":[{"title":"Fill the kettle","minutes":5}]}'))
    c = make_client(start_workers=False, estimate_agent="conversation.x", ha_url=fake.url, ha_token="t")
    h = Helper(c)
    assert [x["title"] for x in tasks_of(h, h.project("Tea", [])["id"])] == ["Fill the kettle"]
    bad = ha(lambda path, body: (500, {}))
    c2 = make_client(start_workers=False, estimate_agent="ai_task", ha_url=bad.url, ha_token="t")
    h2 = Helper(c2)
    p = h2.project("Fallback", [])
    assert tasks_of(h2, p["id"]) == []          # card itself becomes the step at scan time
    assert "breakdown" in c2.get("/api/health").json()["estimates"]["last_error"]
