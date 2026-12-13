"""The scan loop, as specified in Logan's locked decisions."""
from pathlib import Path


def statuses(p):
    return [t["status"] for t in p["tasks"]]


def test_capture_backlog_then_card_todo(h):
    p = h.project("Water the plants", ["Water the plants"], card=False)
    assert p["status"] == "backlog" and statuses(p) == ["backlog"]
    r = h.c.post(f"/api/projects/{p['id']}/print-card").json()
    assert Path(r["png"]).exists()
    p = h.get(p["id"])
    assert p["status"] == "todo" and statuses(p) == ["todo"] and p["card_printed_at"]


def test_one_task_project_full_loop(h):
    p = h.project("Take out recycling", ["Take out recycling"])
    r = h.scan(p["code"])
    assert r["action"] == "started" and Path(r["printouts"][0]).exists()
    p2 = h.get(p["id"])
    assert p2["status"] == "in_progress" and statuses(p2) == ["in_progress"]
    r = h.finish(r["slip_code"])
    assert r["action"] == "done_ready_to_close"
    assert not r.get("printouts")                  # nothing prints at the end
    p2 = h.get(p["id"])
    assert p2["status"] == "ready_to_close"        # card is NOT closed by the last slip
    assert statuses(p2) == ["done"]
    r = h.c.post(f"/api/projects/{p['id']}/retro", json={"went_well": "quick"})
    assert r.status_code == 200 and r.json()["status"] == "closed"
    assert h.get(p["id"])["retro"]["went_well"] == "quick"


def test_project_with_no_tasks_is_one_card_one_slip(h):
    p = h.project("Call the vet")
    r = h.scan(p["code"])
    assert r["action"] == "started" and r["task"]["title"] == "Call the vet"
    assert h.finish(r["slip_code"])["action"] == "done_ready_to_close"


def test_three_tasks_in_card_order(h):
    p = h.project("Counter", ["one", "two", "three"])
    seen = []
    for _ in range(3):
        r = h.scan(p["code"])
        seen.append(r["task"]["title"])
        last = h.finish(r["slip_code"])
    assert seen == ["one", "two", "three"]
    assert last["action"] == "done_ready_to_close"


def test_put_back_voids_slip_and_void_scan_changes_nothing(h):
    p = h.project("Counter", ["clear", "wipe"])
    r1 = h.scan(p["code"])
    old = r1["slip_code"]
    r = h.scan(p["code"])                          # rescan card while slip open
    assert r["action"] == "put_back"
    p2 = h.get(p["id"])
    assert p2["status"] == "in_progress" and statuses(p2) == ["todo", "todo"]
    assert p2["open_slip"] is None
    r = h.scan(old)                                # void slip
    assert r["action"] == "void_slip" and "void" in Path(r["printouts"][0]).name
    assert statuses(h.get(p["id"])) == ["todo", "todo"]   # did NOT complete anything
    r = h.scan(p["code"])                          # same task comes back, new slip
    assert r["task"]["title"] == "clear" and r["slip_code"] != old
    assert r["task"]["put_backs"] == 1
    assert h.finish(r["slip_code"])["action"] == "done"
    assert h.scan(old)["action"] == "void_slip"    # still void forever


def test_mid_task_other_card_prints_note_and_changes_nothing(h):
    a = h.project("A", ["a1"])
    b = h.project("B", ["b1"])
    ra = h.scan(a["code"])
    r = h.scan(b["code"])
    assert r["action"] == "mid_task_note" and r["active"]["task_title"] == "a1"
    assert h.get(b["id"])["status"] == "todo"      # not started
    assert h.get(a["id"])["tasks"][0]["status"] == "in_progress"  # not returned
    assert h.finish(ra["slip_code"])["action"] == "done_ready_to_close"
    assert h.scan(b["code"])["action"] == "started"


def test_mid_task_allow_policy(make_client):
    from conftest import Helper
    h = Helper(make_client(start_workers=False, mid_task="allow"))
    a = h.project("A", ["a1"])
    b = h.project("B", ["b1"])
    h.scan(a["code"])
    assert h.scan(b["code"])["action"] == "started"
    assert h.get(a["id"])["tasks"][0]["status"] == "in_progress"   # never auto-returned


def test_system_never_starts_anything_on_its_own(h):
    a = h.project("A", ["a1", "a2"])
    h.project("B", ["b1"])
    r = h.scan(a["code"])
    h.finish(r["slip_code"], "yellow")              # finishing a slip (yellow)...
    st = h.c.get("/api/state").json()
    assert st["now"] is None                         # ...does not start the next one
    assert all(t["status"] != "in_progress" for t in h.c.get("/api/tasks").json())


def test_retro_required_and_blocked_while_open(h):
    p = h.project("P", ["x"])
    r = h.c.post(f"/api/projects/{p['id']}/retro", json={})
    assert r.status_code == 409
    s = h.scan(p["code"])
    assert h.c.post(f"/api/projects/{p['id']}/retro", json={}).status_code == 409
    h.finish(s["slip_code"])
    form = h.c.get(f"/retro/{p['id']}")
    assert form.status_code == 200 and "went_well" in form.text
    r = h.c.post(f"/retro/{p['id']}", content="went_well=ok&was_hard=&next_time=",
                 headers={"Content-Type": "application/x-www-form-urlencoded"}, follow_redirects=False)
    assert r.status_code == 303
    assert h.get(p["id"])["status"] == "closed"
    assert h.scan(p["code"])["action"] == "closed_card"
    assert h.c.post(f"/api/projects/{p['id']}/retro", json={}).status_code == 409


def test_new_task_on_ready_card_reopens_it(h):
    p = h.project("P", ["x"])
    h.finish(h.scan(p["code"])["slip_code"])
    assert h.get(p["id"])["status"] == "ready_to_close"
    h.c.post(f"/api/projects/{p['id']}/tasks", json={"title": "y"})
    assert h.get(p["id"])["status"] == "in_progress"
    r = h.scan(p["code"])
    assert r["action"] == "started" and r["task"]["title"] == "y"


def test_scanner_input_normalization_and_unknown(h):
    p = h.project("P", ["x"])
    r = h.scan("  " + p["code"].lower() + "\r\n")
    assert r["action"] == "started"
    assert h.scan("NOPE123")["action"] == "unknown"
    assert h.scan("http://pass.test:8787/retro/%d" % p["id"])["action"] == "retro_link"


def test_reminder_and_notification(h):
    r = h.c.post("/api/print/reminder", json={"title": "Meds", "when": "8:30 PM"}).json()
    assert Path(r["png"]).exists() and r["slip"]["status"] == "info"
    r = h.c.post("/api/print/notification", json={"title": "Washer done", "body": "basement"}).json()
    assert Path(r["png"]).exists()
    r = h.c.post("/api/print/reminder", json={"title": "Bins out", "checkoff": True}).json()
    assert r["slip"]["status"] == "open"
    assert h.scan(r["slip"]["code"])["action"] == "acknowledged"
    assert h.scan(r["slip"]["code"])["action"] == "info_slip"


def test_capture_title_only_and_idempotent_external_id(h):
    r = h.c.post("/api/tasks", json={"title": "Buy oat milk", "source": "todoist", "external_id": "42"})
    assert r.status_code == 201
    p = r.json()["project"]
    assert p["status"] == "backlog" and [t["title"] for t in p["tasks"]] == ["Buy oat milk"]
    again = h.c.post("/api/tasks", json={"title": "Buy oat milk", "source": "todoist", "external_id": "42"})
    assert again.json()["project"]["id"] == p["id"]
    assert len(h.c.get("/api/projects").json()) == 1


def test_state_shape(h):
    a = h.project("A", [{"title": "a1", "first_step": "grab the bag"}, "a2"])
    h.project("B", ["b1"], card=False)
    h.scan(a["code"])
    st = h.c.get("/api/state").json()
    assert st["now"]["task_title"] == "a1" and st["now"]["first_step"] == "grab the bag"
    assert st["now"]["after"] == "a2"
    assert [p["title"] for p in st["backlog"]] == ["B"]
    assert [p["title"] for p in st["in_progress"]] == ["A"]
    assert h.c.get("/").status_code == 200 and h.c.get("/scanner").status_code == 200


def test_token_protects_api_writes_but_not_scan(make_client):
    c = make_client(start_workers=False, token="TESTTOKEN")
    assert c.post("/api/projects", json={"title": "x"}).status_code == 401
    r = c.post("/api/projects", json={"title": "x"}, headers={"Authorization": "Bearer TESTTOKEN"})
    assert r.status_code == 201
    assert c.post("/scan", json={"code": r.json()["code"]}).status_code == 200


def test_card_scan_closes_ready_project(h):
    p = h.project("P", ["x"])
    h.finish(h.scan(p["code"])["slip_code"])
    assert h.get(p["id"])["status"] == "ready_to_close"
    assert h.scan(p["code"])["action"] == "closed"
    assert h.get(p["id"])["status"] == "closed"
    assert h.scan(p["code"])["action"] == "closed_card"
