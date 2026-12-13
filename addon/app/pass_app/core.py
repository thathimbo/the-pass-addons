"""Domain logic for HTC. The scan loop lives in `Pass.scan`.

Statuses
  project: backlog -> todo (card printed) -> in_progress (card scanned)
           -> ready_to_close (last slip done; retro slip printed) -> closed (retro recorded)
  task:    backlog -> todo (card printed) -> in_progress (slip printed) -> done (rated green/yellow)
           in_progress -> todo again when the card is rescanned while its slip is open
  slip:    open -> done | void ; info slips (notices) are status 'info'

Timer (v0.4.4). Every step carries estimate_min (see estimate.py), printed on its slip.
  scan the slip          -> timer starts with the estimate        (session: running)
  top button / API       -> pause, resume, +N min, cancel          (paused | running | cancelled)
  timer runs out, or the slip is scanned again (finished early)    -> rating screen (rate)
  rate green  -> step done, this card's next step prints (its timer waits for its scan)
  rate yellow -> step done, back to the board
  rate red    -> not done: +N min (back to running) or put it back (slip void, step to todo)
Only one timer goes at a time. Rescanning the card still puts the step back.

Principles (PDA): the system never picks or assigns Logan's next task. A card scan
is his choice; the card's own next open step (its list order) is what prints. Green is
his choice to keep going on the same card. Nothing auto-returns; only rescanning a card
(or red -> put it back) puts its task back. No scores, streaks, nags.
"""
from __future__ import annotations

import datetime as dt
import logging
import re
import secrets
import threading
import time
import unicodedata

from . import render
from .db import Database
from .estimate import Estimator, HAClient, clamp_round
from .events import Events, now
from .printers import Printers

log = logging.getLogger("pass.core")

ALPHABET = "23456789ABCDEFGHJKMNPQRSTVWXYZ"  # no 0/O/1/I/L/U: safe for eyes and wedges
OPEN_TASK = ("backlog", "todo")
ACTIVE_SESSION = ("running", "paused", "rate")
RATINGS = ("green", "yellow", "red")


def _iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return dt.datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")


def _minutes(v, msg: str = "minutes must be 1-120") -> int:
    try:
        m = int(v)
    except (TypeError, ValueError):
        raise PassError(msg) from None
    if not 1 <= m <= 120:
        raise PassError(msg)
    return m


_ASCII_MAP = str.maketrans({"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"',
                            "\u2013": "-", "\u2014": "-", "\u2026": "...", "\u00b7": "-",
                            "\u00a0": " ", "\u2022": "-"})


def _ascii(s: str) -> str:
    """'Café — “x”' -> 'Cafe - "x"'. Anything left that isn't ASCII becomes '?'."""
    s = unicodedata.normalize("NFKD", (s or "").translate(_ASCII_MAP))
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    return s.encode("ascii", "replace").decode()


def _due_date(due: str) -> dt.date | None:
    """'2026-12-12', '2026-12-12T05:00:00.000Z' (ClickUp) -> local date."""
    s = (due or "").strip()
    if not s:
        return None
    try:
        if "T" in s:
            return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone().date()
        return dt.date.fromisoformat(s[:10])
    except ValueError:
        return None


def callsign(title: str) -> str:
    """Short strip name for the desk screen: first two words, or the first if that's long."""
    words = re.findall(r"[\w&+']+", (title or "").upper()) or ["--"]
    two = " ".join(words[:2])
    return two if len(two) <= 14 else words[0][:14]


class PassError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message, self.status = message, status


def new_code(prefix: str) -> str:
    return prefix + "".join(secrets.choice(ALPHABET) for _ in range(6))


def normalize_code(raw: str) -> str:
    s = (raw or "").strip()
    m = re.search(r"/retro/(\d+)", s)
    if m:
        return f"RETRO:{m.group(1)}"
    m = re.search(r"[?&]code=([A-Za-z0-9]+)", s)
    if m:
        s = m.group(1)
    return re.sub(r"[^A-Za-z0-9]", "", s).upper()


class Pass:
    def __init__(self, settings, printers: Printers | None = None):
        self.s = settings
        self.db = Database(settings.db_path)
        self.printers = printers or Printers(settings.out_dir, settings.receipt_printer,
                                             settings.label_printer, settings.start_workers,
                                             keep=settings.out_keep)
        self.events = Events(self.db, settings.start_workers)
        self.lock = threading.RLock()
        self.clock = time.time          # injectable for tests
        self._last_scan = ("", 0.0)     # double-read guard
        self.estimator = Estimator(settings.estimate_agent, settings.estimate_default_min,
                                   HAClient(settings.ha_url, settings.ha_token), self._store_estimate,
                                   start_worker=settings.start_workers)
        for url in settings.webhooks:
            if not self.db.one("SELECT id FROM webhooks WHERE url=?", url):
                self.add_webhook(url)
        if settings.start_workers:
            threading.Thread(target=self._ticker, daemon=True, name="pass-ticker").start()
            threading.Thread(target=self._backfill_estimates, daemon=True, name="pass-backfill").start()

    # ------------------------------------------------------------ helpers
    def _code(self, prefix: str) -> str:
        while True:
            c = new_code(prefix)
            if not (self.db.one("SELECT 1 FROM projects WHERE code=?", c)
                    or self.db.one("SELECT 1 FROM slips WHERE code=?", c)):
                return c

    def project(self, pid: int) -> dict:
        p = self.db.one("SELECT * FROM projects WHERE id=?", pid)
        if not p:
            raise PassError(f"project {pid} not found", 404)
        return p

    def task(self, tid: int) -> dict:
        t = self.db.one("SELECT * FROM tasks WHERE id=?", tid)
        if not t:
            raise PassError(f"task {tid} not found", 404)
        return t

    def tasks_of(self, pid: int) -> list[dict]:
        return self.db.all("SELECT * FROM tasks WHERE project_id=? ORDER BY position, id", pid)

    def project_view(self, pid: int) -> dict:
        p = self.project(pid)
        p["tasks"] = self.tasks_of(pid)
        p["open_slip"] = self.db.one(
            "SELECT code, task_id, created_at FROM slips WHERE project_id=? AND kind='task' "
            "AND status='open'", pid)
        p["retro"] = self.db.one("SELECT * FROM retros WHERE project_id=? ORDER BY id DESC", pid)
        return p

    def _task_payload(self, t: dict) -> dict:
        p = self.db.one("SELECT id, title, code, status, source, external_id FROM projects WHERE id=?",
                        t["project_id"])
        return {"task": t, "project": p}

    def _set_project_status(self, p: dict, new: str, **stamps):
        if p["status"] == new and not stamps:
            return
        sets = ["status=?", "updated_at=?"] + [f"{k}=?" for k in stamps]
        self.db.run(f"UPDATE projects SET {', '.join(sets)} WHERE id=?",
                    new, now(), *stamps.values(), p["id"])
        old = p["status"]
        p.update(status=new, **stamps)
        if old != new:
            self.events.emit("project.status_changed", {"project": self.project(p["id"]),
                                                        "from": old, "to": new})

    def _set_task_status(self, t: dict, new: str, **stamps):
        sets = ["status=?", "updated_at=?"] + [f"{k}=?" for k in stamps]
        self.db.run(f"UPDATE tasks SET {', '.join(sets)} WHERE id=?", new, now(),
                    *stamps.values(), t["id"])
        old = t["status"]
        t = self.task(t["id"])
        if old != new:
            self.events.emit("task.status_changed", {**self._task_payload(t), "from": old, "to": new})
        return t

    def _print(self, device: str, kind: str, img, name: str, ref: str = "") -> str:
        path = self.printers.save(device, kind, img, name)
        self.db.run("INSERT INTO printouts(device,kind,path,ref,created_at) VALUES(?,?,?,?,?)",
                    device, kind, str(path), ref, now())
        # Paper goes out only if this change commits.
        self.db.after_commit(lambda: self.printers.dispatch(device, path, img))
        return str(path)

    # ------------------------------------------------------------ estimates
    def _estimate_ctx(self, tid: int) -> dict:
        t = self.task(tid)
        p = self.project(t["project_id"])
        others = [x["title"] for x in self.tasks_of(p["id"]) if x["id"] != tid]
        return {"title": t["title"], "first_step": t["first_step"], "project_title": p["title"],
                "project_notes": p["notes"], "other_steps": others}

    def _request_estimate(self, tid: int):
        t = self.db.one("SELECT estimate_min FROM tasks WHERE id=?", tid)
        if t and t["estimate_min"] is None:
            self.estimator.request(tid, self._estimate_ctx(tid))

    def _store_estimate(self, tid: int, minutes: int, source: str):
        """Estimator callback. First answer wins; a slip that already printed keeps its number."""
        with self.lock, self.db.tx():
            t = self.db.one("SELECT estimate_min FROM tasks WHERE id=?", tid)
            if not t or t["estimate_min"] is not None:
                return
            self._set_estimate(tid, minutes, source)

    def _set_estimate(self, tid: int, minutes: int, source: str):
        self.db.run("UPDATE tasks SET estimate_min=?, estimate_source=?, updated_at=? WHERE id=?",
                    minutes, source, now(), tid)
        self.events.emit("task.estimated", {**self._task_payload(self.task(tid)), "source": source})

    def _backfill_estimates(self):
        """Steps created before v0.4.4 (or while HA was down) get an estimate in the background."""
        try:
            rows = self.db.all("SELECT id FROM tasks WHERE estimate_min IS NULL AND status!='done'")
            for r in rows:
                self._request_estimate(r["id"])
        except Exception:  # noqa: BLE001
            log.exception("estimate backfill failed")

    # ------------------------------------------------------------ capture
    def create_project(self, title: str, tasks: list | None = None, notes: str = "",
                       source: str = "", external_id: str = "", print_card: bool = False,
                       due: str = "") -> dict:
        title = (title or "").strip()
        if not title:
            raise PassError("title is required")
        if not tasks and not (external_id and self.db.one(
                "SELECT id FROM projects WHERE source=? AND external_id=?", source, external_id)):
            tasks = self.estimator.breakdown(title, notes)   # outside the lock: AI can be slow
        with self.lock, self.db.tx():
            if external_id:
                ex = self.db.one("SELECT id FROM projects WHERE source=? AND external_id=?",
                                 source, external_id)
                if ex:
                    return {**self.project_view(ex["id"]), "duplicate": True}
            ts = now()
            pid = self.db.run(
                "INSERT INTO projects(code,title,notes,status,source,external_id,created_at,updated_at,due)"
                " VALUES(?,?,?,?,?,?,?,?,?)", self._code("C"), title, notes or "", "backlog",
                source or "", external_id or "", ts, ts, due or "")
            self.events.emit("project.created", {"project": self.project(pid)})
            for t in tasks or []:
                if isinstance(t, str):
                    t = {"title": t}
                self.add_task(pid, **t)
            if print_card:
                self.print_card(pid)
            return self.project_view(pid)

    def add_task(self, project_id: int, title: str, first_step: str = "", source: str = "",
                 external_id: str = "", position: int | None = None,
                 estimate_min: int | None = None) -> dict:
        title = (title or "").strip()
        if not title:
            raise PassError("task title is required")
        with self.lock, self.db.tx():
            p = self.project(project_id)
            if p["status"] == "closed":
                raise PassError("that project is closed", 409)
            if external_id:
                ex = self.db.one("SELECT * FROM tasks WHERE source=? AND external_id=?",
                                 source, external_id)
                if ex:
                    return {**ex, "duplicate": True}
            if position is None:
                row = self.db.one("SELECT COALESCE(MAX(position),0)+1 AS n FROM tasks WHERE project_id=?",
                                  project_id)
                position = row["n"]
            status = "backlog" if p["status"] == "backlog" else "todo"
            given = clamp_round(estimate_min) if estimate_min is not None else None
            ts = now()
            tid = self.db.run(
                "INSERT INTO tasks(project_id,title,first_step,position,status,source,external_id,"
                "created_at,updated_at,estimate_min,estimate_source) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                project_id, title, first_step or "", position, status, source or "",
                external_id or "", ts, ts, given, "given" if given else "")
            t = self.task(tid)
            self.events.emit("task.created", self._task_payload(t))
            if given is None:
                self.db.after_commit(lambda: self._request_estimate(tid))
            if p["status"] == "ready_to_close":
                # new work on a card waiting for its retro: card goes back to in progress,
                # the old retro slip is void.
                self.db.run("UPDATE slips SET status='void', resolved_at=? WHERE project_id=? "
                            "AND kind='retro' AND status='open'", now(), project_id)
                self._set_project_status(p, "in_progress", ready_at=None)
            return t

    def capture(self, title: str, project_id: int | None = None, first_step: str = "",
                source: str = "", external_id: str = "", notes: str = "",
                estimate_min: int | None = None) -> dict:
        """Title-only capture. Without project_id it becomes a one-step project
        (one card, one slip)."""
        if project_id:
            return {"task": self.add_task(project_id, title, first_step, source, external_id,
                                          estimate_min=estimate_min)}
        p = self.create_project(title, [{"title": title, "first_step": first_step,
                                         "estimate_min": estimate_min}], notes=notes,
                                source=source, external_id=external_id)
        return {"project": p, "task": p["tasks"][0] if p["tasks"] else None}

    STATUS_ALIASES = {"new": "backlog", "active": "in_progress", "done": "closed", "archived": "closed"}
    STATUSES = ("backlog", "todo", "in_progress", "ready_to_close", "closed")

    def set_project_status(self, pid: int, status: str, via: str = "") -> dict:
        """Set a project's status directly (sync from another app). Aliases: new, active, done, archived."""
        st = self.STATUS_ALIASES.get((status or "").strip().lower(), (status or "").strip().lower())
        if st not in self.STATUSES:
            raise PassError(f"unknown status {status!r}")
        with self.lock, self.db.tx():
            p = self.project(pid)
            if p["status"] == st:
                return self.project_view(pid)
            old = p["status"]
            stamps = {"closed_at": now()} if st == "closed" else {}
            if st == "closed":
                self.db.run("UPDATE slips SET status='void', resolved_at=? WHERE project_id=? AND status='open'",
                            now(), pid)
                for sess in self.db.all("SELECT * FROM sessions WHERE project_id=? AND state IN "
                                        "('running','paused','rate')", pid):
                    self._close_session(sess, "cancelled", reason="closed")
            sets = ["status=?", "updated_at=?"] + [f"{k}=?" for k in stamps]
            self.db.run(f"UPDATE projects SET {', '.join(sets)} WHERE id=?", st, now(), *stamps.values(), pid)
            self.events.emit("project.status_changed", {"project": self.project(pid), "from": old, "to": st,
                                                        "via": via or "api"})
            card_due = st == "todo" and old == "backlog" and not p["card_printed_at"]
        if card_due:  # moved to To Do: its card prints (once)
            self.print_card(pid)
        return self.project_view(pid)

    def delete_project(self, pid: int) -> dict:
        with self.lock, self.db.tx():
            p = self.project(pid)
            for t in ("sessions", "slips", "retros", "tasks"):
                self.db.run(f"DELETE FROM {t} WHERE project_id=?", pid)
            self.db.run("DELETE FROM projects WHERE id=?", pid)
            self.events.emit("project.deleted", {"project": p})
            return {"deleted": pid}

    def update_project(self, pid: int, **fields) -> dict:
        allowed = {k: v for k, v in fields.items() if k in ("title", "notes", "due") and v is not None}
        with self.lock, self.db.tx():
            self.project(pid)
            if allowed:
                sets = ", ".join(f"{k}=?" for k in allowed)
                self.db.run(f"UPDATE projects SET {sets}, updated_at=? WHERE id=?",
                            *allowed.values(), now(), pid)
                self.events.emit("project.updated", {"project": self.project(pid), "changed": list(allowed)})
            return self.project_view(pid)

    def update_task(self, tid: int, **fields) -> dict:
        allowed = {k: v for k, v in fields.items()
                   if k in ("title", "first_step", "position", "estimate_min") and v is not None}
        if "estimate_min" in allowed:
            allowed["estimate_min"] = clamp_round(allowed["estimate_min"])
            if allowed["estimate_min"] is None:
                raise PassError("estimate_min must be a number of minutes")
            allowed["estimate_source"] = "given"
        with self.lock, self.db.tx():
            self.task(tid)
            if allowed:
                sets = ", ".join(f"{k}=?" for k in allowed)
                self.db.run(f"UPDATE tasks SET {sets}, updated_at=? WHERE id=?",
                            *allowed.values(), now(), tid)
                self.events.emit("task.updated", {**self._task_payload(self.task(tid)),
                                                  "changed": list(allowed)})
            return self.task(tid)

    # ------------------------------------------------------------ printing
    def print_card(self, pid: int) -> dict:
        with self.lock, self.db.tx():
            p = self.project(pid)
            if p["status"] == "closed":
                raise PassError("that project is closed", 409)
            path = self._print("label", "card", render.card_label(
                code=p["code"], title=p["title"], notes=p["notes"], steps=self.tasks_of(pid),
                due=p.get("due") or "", stack=p["status"],
                short=p.get("short") or p.get("callsign") or ""), p["title"], p["code"])
            first = p["card_printed_at"] is None
            if p["status"] == "backlog":
                self.db.run("UPDATE tasks SET status='todo', updated_at=? WHERE project_id=? "
                            "AND status='backlog'", now(), pid)
                self._set_project_status(p, "todo", card_printed_at=now())
            elif first:
                self.db.run("UPDATE projects SET card_printed_at=? WHERE id=?", now(), pid)
            self.events.emit("project.card_printed", {"project": self.project(pid), "png": path,
                                                       "reprint": not first})
            return {"project": self.project_view(pid), "png": path}

    def print_reminder(self, title: str, body: str = "", when: str = "", checkoff: bool = False,
                       source: str = "") -> dict:
        return self._print_notice("reminder", title, body, when=when, checkoff=checkoff, source=source)

    def print_notification(self, title: str, body: str = "", checkoff: bool = False,
                           source: str = "") -> dict:
        return self._print_notice("notification", title, body, checkoff=checkoff, source=source)

    def _print_notice(self, kind, title, body, when="", checkoff=False, source=""):
        if not (title or "").strip():
            raise PassError("title is required")
        with self.lock, self.db.tx():
            code = self._code("S")
            if kind == "reminder":
                img = render.reminder_slip(title=title, body=body, when=when,
                                           code=code if checkoff else None)
            else:
                img = render.notification_slip(title=title, body=body, source=source,
                                               code=code if checkoff else None)
            path = self._print("receipt", kind, img, title, code)
            sid = self.db.run("INSERT INTO slips(code,kind,status,title,body,created_at)"
                              " VALUES(?,?,?,?,?,?)", code, kind, "open" if checkoff else "info",
                              title, body or "", now())
            slip = self.db.one("SELECT * FROM slips WHERE id=?", sid)
            self.events.emit(f"{kind}.printed", {"slip": slip, "png": path, "source": source})
            return {"slip": slip, "png": path}

    def print_test(self, device: str) -> dict:
        if device not in ("receipt", "label"):
            raise PassError("device must be receipt or label")
        if device == "label":
            img = render.card_label(code="CTEST23", title="Label printer test", steps=0, stack="todo",
                                    notes="If this QR scans as CTEST23, cards are good.")
        else:
            img = render.notification_slip(
                title="Receipt printer test", heading="TEST", code="STEST23",
                body="Black bar edges should reach both sides. QR should scan as STEST23.")
        path = self._print(device, "test", img, f"{device}-test")
        a = self.printers.adapters[device]
        return {"png": path, "adapter": a.name, "target": a.target,
                "note": "sent in the background; see GET /api/printers for the result"}

    def label_diagnostic(self, variant: str = "text", density: int | None = None,
                         speed: int | None = None, band_rows: int | None = None,
                         thin: float | None = None, rows: int = 40,
                         invert: bool | None = None) -> dict:
        """Raw TSPL diagnostics on the label printer. Synchronous: waits for the USB-drop
        watch so the answer says whether the printer reset. Changes no tasks."""
        from .printers import Tspl, describe_tspl, tspl_bitmap_job, tspl_diag_job, usb_info
        a = self.printers.adapters["label"]
        if not isinstance(a, Tspl):
            raise PassError(f"label printer adapter is {a.name}, not tspl")
        if variant == "query":
            return {"variant": "query", "target": a.target, **a.query()}
        jo = dict(a.job_opts)
        if invert is not None:
            jo["invert"] = invert
        if variant == "card":
            for k, v in (("density", density), ("speed", speed), ("band_rows", band_rows), ("thin", thin)):
                if v is not None:
                    jo[k] = v
            img = render.card_label(code="CTEST23", title="Label printer test", steps=0, stack="todo",
                                    notes="If this QR scans as CTEST23, cards are good.")
            data = tspl_bitmap_job(img, **jo)
        elif variant in ("text", "bitmap", "solid"):
            keep = {k: jo[k] for k in ("width_mm", "height_mm", "gap_mm", "invert") if k in jo}
            data = tspl_diag_job(variant, density=density, speed=speed, rows=rows, **keep)
        else:
            raise PassError("variant must be text, bitmap, card, solid or query")
        rec = {"file": f"diagnostic:{variant}", "adapter": a.name, "target": a.target,
               "at": dt.datetime.now().astimezone().isoformat(timespec="seconds")}
        try:
            res = a.send_raw(data, raise_on_drop=False)
        except OSError as e:
            res = {"ok": False, "bytes": len(data), "result": f"{type(e).__name__}: {e}"}
        rec.update(ok=res["ok"], result=res["result"])
        self.printers.history = (self.printers.history + [rec])[-50:]
        out = {"variant": variant, **res, "job": describe_tspl(data)}
        if a.device or not a.host:
            try:
                out["usb"] = usb_info(a.resolve_device())
            except OSError:
                pass
        return out

    def _info_slip(self, kind, title, body="", project_id=None, task_id=None):
        code = self._code("S")
        self.db.run("INSERT INTO slips(code,kind,project_id,task_id,status,title,body,created_at)"
                    " VALUES(?,?,?,?,?,?,?,?)", code, kind, project_id, task_id, "info", title,
                    body, now())
        return code

    # ------------------------------------------------------------ the scan loop
    def scan(self, raw: str) -> dict:
        code = normalize_code(raw)
        t = self.clock()
        with self.lock:
            last_code, last_t = self._last_scan
            if code and code == last_code and t - last_t < self.s.scan_debounce_s:
                # Wireless scanners sometimes send one read twice; a double read of a slip
                # would start its timer and end it again straight away.
                res = {"ok": True, "action": "duplicate_ignored", "code": code, "printouts": [],
                       "message": "Same code twice in a row; the second read was ignored."}
                self.db.run("INSERT INTO scans(code,action,message,created_at) VALUES(?,?,?,?)",
                            code, res["action"], res["message"], now())
                return res
            self._last_scan = (code, t)
        with self.lock, self.db.tx():
            if not code:
                res = {"ok": False, "action": "empty", "message": "Empty scan."}
            elif code.startswith("RETRO"):
                pid = int(code.split(":")[1]) if ":" in code else 0
                p = self.db.one("SELECT * FROM projects WHERE id=?", pid)
                res = (self._close_by_scan(p) if p and p["status"] == "ready_to_close" else
                       {"ok": True, "action": "retro_link", "project": p,
                        "message": f"Retro form for “{p['title']}”.",
                        "open_url": f"retro/{pid}"} if p else
                       {"ok": False, "action": "unknown", "message": "Unknown retro link."})
            elif (p := self.db.one("SELECT * FROM projects WHERE code=?", code)):
                res = self._scan_card(p)
            elif (s := self.db.one("SELECT * FROM slips WHERE code=?", code)):
                res = self._scan_slip(s)
            else:
                res = {"ok": False, "action": "unknown",
                       "message": f"“{code}” isn't an HTC code. Nothing changed."}
            res["code"] = code
            res.setdefault("printouts", [])
            self.db.run("INSERT INTO scans(code,action,message,created_at) VALUES(?,?,?,?)",
                        code, res["action"], res["message"], now())
            self.events.emit("scan.received", {k: v for k, v in res.items() if k != "printouts"})
            return res

    def _active_slips(self) -> list[dict]:
        return self.db.all(
            "SELECT s.code, s.project_id, s.task_id, s.created_at, t.title AS task_title, "
            "p.title AS project_title, p.code AS card_code FROM slips s "
            "JOIN tasks t ON t.id=s.task_id JOIN projects p ON p.id=s.project_id "
            "WHERE s.kind='task' AND s.status='open' ORDER BY s.id")

    def _scan_card(self, p: dict) -> dict:
        title = p["title"]
        if p["status"] == "closed":
            path = self._print("receipt", "notification", render.notification_slip(
                title=f"“{title}” is closed", body="Nothing changed with this scan.",
                heading="CLOSED CARD"), title)
            self._info_slip("note", f"{title} is closed", project_id=p["id"])
            return {"ok": True, "action": "closed_card", "project": p, "printouts": [path],
                    "message": f"“{title}” is already closed. Nothing changed."}

        if p["status"] == "ready_to_close":
            return self._close_by_scan(p)

        open_slip = self.db.one("SELECT * FROM slips WHERE project_id=? AND kind='task' AND "
                                "status='open'", p["id"])
        if open_slip:  # put-back: task returns to the pot, its slip is void
            return self._put_back(p, open_slip)

        active = self._active_slips()
        if active and self.s.mid_task == "note":
            a = active[0]
            body = (f"“{a['task_title']}” ({a['project_title']}) is still out. "
                    f"Its slip finishes it; its card puts it back in the pot. "
                    f"“{title}” stays as it is, ready whenever.")
            path = self._print("receipt", "note", render.notification_slip(
                title="Already on the go", body=body, heading="HEADS UP"), "already-on-the-go")
            self._info_slip("note", "Already on the go", body, project_id=p["id"])
            return {"ok": True, "action": "mid_task_note", "project": p, "active": a,
                    "printouts": [path],
                    "message": f"Still on the go: “{a['task_title']}”. "
                               f"“{title}” stays as it is. Nothing changed."}
        return self._start_next(p)

    def _start_next(self, p: dict) -> dict:
        """Print the card's next open step (list order) and start its timer."""
        title = p["title"]
        tasks = self.tasks_of(p["id"])
        if not tasks:  # one-step project: the card itself is the step
            self.add_task(p["id"], title)
            tasks = self.tasks_of(p["id"])
        nxt = next((t for t in tasks if t["status"] in OPEN_TASK), None)
        if nxt is None:  # everything done but not marked ready (edge): go to retro
            return self._make_ready(p)

        if nxt["estimate_min"] is None:  # not estimated yet: wait briefly, else the default
            minutes, source = self.estimator.wait(nxt["id"], self._estimate_ctx(nxt["id"]),
                                                  timeout=self.s.estimate_wait_s)
            self._set_estimate(nxt["id"], minutes, source)
            nxt = self.task(nxt["id"])
        t = self._set_task_status(nxt, "in_progress", started_at=now())
        stamps = {} if p["started_at"] else {"started_at": now()}
        self._set_project_status(p, "in_progress", **stamps)
        code = self._code("S")
        self.db.run("INSERT INTO slips(code,kind,project_id,task_id,status,title,created_at)"
                    " VALUES(?,?,?,?,?,?,?)", code, "task", p["id"], t["id"], "open", t["title"], now())
        idx = [x["id"] for x in tasks].index(t["id"]) + 1
        path = self._print("receipt", "task", render.task_slip(
            code=code, task=t["title"], project=title, first_step=t["first_step"],
            step=idx, steps=len(tasks), estimate_min=t["estimate_min"]), t["title"], code)
        self.events.emit("task.started", {**self._task_payload(t), "slip_code": code})
        self.events.emit("slip.printed", {"slip_code": code, "kind": "task", "png": path,
                                          **self._task_payload(t)})
        res = {"ok": True, "action": "started", "project": self.project(p["id"]), "task": t,
               "slip_code": code, "printouts": [path],
               "message": f"On the go: “{t['title']}” ({title}), ~{t['estimate_min']} min. "
                          f"Timer running; scan the slip when you're done."}
        if self._active_session() is None:  # the timer starts with the slip
            slip = self.db.one("SELECT * FROM slips WHERE code=?", code)
            res["session"] = self._start_session(slip, t, self.project(p["id"]))["session"]
        else:
            res["message"] = res["message"].replace("Timer running", "Another timer is going")
        return res

    def _put_back(self, p: dict, open_slip: dict) -> dict:
        t = self.task(open_slip["task_id"])
        sess = self._session_for_slip(open_slip["code"])
        if sess:
            self._close_session(sess, "closed", reason="put_back")
        self.db.run("UPDATE slips SET status='void', resolved_at=? WHERE id=?", now(), open_slip["id"])
        self.db.run("UPDATE tasks SET put_backs=put_backs+1 WHERE id=?", t["id"])
        t = self._set_task_status(t, "todo", started_at=None)
        self.events.emit("slip.voided", {"slip_code": open_slip["code"], **self._task_payload(t)})
        self.events.emit("task.put_back", self._task_payload(t))
        return {"ok": True, "action": "put_back", "project": self.project(p["id"]), "task": t,
                "message": f"Back in the pot: “{t['title']}”. Slip {open_slip['code']} is void now."}

    def _print_retro(self, p: dict, code: str | None = None) -> str:
        code = code or self._code("S")
        done = [t["title"] for t in self.tasks_of(p["id"]) if t["status"] == "done"]
        return self._print("receipt", "retro", render.retro_slip(
            project=p["title"], done_tasks=done, form_url=f"{self.s.base_url}/retro/{p['id']}",
            code=code), p["title"], code)

    def _make_ready(self, p: dict) -> dict:
        """Last step done. Nothing prints: scanning the card closes the project (v0.4.7)."""
        self._set_project_status(p, "ready_to_close", ready_at=now())
        self.events.emit("project.ready_to_close", {"project": self.project(p["id"]),
                                                    "retro_url": f"{self.s.base_url}/retro/{p['id']}"})
        return {"ok": True, "action": "ready_to_close", "project": self.project(p["id"]),
                "message": f"Every step on “{p['title']}” is done. Scan the card to close it."}

    def _close_by_scan(self, p: dict) -> dict:
        """Card (or an old retro slip) scanned on a ready project: close it. The retro stays optional."""
        self.db.run("UPDATE slips SET status='done', resolved_at=? WHERE project_id=? AND "
                    "kind='retro' AND status='open'", now(), p["id"])
        self._set_project_status(p, "closed", closed_at=now())
        self.events.emit("project.closed", {"project": self.project(p["id"]), "retro": None, "via": "scan"})
        return {"ok": True, "action": "closed", "project": self.project(p["id"]),
                "message": f"“{p['title']}” is closed."}

    def _complete_slip(self, s: dict) -> dict:
        """The step on this open task slip is done (rated green or yellow)."""
        t = self.task(s["task_id"])
        p = self.project(s["project_id"])
        self.db.run("UPDATE slips SET status='done', resolved_at=? WHERE id=?", now(), s["id"])
        t = self._set_task_status(t, "done", done_at=now())
        self.events.emit("task.done", {**self._task_payload(t), "slip_code": s["code"]})
        left = [x for x in self.tasks_of(p["id"]) if x["status"] != "done"]
        if not left:
            r = self._make_ready(p)
            r.update(task=t, action="done_ready_to_close",
                     message=f"Done: “{t['title']}”. " + r["message"])
            return r
        return {"ok": True, "action": "done", "project": p, "task": t,
                "message": f"Done: “{t['title']}”. {len(left)} more on “{p['title']}” whenever."}

    def _scan_slip(self, s: dict) -> dict:
        if s["kind"] == "task":
            t = self.task(s["task_id"])
            p = self.project(s["project_id"])
            if s["status"] == "open":
                sess = self._session_for_slip(s["code"])
                if sess is None:
                    other = self._active_session()
                    if other:
                        return {"ok": True, "action": "timer_busy", "project": p, "task": t,
                                "message": f"Another timer is going (slip {other['slip_code']}). "
                                           f"Nothing changed."}
                    return self._start_session(s, t, p)
                if sess["state"] in ("running", "paused"):
                    sess = self._end_session(sess, "early")
                    return {"ok": True, "action": "timer_ended_early", "project": p, "task": t,
                            "session": self._session_view(sess),
                            "message": f"Timer stopped for “{t['title']}”. How did it go? "
                                       f"Rate it on the desk screen."}
                return {"ok": True, "action": "rate_pending", "project": p, "task": t,
                        "session": self._session_view(sess),
                        "message": f"“{t['title']}” is waiting for its rating on the desk screen."}
            if s["status"] == "void":
                path = self._print("receipt", "void", render.void_notice(
                    code=s["code"], task=t["title"], project=p["title"]), "void-" + s["code"])
                self._info_slip("void_notice", f"Slip {s['code']} is void", project_id=p["id"],
                                task_id=t["id"])
                return {"ok": True, "action": "void_slip", "project": p, "task": t,
                        "printouts": [path],
                        "message": f"Slip {s['code']} is void (its card was scanned again). "
                                   f"Nothing changed."}
            return {"ok": True, "action": "already_done", "project": p, "task": t,
                    "message": f"“{t['title']}” was already checked off. Nothing changed."}

        if s["kind"] == "retro":
            p = self.project(s["project_id"])
            if s["status"] == "open" and p["status"] == "ready_to_close":
                return self._close_by_scan(p)
            if s["status"] == "open":
                return {"ok": True, "action": "retro_link", "project": p, "open_url": f"retro/{p['id']}",
                        "message": f"Retro for “{p['title']}” goes in the form."}
            return {"ok": True, "action": "retro_slip_inactive", "project": p,
                    "message": "That retro slip is no longer open. Nothing changed."}

        if s["kind"] in ("reminder", "notification") and s["status"] == "open":
            self.db.run("UPDATE slips SET status='done', resolved_at=? WHERE id=?", now(), s["id"])
            slip = self.db.one("SELECT * FROM slips WHERE id=?", s["id"])
            self.events.emit("reminder.acknowledged", {"slip": slip})
            return {"ok": True, "action": "acknowledged", "slip": slip,
                    "message": f"Handled: “{s['title']}”."}
        return {"ok": True, "action": "info_slip", "slip": s,
                "message": "That's an info slip. Nothing to check off."}

    # ------------------------------------------------------------ the timer
    def _active_session(self) -> dict | None:
        return self.db.one("SELECT * FROM sessions WHERE state IN ('running','paused','rate') "
                           "ORDER BY id DESC LIMIT 1")

    def _session_for_slip(self, code: str) -> dict | None:
        return self.db.one("SELECT * FROM sessions WHERE slip_code=? AND state IN "
                           "('running','paused','rate') ORDER BY id DESC LIMIT 1", code)

    def _session(self, sid: int) -> dict:
        return self.db.one("SELECT * FROM sessions WHERE id=?", sid)

    def _elapsed(self, s: dict, t: float | None = None) -> float:
        t = self.clock() if t is None else t
        if s["state"] in ("paused", "rate") and s["paused_ts"] is not None:
            end = s["paused_ts"]
        elif s["state"] in ("closed", "cancelled") and s["ended_ts"] is not None:
            end = s["ended_ts"]
        else:
            end = t
        return max(0.0, end - s["started_ts"] - s["paused_total_s"])

    def _session_view(self, s: dict | None, t: float | None = None) -> dict | None:
        if not s:
            return None
        total = s["planned_s"] + s["extended_s"]
        el = self._elapsed(s, t)
        return {"id": s["id"], "state": s["state"], "task_id": s["task_id"],
                "project_id": s["project_id"], "slip_code": s["slip_code"],
                "planned_s": s["planned_s"], "total_s": total, "elapsed_s": int(el),
                "remaining_s": max(0, int(round(total - el))),
                "started_at": _iso(s["started_ts"]), "ended_at": _iso(s["ended_ts"]),
                "end_reason": s["end_reason"], "rating": s["rating"]}

    def _focus_payload(self, s: dict) -> dict:
        return {"session": self._session_view(s), **self._task_payload(self.task(s["task_id"]))}

    def _start_session(self, slip: dict, t: dict, p: dict) -> dict:
        minutes = t["estimate_min"] or self.estimator.default
        sid = self.db.run(
            "INSERT INTO sessions(task_id,project_id,slip_code,state,planned_s,started_ts)"
            " VALUES(?,?,?,?,?,?)", t["id"], p["id"], slip["code"], "running", minutes * 60, self.clock())
        sess = self._session(sid)
        self.events.emit("focus.started", self._focus_payload(sess))
        return {"ok": True, "action": "timer_started", "project": p, "task": t,
                "session": self._session_view(sess),
                "message": f"Timer started: {minutes} min for “{t['title']}”."}

    def _end_session(self, s: dict, reason: str, at: float | None = None) -> dict:
        """Running/paused -> waiting for a rating. The clock stops at `at`."""
        at = self.clock() if at is None else at
        paused_ts = s["paused_ts"] if s["state"] == "paused" else at
        self.db.run("UPDATE sessions SET state='rate', paused_ts=?, ended_ts=?, end_reason=? WHERE id=?",
                    paused_ts, at, reason, s["id"])
        sess = self._session(s["id"])
        self.events.emit("focus.ended", {**self._focus_payload(sess), "reason": reason})
        return sess

    def _close_session(self, s: dict, state: str, reason: str | None = None,
                       rating: str | None = None):
        """End a session for good: state closed (rated / put back) or cancelled."""
        at = self.clock()
        was_running = s["state"] in ("running", "paused")
        self.db.run("UPDATE sessions SET state=?, ended_ts=COALESCE(ended_ts, ?), "
                    "end_reason=COALESCE(?, end_reason), rating=COALESCE(?, rating), "
                    "rated_ts=CASE WHEN ? IS NULL THEN rated_ts ELSE ? END WHERE id=?",
                    state, at, reason, rating, rating, at if rating else None, s["id"])
        sess = self._session(s["id"])
        if was_running or state == "cancelled":
            self.events.emit("focus.cancelled" if state == "cancelled" else "focus.ended",
                             {**self._focus_payload(sess), "reason": reason or sess["end_reason"]})
        return sess

    def tick(self) -> int:
        """End running timers whose time is up. Returns how many ended."""
        t = self.clock()
        due = [s for s in self.db.all("SELECT * FROM sessions WHERE state='running'")
               if t >= s["started_ts"] + s["paused_total_s"] + s["planned_s"] + s["extended_s"]]
        if not due:
            return 0
        with self.lock, self.db.tx():
            n = 0
            for s in due:
                s = self._session(s["id"])
                if s["state"] != "running":
                    continue
                end = s["started_ts"] + s["paused_total_s"] + s["planned_s"] + s["extended_s"]
                if t >= end:
                    self._end_session(s, "timeout", at=end)
                    n += 1
            return n

    def _ticker(self):
        while True:
            time.sleep(1.0)
            try:
                self.tick()
            except Exception:  # noqa: BLE001
                log.exception("timer tick failed")

    def focus_action(self, action: str, minutes: int | None = None) -> dict:
        """Desk/top-button controls: pause, resume, toggle, extend (+minutes), finish
        (done early, same as scanning the slip again), cancel."""
        action = (action or "").strip().lower()
        with self.lock, self.db.tx():
            s = self._active_session()
            if not s:
                raise PassError("no timer is going", 409)
            t = self.clock()
            if action == "toggle":
                if s["state"] == "rate":
                    raise PassError("rate it first", 409)
                action = "pause" if s["state"] == "running" else "resume"
            if action == "pause":
                if s["state"] != "running":
                    raise PassError("the timer isn't running", 409)
                self.db.run("UPDATE sessions SET state='paused', paused_ts=? WHERE id=?", t, s["id"])
                self.events.emit("focus.paused", self._focus_payload(self._session(s["id"])))
            elif action == "resume":
                if s["state"] != "paused":
                    raise PassError("the timer isn't paused", 409)
                self.db.run("UPDATE sessions SET state='running', paused_ts=NULL, "
                            "paused_total_s=paused_total_s+? WHERE id=?", t - s["paused_ts"], s["id"])
                self.events.emit("focus.resumed", self._focus_payload(self._session(s["id"])))
            elif action == "extend":
                m = _minutes(minutes)
                if s["state"] not in ("running", "paused"):
                    raise PassError("rate it first (red adds time)", 409)
                self.db.run("UPDATE sessions SET extended_s=extended_s+? WHERE id=?", m * 60, s["id"])
                self.events.emit("focus.extended", {**self._focus_payload(self._session(s["id"])),
                                                    "minutes": m})
            elif action == "finish":
                if s["state"] not in ("running", "paused"):
                    raise PassError("it's already waiting for a rating", 409)
                self._end_session(s, "early")
            elif action == "cancel":
                self._close_session(s, "cancelled", reason="cancel")
            else:
                raise PassError("action must be pause, resume, toggle, extend, finish or cancel")
        return self.desk()

    def rate(self, rating: str, extend_min: int | None = None, put_back: bool = False) -> dict:
        """The red/yellow/green screen. Green/yellow finish the step; red adds time or puts it back."""
        rating = (rating or "").strip().lower()
        if rating not in RATINGS:
            raise PassError("rating must be green, yellow or red")
        with self.lock, self.db.tx():
            s = self._active_session()
            if not s or s["state"] != "rate":
                raise PassError("nothing to rate right now", 409)
            slip = self.db.one("SELECT * FROM slips WHERE code=?", s["slip_code"])
            p = self.project(s["project_id"])
            if rating in ("green", "yellow"):
                self._close_session(s, "closed", rating=rating)
                self.events.emit("focus.rated", {**self._focus_payload(self._session(s["id"])),
                                                 "rating": rating})
                res = self._complete_slip(slip)
                if rating == "green" and res["action"] == "done":
                    done_task = res["task"]
                    res = self._start_next(self.project(p["id"]))
                    res.update(action="done_next_printed", done_task=done_task,
                               message=f"Done: “{done_task['title']}”. Next on “{p['title']}”: "
                                       f"“{res['task']['title']}”, ~{res['task']['estimate_min']} min. "
                                       f"Slip printed; scan it to start.")
                res["rating"] = rating
                return res
            if put_back:
                self._close_session(s, "closed", rating="red")
                self.events.emit("focus.rated", {**self._focus_payload(self._session(s["id"])),
                                                 "rating": "red", "put_back": True})
                res = self._put_back(p, slip)
                res["rating"] = "red"
                return res
            m = _minutes(extend_min, "red needs extend_min (minutes) or put_back")
            t = self.clock()
            elapsed = self._elapsed(s, t)
            self.db.run("UPDATE sessions SET state='running', paused_ts=NULL, paused_total_s=?, "
                        "extended_s=?, ended_ts=NULL, end_reason=NULL, rating='red', rated_ts=? WHERE id=?",
                        s["paused_total_s"] + (t - s["paused_ts"]), int(elapsed) + m * 60 - s["planned_s"],
                        t, s["id"])
            sess = self._session(s["id"])
            self.events.emit("focus.rated", {**self._focus_payload(sess), "rating": "red", "extend_min": m})
            self.events.emit("focus.extended", {**self._focus_payload(sess), "minutes": m})
            t_ = self.task(s["task_id"])
            return {"ok": True, "action": "extended", "rating": "red", "project": p, "task": t_,
                    "session": self._session_view(sess),
                    "message": f"{m} more min on “{t_['title']}”."}

    # ------------------------------------------------------------ retro
    def record_retro(self, pid: int, went_well: str = "", was_hard: str = "", next_time: str = "",
                     notes: str = "") -> dict:
        with self.lock, self.db.tx():
            p = self.project(pid)
            if p["status"] == "closed":
                raise PassError("that project is already closed", 409)
            if p["status"] != "ready_to_close":
                left = [t for t in self.tasks_of(pid) if t["status"] != "done"]
                if left or not self.tasks_of(pid):
                    raise PassError("the retro opens after the last slip on this card is done", 409)
            rid = self.db.run("INSERT INTO retros(project_id,went_well,was_hard,next_time,notes,created_at)"
                              " VALUES(?,?,?,?,?,?)", pid, went_well or "", was_hard or "",
                              next_time or "", notes or "", now())
            self.db.run("UPDATE slips SET status='done', resolved_at=? WHERE project_id=? AND "
                        "kind='retro' AND status='open'", now(), pid)
            retro = self.db.one("SELECT * FROM retros WHERE id=?", rid)
            self.events.emit("retro.recorded", {"project": p, "retro": retro})
            self._set_project_status(p, "closed", closed_at=now())
            self.events.emit("project.closed", {"project": self.project(pid), "retro": retro})
            return self.project_view(pid)

    # ------------------------------------------------------------ webhooks
    def add_webhook(self, url: str, events: str = "*", secret: str = "") -> dict:
        if not re.match(r"^https?://", url or ""):
            raise PassError("url must start with http:// or https://")
        wid = self.db.run("INSERT INTO webhooks(url,secret,events,active,created_at) VALUES(?,?,?,?,?)",
                          url, secret or "", events or "*", 1, now())
        return self.db.one("SELECT * FROM webhooks WHERE id=?", wid)

    # ------------------------------------------------------------ views
    def state(self) -> dict:
        active = self._active_slips()
        cur = None
        if active:
            a = active[0]
            tasks = self.tasks_of(a["project_id"])
            t = next(x for x in tasks if x["id"] == a["task_id"])
            idx = [x["id"] for x in tasks].index(t["id"])
            after = next((x for x in tasks[idx + 1:] if x["status"] in OPEN_TASK), None) or \
                next((x for x in tasks if x["status"] in OPEN_TASK), None)
            cur = {**a, "first_step": t["first_step"], "step": idx + 1, "steps": len(tasks),
                   "started_at": t["started_at"], "estimate_min": t["estimate_min"],
                   "after": after["title"] if after else None}
        projects = self.db.all("SELECT * FROM projects WHERE status!='closed' ORDER BY id")
        for p in projects:
            ts = self.tasks_of(p["id"])
            p["open_count"] = sum(t["status"] != "done" for t in ts)
            p["task_count"] = len(ts)
            nxt = next((t for t in ts if t["status"] in OPEN_TASK), None)
            p["next_open"] = nxt["title"] if nxt else None
        group = lambda st: [p for p in projects if p["status"] == st]  # noqa: E731
        done = self.db.all(
            "SELECT t.id, t.title, t.done_at, p.title AS project_title FROM tasks t "
            "JOIN projects p ON p.id=t.project_id WHERE t.status='done' "
            "ORDER BY t.done_at DESC, t.id DESC LIMIT 10")
        closed = self.db.all("SELECT id, title, closed_at FROM projects WHERE status='closed' "
                             "ORDER BY closed_at DESC, id DESC LIMIT 6")
        last = self.db.one("SELECT * FROM scans ORDER BY id DESC LIMIT 1")
        return {"now": cur, "also_active": active[1:], "focus": self.focus_view(),
                "in_progress": group("in_progress"),
                "todo": group("todo"), "backlog": group("backlog"),
                "ready_to_close": group("ready_to_close"), "done": done, "closed": closed,
                "last_scan": last, "server_time": now()}

    def focus_view(self) -> dict:
        """Phase of the timer: idle (no slip out) | ready (slip out, not scanned yet) |
        running | paused | rate (waiting for red/yellow/green)."""
        sess = self._active_session()
        if sess:
            return {"phase": sess["state"], "session": self._session_view(sess)}
        return {"phase": "ready" if self._active_slips() else "idle", "session": None}

    def desk(self) -> dict:
        """Everything the desk screen needs, flat and small (an ESP32 parses this every 2 s).
        `rev` changes whenever anything happened; the countdown runs locally from remaining_s."""
        rev = (self.db.one("SELECT MAX(id) AS n FROM events") or {}).get("n") or 0
        out = {"rev": rev, "phase": "idle", "task": "", "first_step": "", "project": "",
               "callsign": "", "card_code": "", "slip_code": "", "step": 0, "steps": 0,
               "estimate_min": 0, "total_s": 0, "remaining_s": 0, "elapsed_s": 0,
               "end_reason": "", "next_due": "", "next_due_label": "", "last_scan": "",
               "last_scan_age_s": -1}
        sess = self._active_session()
        slip = None
        if sess:
            slip = self.db.one("SELECT * FROM slips WHERE code=?", sess["slip_code"])
            sv = self._session_view(sess)
            out.update(phase=sess["state"], total_s=sv["total_s"], remaining_s=sv["remaining_s"],
                       elapsed_s=sv["elapsed_s"], end_reason=sess["end_reason"] or "")
        else:
            active = self._active_slips()
            if active:
                slip = self.db.one("SELECT * FROM slips WHERE code=?", active[0]["code"])
                out["phase"] = "ready"
        if slip:
            t = self.task(slip["task_id"])
            p = self.project(slip["project_id"])
            ids = [x["id"] for x in self.tasks_of(p["id"])]
            est = t["estimate_min"] or 0
            out.update(task=t["title"], first_step=t["first_step"], project=p["title"],
                       callsign=callsign(p["title"]), card_code=p["code"], slip_code=slip["code"],
                       step=ids.index(t["id"]) + 1, steps=len(ids), estimate_min=est)
            if out["phase"] == "ready":
                out.update(total_s=est * 60, remaining_s=est * 60)
        nd = self._next_due()
        if nd:
            out.update(next_due=nd["title"], next_due_label=nd["label"])
        last = self.db.one("SELECT * FROM scans ORDER BY id DESC LIMIT 1")
        if last:
            try:
                age = (dt.datetime.now().astimezone() - dt.datetime.fromisoformat(last["created_at"]))
                out.update(last_scan=last["message"], last_scan_age_s=int(age.total_seconds()))
            except ValueError:
                pass
        # The desk screen's fonts are ASCII only: fold quotes, dashes and accents.
        return {k: (_ascii(v) if isinstance(v, str) else v) for k, v in out.items()}

    def glance(self) -> dict:
        """Read-only summary for wall displays (island touchscreen, TRMNL, HA REST sensors).
        Everything desk() has, plus ready-to-print text lines and the board by column."""
        d = self.desk()
        rem = int(d["remaining_s"] or 0)
        d["time_left"] = f"{rem // 60}:{rem % 60:02d}" if d["phase"] in ("running", "paused", "ready") else ""
        labels = {"idle": "No timer", "ready": "Scan slip to start", "running": "Working",
                  "paused": "Paused", "rate": "Rate it on the desk"}
        d["status"] = labels.get(d["phase"], d["phase"])
        d["headline"] = d["task"] or "Nothing in progress"
        d["subline"] = (f"{d['callsign']} - step {d['step']}/{d['steps']}" if d["task"] else
                        (f"Next due: {d['next_due']} ({d['next_due_label']})" if d["next_due"] else ""))
        cols = {"backlog": [], "todo": [], "in_progress": [], "ready_to_close": []}
        for r in self.db.all("SELECT id, title, status FROM projects WHERE status IN "
                             "('backlog','todo','in_progress','ready_to_close') ORDER BY id"):
            cols[r["status"]].append(_ascii(r["title"]))
        d["board"] = cols
        d["counts"] = {k: len(v) for k, v in cols.items()}
        return d

    def _next_due(self) -> dict | None:
        rows = self.db.all("SELECT title, due FROM projects WHERE status!='closed' AND due!=''")
        best = None
        today = dt.date.today()
        for r in rows:
            d = _due_date(r["due"])
            if d and (best is None or d < best[0]):
                best = (d, r["title"])
        if not best:
            return None
        n = (best[0] - today).days
        label = ("today" if n == 0 else "tomorrow" if n == 1 else f"in {n} days" if n > 1
                 else "yesterday" if n == -1 else f"{-n} days late")
        return {"title": best[1], "due": best[0].isoformat(), "days": n, "label": label}

    def sessions(self, limit: int = 50) -> list[dict]:
        rows = self.db.all("SELECT s.*, t.title AS task_title, p.title AS project_title FROM sessions s "
                           "JOIN tasks t ON t.id=s.task_id JOIN projects p ON p.id=s.project_id "
                           "ORDER BY s.id DESC LIMIT ?", limit)
        return [{**self._session_view(r), "task_title": r["task_title"],
                 "project_title": r["project_title"], "estimate_min": r["planned_s"] // 60,
                 "rated_at": _iso(r["rated_ts"])} for r in rows]
