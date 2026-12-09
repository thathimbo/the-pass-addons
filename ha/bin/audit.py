#!/usr/bin/env python3
"""
audit.py - the audit trail for the bots: every raw item that comes in and every
decision made about it. One SQLite file, stdlib only, nothing resident.

Writers never break the caller: `add` always exits 0 and prints {"ok": false,
"error": ...} on failure, so a full disk or a locked file can't stop a print.

    audit.py add  --b64 <base64 JSON>    one row or a list of rows:
                                         {"table": "raw|items|decisions|grok_calls|prints|events",
                                          "row": {...}}
    audit.py ack  --code N2345ABCD       mark a printed item/slip seen (from a scan)
    audit.py view --b64 <base64 JSON>    read-only. {"preset": "recent|item|slips|grok|errors|counts",
                                          "arg": ..., "limit": 50} or {"sql": "SELECT ..."}
    audit.py tail [N]                    last N rows across tables, plain text (for SSH)
    audit.py sql "SELECT ..."            read-only query, JSON lines (for SSH)
    audit.py stats

Any source can log through Home Assistant's local-only webhook (see
packages/audit_log.yaml), which calls `add`. Python callers import log()/log_many().
"""
import base64, json, os, sqlite3, sys, time, datetime

DB = os.environ.get("AUDIT_DB", "/config/audit.db")

SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS raw (
  id INTEGER PRIMARY KEY, ts TEXT NOT NULL, kind TEXT, device TEXT, app TEXT,
  sender TEXT, title TEXT, body TEXT, payload TEXT);
CREATE TABLE IF NOT EXISTS items (
  ikey TEXT PRIMARY KEY, ts TEXT NOT NULL, source TEXT, device TEXT, app TEXT,
  channel TEXT, sender TEXT, title TEXT, body TEXT, received TEXT);
CREATE TABLE IF NOT EXISTS decisions (
  id INTEGER PRIMARY KEY, ts TEXT NOT NULL, ikey TEXT, stage TEXT, by TEXT,
  section TEXT, print_now INTEGER, kind TEXT, why TEXT, batch TEXT);
CREATE TABLE IF NOT EXISTS grok_calls (
  id INTEGER PRIMARY KEY, ts TEXT NOT NULL, batch TEXT, stage TEXT, n_items INTEGER,
  ms INTEGER, ok INTEGER, error TEXT, request TEXT, response TEXT);
CREATE TABLE IF NOT EXISTS prints (
  id INTEGER PRIMARY KEY, ts TEXT NOT NULL, slip TEXT, kind TEXT, status TEXT,
  ikeys TEXT, text TEXT, error TEXT);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY, ts TEXT NOT NULL, source TEXT, kind TEXT, ref TEXT,
  data TEXT, error TEXT);
CREATE TABLE IF NOT EXISTS acks (
  code TEXT PRIMARY KEY, ts TEXT NOT NULL, slip TEXT, scope TEXT, ikeys TEXT, label TEXT,
  acked_ts TEXT, acked_by TEXT);
CREATE INDEX IF NOT EXISTS raw_ts ON raw(ts);
CREATE INDEX IF NOT EXISTS items_ts ON items(ts);
CREATE INDEX IF NOT EXISTS dec_ikey ON decisions(ikey);
CREATE INDEX IF NOT EXISTS dec_ts ON decisions(ts);
CREATE INDEX IF NOT EXISTS prints_ts ON prints(ts);
CREATE INDEX IF NOT EXISTS events_ts ON events(ts);
"""
COLS = {
    "raw": ["ts", "kind", "device", "app", "sender", "title", "body", "payload"],
    "items": ["ikey", "ts", "source", "device", "app", "channel", "sender", "title", "body", "received"],
    "decisions": ["ts", "ikey", "stage", "by", "section", "print_now", "kind", "why", "batch"],
    "grok_calls": ["ts", "batch", "stage", "n_items", "ms", "ok", "error", "request", "response"],
    "prints": ["ts", "slip", "kind", "status", "ikeys", "text", "error"],
    "events": ["ts", "source", "kind", "ref", "data", "error"],
    "acks": ["code", "ts", "slip", "scope", "ikeys", "label", "acked_ts", "acked_by"],
}
ACK_ALPHABET = "23456789ABCDEFGHJKMNPQRSTVWXYZ"  # same as The Pass; no 0/O/1/I/L/U


def new_ack(conn, slip, scope, ikeys, label):
    """Scan code for a printed item or slip: 'N' + 8 chars. The Pass's own codes are
    'C'/'S' + 6, so these can never collide with a card or task slip."""
    import secrets
    while True:
        code = "N" + "".join(secrets.choice(ACK_ALPHABET) for _ in range(8))
        try:
            conn.execute("INSERT INTO acks(code,ts,slip,scope,ikeys,label) VALUES(?,?,?,?,?,?)",
                         (code, now_iso(), slip, scope, json.dumps(ikeys), (label or "")[:120]))
            return code
        except sqlite3.IntegrityError:
            continue


def ack(code, by="scan"):
    """Mark a code acknowledged. Returns the ack row (with 'first': True the first time)."""
    code = "".join(ch for ch in str(code).upper() if ch.isalnum())
    c = connect()
    try:
        r = c.execute("SELECT code, ts, slip, scope, ikeys, label, acked_ts FROM acks WHERE code=?",
                      (code,)).fetchone()
        if not r:
            return {"ok": True, "found": False, "code": code}
        first = r[6] is None
        if first:
            c.execute("UPDATE acks SET acked_ts=?, acked_by=? WHERE code=?", (now_iso(), by, code))
        c.execute("INSERT INTO events(ts,source,kind,ref,data) VALUES(?,?,?,?,?)",
                  (now_iso(), by, "ack" if first else "ack_again", code,
                   json.dumps({"slip": r[2], "scope": r[3]})))
        return {"ok": True, "found": True, "first": first, "code": code, "slip": r[2],
                "scope": r[3], "ikeys": json.loads(r[4] or "[]"), "label": r[5],
                "printed_at": r[1]}
    finally:
        c.close()


def now_iso():
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def connect(ro=False):
    if ro:
        c = sqlite3.connect("file:%s?mode=ro" % DB, uri=True, timeout=5)
        c.execute("PRAGMA query_only=ON")
        return c
    c = sqlite3.connect(DB, timeout=5, isolation_level=None)
    c.execute("PRAGMA busy_timeout=5000")
    c.executescript(SCHEMA)
    return c


def _val(v):
    if v is None or isinstance(v, (int, float, str)):
        return v if not isinstance(v, bool) else int(v)
    return json.dumps(v, ensure_ascii=False, default=str)


def log_many(rows, conn=None):
    """rows: [{"table": t, "row": {...}}]. Returns count written. Raises on failure."""
    own = conn is None
    c = conn or connect()
    n = 0
    try:
        c.execute("BEGIN")
        for r in rows:
            t = r.get("table")
            if t not in COLS:
                continue
            row = dict(r.get("row") or {})
            row.setdefault("ts", now_iso())
            cols = [k for k in COLS[t] if k in row]
            verb = "INSERT OR IGNORE" if t == "items" else "INSERT"
            c.execute("%s INTO %s (%s) VALUES (%s)" % (verb, t, ",".join(cols), ",".join("?" * len(cols))),
                      [_val(row[k]) for k in cols])
            n += 1
        c.execute("COMMIT")
    except Exception:
        try:
            c.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        if own:
            c.close()
    return n


def log(table, **row):
    return log_many([{"table": table, "row": row}])


def safe_log_many(rows):
    try:
        return log_many(rows)
    except Exception as e:  # never break the caller
        return "error: %s" % e


def _decode(b64):
    return json.loads(base64.b64decode(b64).decode("utf-8", "replace"))


PRESETS = {
    "recent": ("SELECT i.received, i.app, i.sender, i.title, d.by, d.section, d.print_now, d.why, d.stage "
               "FROM items i LEFT JOIN decisions d ON d.id = (SELECT max(id) FROM decisions WHERE ikey=i.ikey) "
               "ORDER BY i.ts DESC LIMIT ?"),
    "item": ("SELECT 'item' t, ts, ikey, app, sender, title, body, NULL FROM items WHERE ikey=:a "
             "UNION ALL SELECT 'decision', ts, stage, by, section, print_now, why, batch FROM decisions WHERE ikey=:a "
             "UNION ALL SELECT 'print', ts, slip, kind, status, NULL, NULL, NULL FROM prints WHERE ikeys LIKE '%'||:a||'%' "
             "ORDER BY 2"),
    "slips": "SELECT ts, slip, kind, status, text, error FROM prints ORDER BY id DESC LIMIT ?",
    "grok": "SELECT ts, batch, stage, n_items, ms, ok, error FROM grok_calls ORDER BY id DESC LIMIT ?",
    "errors": ("SELECT ts, 'grok' src, batch, error FROM grok_calls WHERE ok=0 "
               "UNION ALL SELECT ts, 'print', slip, error FROM prints WHERE error IS NOT NULL AND error!='' "
               "UNION ALL SELECT ts, source, kind, error FROM events WHERE error IS NOT NULL AND error!='' "
               "ORDER BY 1 DESC LIMIT ?"),
    "counts": ("SELECT substr(i.ts,1,10) day, d.section, count(*) n FROM items i JOIN decisions d "
               "ON d.id = (SELECT max(id) FROM decisions WHERE ikey=i.ikey) GROUP BY 1,2 ORDER BY 1 DESC, 3 DESC LIMIT ?"),
    "raw": "SELECT ts, kind, device, app, sender, title, body FROM raw ORDER BY id DESC LIMIT ?",
    "events": "SELECT ts, source, kind, ref, data, error FROM events ORDER BY id DESC LIMIT ?",
    "acks": "SELECT ts, code, slip, scope, label, acked_ts FROM acks ORDER BY ts DESC LIMIT ?",
}


def view(q):
    c = connect(ro=True)
    try:
        limit = max(1, min(int(q.get("limit", 50)), 500))
        if q.get("sql"):
            sql = str(q["sql"]).strip().rstrip(";")
            if not sql.lower().startswith(("select", "with")):
                raise ValueError("read-only: SELECT/WITH only")
            cur = c.execute(sql)
            rows = cur.fetchmany(limit)
        else:
            p = q.get("preset", "recent")
            sql = PRESETS[p]
            cur = c.execute(sql, {"a": q.get("arg", "")} if p == "item" else (limit,))
            rows = cur.fetchall()
        cols = [d[0] for d in cur.description]
        return {"ok": True, "columns": cols, "rows": [list(r) for r in rows]}
    finally:
        c.close()


def main(argv):
    cmd = argv[1] if len(argv) > 1 else "stats"
    if cmd == "add":
        try:
            v = _decode(argv[argv.index("--b64") + 1])
            rows = v if isinstance(v, list) else [v]
            print(json.dumps({"ok": True, "written": log_many(rows)}))
        except Exception as e:
            print(json.dumps({"ok": False, "error": str(e)[:300]}))
        return 0
    if cmd == "ack":
        try:
            print(json.dumps(ack(argv[argv.index("--code") + 1]), ensure_ascii=False))
        except Exception as e:
            print(json.dumps({"ok": False, "error": str(e)[:300]}))
        return 0
    if cmd == "view":
        try:
            print(json.dumps(view(_decode(argv[argv.index("--b64") + 1])), ensure_ascii=False, default=str))
        except Exception as e:
            print(json.dumps({"ok": False, "error": str(e)[:300]}))
        return 0
    if cmd == "sql":
        r = view({"sql": argv[2], "limit": 500})
        for row in r.get("rows", []):
            print(json.dumps(dict(zip(r["columns"], row)), ensure_ascii=False, default=str))
        return 0
    if cmd == "tail":
        n = int(argv[2]) if len(argv) > 2 else 30
        r = view({"preset": "recent", "limit": n})
        for row in r["rows"]:
            print(" | ".join("" if x is None else str(x)[:60] for x in row))
        return 0
    if cmd == "stats":
        c = connect(ro=True)
        out = {t: c.execute("SELECT count(*) FROM %s" % t).fetchone()[0] for t in COLS}
        out["bytes"] = os.path.getsize(DB)
        print(json.dumps(out))
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
