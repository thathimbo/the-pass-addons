#!/usr/bin/env python3
"""
print_ledger.py — "this already came out of the printer once".

Logan's rule (2026-08-16): once an item has appeared in a digest it must never
appear in one again. The digest used to rebuild its DECIDE block from the LIVE
sensor.triage_do_now every half hour, so an Asana task he had already dealt with
in real life — but not ticked off — printed forever. That is the single fastest
way to teach someone to ignore their own printer.

So: a durable ledger of keys that have been printed, on disk, surviving restarts.

    print_ledger.py claim  --b64 <base64 JSON list of keys>
        Atomically returns the subset NOT seen before, and records them.
        This is what a digest wants: filter and mark in one step, so a crash
        between the two cannot double-print or silently swallow.

    print_ledger.py seen   --b64 <...>     -> which keys are already recorded
    print_ledger.py forget --b64 <...>     -> drop keys (lets them print again)
    print_ledger.py stats                  -> size / oldest / newest
    print_ledger.py prune  [--days N]      -> drop entries older than N (def 30)

Keys are opaque strings; the caller decides what identity means. Entries are
kept with a timestamp so the file cannot grow without bound.
"""

import argparse
import base64
import json
import os
import tempfile
import time

LEDGER = os.environ.get("PRINT_LEDGER_PATH", "/config/print_ledger.json")
MAX_ENTRIES = 5000


def load():
    try:
        with open(LEDGER) as f:
            d = json.load(f)
            return d if isinstance(d, dict) else {}
    except (FileNotFoundError, ValueError):
        return {}


def save(d):
    # Trim oldest first if it has run away.
    if len(d) > MAX_ENTRIES:
        for k, _ in sorted(d.items(), key=lambda kv: kv[1])[: len(d) - MAX_ENTRIES]:
            d.pop(k, None)
    # Atomic replace: a half-written ledger would re-print everything.
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(LEDGER) or ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(d, f)
        os.replace(tmp, LEDGER)
    except Exception:
        os.path.exists(tmp) and os.unlink(tmp)
        raise


def keys_from(b64):
    if not b64:
        return []
    try:
        v = json.loads(base64.b64decode(b64).decode("utf-8", "replace"))
    except Exception:
        return []
    if not isinstance(v, list):
        return []
    return [str(k) for k in v if str(k).strip()]


def cmd_claim(args):
    want = keys_from(args.b64)
    d = load()
    now = int(time.time())
    fresh = []
    for k in want:
        if k not in d:
            d[k] = now
            fresh.append(k)
    if fresh:
        save(d)
    print(json.dumps({"ok": True, "fresh": fresh, "n_fresh": len(fresh),
                      "n_seen": len(want) - len(fresh), "total": len(d)}))


def cmd_seen(args):
    d = load()
    want = keys_from(args.b64)
    print(json.dumps({"ok": True, "seen": [k for k in want if k in d]}))


def cmd_forget(args):
    d = load()
    gone = [k for k in keys_from(args.b64) if d.pop(k, None) is not None]
    save(d)
    print(json.dumps({"ok": True, "forgot": gone, "total": len(d)}))


def cmd_stats(_args):
    d = load()
    ts = sorted(d.values()) or [0]
    print(json.dumps({"ok": True, "total": len(d), "path": LEDGER,
                      "oldest": ts[0], "newest": ts[-1]}))


def cmd_prune(args):
    d = load()
    cutoff = int(time.time()) - args.days * 86400
    before = len(d)
    d = {k: v for k, v in d.items() if v >= cutoff}
    save(d)
    print(json.dumps({"ok": True, "pruned": before - len(d), "total": len(d)}))


def main():
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    for name, fn in (("claim", cmd_claim), ("seen", cmd_seen), ("forget", cmd_forget)):
        s = sub.add_parser(name)
        s.add_argument("--b64", required=True)
        s.set_defaults(func=fn)
    sub.add_parser("stats").set_defaults(func=cmd_stats)
    s = sub.add_parser("prune")
    s.add_argument("--days", type=int, default=30)
    s.set_defaults(func=cmd_prune)
    a = p.parse_args()
    return a.func(a)


if __name__ == "__main__":
    raise SystemExit(main() or 0)
