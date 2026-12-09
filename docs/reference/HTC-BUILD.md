# HTC (Himbo Task Control, formerly "The Pass") — Build-out Document

Compiled 2026-10-21 ~9:40 PM CT, read-only. No secrets included (tokens, passwords, webhook IDs/URLs omitted on purpose).

**Tag legend**
- **VERIFIED (how/when):** checked against source on the box, live HA MCP, or a direct observation, with the date.
- **UNVERIFIED:** from memory, notes, or inference, not re-checked today.

> **Big caveat:** the add-on running on the Pi is **v0.3.2**. The newest *source* on the box is **v0.2.2** (`addon-repo/`), plus a **v0.3.0 patch**. Code details below describe 0.2.x/0.3.0. Anything added in 0.3.1–0.3.2 (rename to HTC, desk reprint button, ClickUp work) is **not in box source**. Re-check against the deployed code before building a display.

---

## 1. Architecture

```
ClickUp "Himbodex" → HTC list ─┐                         ┌─ D450 label printer (USB /dev/usb/lp0) — project CARDS / strips
                               ├─ n8n (swappable bridge) ─┤ HTC add-on on HA Pi (192.168.1.92:8787)
Nextcloud Deck "HimboTeam" ────┘                         └─ ESC/POS receipt printer 192.168.1.87:9100 — task SLIPS
                                                             ↑ USB barcode scanner (evdev) / scanner & projector pages
HA automations (notification intake → /config/audit.db, events pass_notification_sorted/acked, hourly slips)
```

- **The HA Pi host:** HA OS 18.3, rpi5-64, core-2026.10.1, supervisor-2026.10.3, beta channel. **VERIFIED** (HA MCP system health, 2026-10-21).
- **The HTC add-on:** installed as "HTC (Himbo Task Control)" **0.3.2**, slug `df1896f6_the_pass`. **VERIFIED** (HA MCP installed_addons, 2026-10-21).
- **n8n:** add-on 0.3.8 is installed. **VERIFIED** (HA MCP, 2026-10-21).
  - n8n is the swappable translator, so HTC only knows its own API. **VERIFIED** (n8n/README.md design statement).
  - Whether the workflows are currently active and succeeding is **UNVERIFIED**, because the n8n API returns 401.
- **The hub model:** HTC sits between the ClickUp Himbodex "HTC" list and Nextcloud Deck board "HimboTeam". **UNVERIFIED** for the ClickUp side.
  - Box source/README covers only Deck.
  - A ClickUp sync exists in some form (`/workspace/cusync/htc_list.json`; "ClickUp list failed" log errors), but its mechanism wasn't traced.
- **The core concepts:** Cards = projects (4x6 labels). Slips = tasks (receipts). Scanning is the only kitchen input, and HTC never assigns the next task. **VERIFIED** (DOCS.md).

## 2. Source location / repo

- **Add-on repo URL:** `https://github.com/thathimbo/the-pass-addons` (maintainer Logan Roth). **VERIFIED** (config.yaml + repository.yaml on box). Whether the remote is up to date with 0.3.2 is **UNVERIFIED**.
- **Box export (2026-10-14):** `/workspace/htcx/htc-export/pass/` (also `/workspace/htc-export-2026-10-14.zip`). **VERIFIED** (exists).
  - `addon/the-pass/`: v0.2.1
  - `addon-repo/the-pass/`: v0.2.2 (adds `rawprint.py`)
  - `app/`: the standalone app, tests, demo
  - `scanner/addon-0.3.0.patch`: the evdev scanner
  - `n8n/`: `deck-to-pass.json`, `pass-to-deck.json`, `inbox.json`, README, deploy
  - `digest/new/`: the HA notification intake, audit, and awake YAML, plus `bin/audit.py`
  - `htc/strip_card.py` + `htc-strip-example-*.png`: the strip mockups
  - `pwa/`: setup, ingest, outputs, and himbodex pages
- **Module layout (Python/FastAPI):**
  - `web.py`: routes
  - `core.py`: the scan loop and state machine
  - `db.py`: SQLite
  - `events.py`: event log and webhooks
  - `printers.py`: ESC/POS, TSPL, CUPS, PNG
  - `render.py`: card and slip images
  - `rawprint.py`: the 9101 listener
  - `static/`: projector, scanner, and desk HTML
  - **VERIFIED** (source).

## 3. Network endpoints

Base URL: `http://192.168.1.92:8787`. It is LAN only, and the box can't reach it. Unless noted, routes come from `web.py` 0.2.x and are **VERIFIED in source**. They're **UNVERIFIED live on 0.3.2**, except `/desk`, which was confirmed working by Logan on 2026-10-15.

### Pages

| Path | Purpose |
|---|---|
| `/`, `/projector` | Projector view, which also catches scanner keystrokes. This is the most likely base for a display. |
| `/scanner` | Scan input page |
| `/desk` | Capture a project and print or reprint its card. **VERIFIED** live 2026-10-15. 0.3.2 has a per-project "reprint card" button. |
| `/retro`, `/retro/{pid}` (GET/POST) | Retro form, opened from the retro slip QR |
| `/docs` | Auto-generated OpenAPI docs. Use this to get the exact 0.3.2 API. |

### API

| Method | Path | Auth* |
|---|---|---|
| POST | `/scan`, `/api/scan` | – |
| GET | `/api/state` (full view state, best for a display) | – |
| GET | `/api/health` (add-on watchdog; in 0.3.0 it also shows the scanner device, grab state, and last code) | – |
| GET/POST | `/api/projects` | POST: yes |
| GET/PATCH | `/api/projects/{pid}` | PATCH: yes |
| POST | `/api/projects/{pid}/tasks`, `/print-card`, `/retro` | yes |
| GET/POST | `/api/tasks`; GET/PATCH `/api/tasks/{tid}` | writes: yes |
| POST | `/api/print/reminder`, `/api/print/notification` | yes |
| GET | `/api/printers`; POST `/api/printers/test` `{"device":"label"\|"receipt"}`; POST `/api/printers/label-diagnostic` | writes: yes |
| GET | `/api/printouts` | – |
| GET/POST/DELETE | `/api/webhooks`, `/api/webhooks/{wid}/test`, `/api/webhooks/deliveries` | yes |
| GET | `/api/events` (pollable event log) | – |

\*Auth means the `token` option is passed as a Bearer token. The deployed add-on has **no token set**, so writes are open on the LAN. That's **UNVERIFIED** today, from memory.

- **Raw label print port 9101/TCP** (`label_raw_port`, 0 = off). One TCP connection is one job: CUPS raster RaS2/RaS3 or PNG/JPEG/BMP/GIF/TIFF. It only accepts private/loopback clients, which keeps HTC the only writer to `/dev/usb/lp0`. **VERIFIED** (0.2.2 source + CHANGELOG). Live status is **UNVERIFIED**.
- **Internal addresses** (n8n README). **VERIFIED** in docs, **UNVERIFIED** live:
  - HTC from n8n: `http://df1896f6-the-pass:8787`
  - n8n from HTC: `http://a0d7b954-n8n:5678/webhook/...` (path omitted)
  - Port 5678 is deliberately not published.
- **HA ingress** (`/hassio/ingress/...`) does **not** work for /desk. **VERIFIED** (failed 2026-10-15).
  - `https://home.himbo.net` does not expose 8787.

## 4. Data model (add-on SQLite, `db.py` 0.2.x — VERIFIED in source)

- **Status values:**
  - `projects.status`: backlog → todo → in_progress → ready_to_close → closed
  - `tasks.status`: backlog | todo | in_progress | done
- **projects:** `id, code (C+6), title, notes, status, source, external_id, created_at, updated_at, card_printed_at, started_at, ready_at, closed_at`
- **tasks:** `id, project_id, title, first_step, position, status, source, external_id, put_backs, created/updated/started/done_at`
- **slips:** `id, code (S+6), kind (task|retro|reminder|notification|void_notice|note), project_id, task_id, status (open|done|void|info), title, body, created_at, resolved_at`
- **Other tables:**
  - `retros` (went_well, was_hard, next_time, notes)
  - `webhooks` (url, secret, events filter, active)
  - `events` (type, payload JSON)
  - `deliveries`
  - `printouts` (device, kind, path, ref)
  - `scans` (code, action, message)
- **Status meanings:** "in_progress" means the card was scanned. "ready_to_close" means the last slip was scanned. "closed" means the retro is in.
- **Current live data:** one open project, "Uploading videos" (P1, code C7VX9QC, ready_to_close). **UNVERIFIED** today (last seen 2026-10-15).

### QR / code prefixes (VERIFIED in source)

| Prefix | Meaning |
|---|---|
| `C` + 6 chars | Project card |
| `S` + 6 chars | Task / other slip |
| `RETRO:<pid>` | Opens the retro form |
| `N` + 8 chars | Notification ack code, from `/config/bin/audit.py`, handled by an HA automation rather than the add-on |

### Outbound event types (`events.py`)

- **Event list:**
  - project.created, project.updated, project.status_changed, project.card_printed, project.ready_to_close, project.closed
  - retro.recorded
  - task.created, task.updated, task.status_changed, task.started, task.done, task.put_back
  - slip.printed, slip.voided
  - reminder.printed, reminder.acknowledged, notification.printed
  - scan.received
  - webhook.test
- **Envelope:** `{"id","event","at","data"}`, with header `X-Pass-Event` and an optional HMAC `X-Pass-Signature: sha256=…`. Delivery makes 3 attempts.
- **Filters:** `*`, exact names, or prefixes like `task.*`.

## 5. HA events + audit DB (VERIFIED in `digest/new/*.yaml`, `bin/audit.py`; live deploy of these exact versions UNVERIFIED)

- **`pass_notification_sorted`:** fired per classified notification. Fields: `audit_id, stage, section, section_name, print_now, kind, by, sender, app, title, person, known`.
- **`pass_notification_acked`:** fired when an N-code is scanned. Fields: `code, slip, scope, audit_ids, label, first, printed_at`.
- **`/config/audit.db`** (SQLite, written by `/config/bin/audit.py`; read-only query script accepts only SELECT/WITH). Tables:
  - `raw`
  - `items` (ikey, source, device, app, channel, sender, title, body, received)
  - `decisions` (stage, by, section, print_now, kind, why, batch)
  - `grok_calls`
  - `prints` (slip, kind, status, ikeys, text, error)
  - `events`
  - `acks` (code, slip, scope, ikeys, label, acked_ts, acked_by)
- **Printing rules:** DMs print immediately and group chats batch onto an hourly slip. Printing is on by default and holds only on sleep signals. **UNVERIFIED** (memory, 2026-10-10).

## 6. n8n sync flows (VERIFIED in `n8n/README.md` + JSON; running state UNVERIFIED — n8n API 401)

- **deck-to-pass (every minute):**
  - Reads Deck board `2` HimboTeam, feed stacks `Backlog, To Do, Doing`.
  - Each card is sent with `source: nextcloud-deck` and `external_id "<board>:<card>"`, with no duplicates.
  - Unticked `- [ ]` checklist lines become tasks. With no checklist, the card becomes a one-step project.
  - Notes carry the `deck_stack`, `deck_labels`, `deck_card`, and `deck_due` lines.
  - Cards labeled "To review" are skipped until the label is removed (memory).
- **pass-to-deck (webhook on `project.status_changed`):** default `status_to_stack` is `todo=To Do, in_progress=Doing, ready_to_close=Done`. Blocked is never touched.
- **inbox.json:** the ingest curator, which combines text matching with a cloud AI. Everything lands in Backlog with the label "To review", repeats get a "said again" comment, and possible duplicates get a "might be the same as" link. **UNVERIFIED** (memory, 2026-10-07).
- **ClickUp ↔ HTC mapping:** **UNVERIFIED / undocumented in box source.**
- **Deck API host:** the Nextcloud server `team.cunt.support`. Deck 1.14.9 / Nextcloud 30 per README.

## 7. Printers

- **Label printer:**
  - A QIN "LabelPrinter" D450, USB 2e3c:5756, on `/dev/usb/lp0`, replacing the dead Polono PL80E. **VERIFIED** (shared memory, observed 2026-10-06/07; it printed cards).
  - TSPL BITMAP over USB. The header is SIZE 100x150 mm, GAP 3 mm, DIRECTION/REFERENCE 0,0, SET TEAR ON, SPEED, DENSITY, CLS.
  - The image is sent in 200-row bands, then PRINT 1,1. Defaults are density 8, speed 3, gap 3 mm, `label_thin` 0.5 (hatching to avoid power-spike resets).
  - The source comments and the card size (800x1200 dots = 100x150 mm) are written for the PL80E. The strip mockup uses 1218x812 at **203 dpi** (6x4 in).
  - Whether 0.3.2 retuned for the D450 is **UNVERIFIED**.
- **CUPS:** the D450 is shared over the CUPS add-on to the Mac as "QIN D450 Label 4x6". Jobs route through HTC's raw 9101 port. **VERIFIED** (memory, live 2026-10-11).
  - The exact queue name "D450_Label" is **UNVERIFIED**.
  - The CUPS add-on still had its default admin login as of 2026-10-11. Change it.
- **Receipt printer:** an ESC/POS printer at 192.168.1.87:9100. Slips go out as 576-dot raster (GS v 0) with a partial cut and 3 retries if busy. **VERIFIED** (source; a test printed 2026-10-07).

## 8. Card / strip design v3 (UNVERIFIED — spec from memory/brief, not found as a written spec on box)

- **Intended spec:**
  - Proportions modeled on ATC flight strips, on a foldable 4x6 label.
  - The top band is the strip that shows in the rack: a short descriptor plus the full title **above a dashed fold line**.
  - The rest is the tab: QR, steps, notes.
  - **No descriptive field labels.**
- **What's on the box:** the mockup `htc/strip_card.py` (6x4 in, 1218x812, 1-bit, fold at 264 px = 1.3 in, dashed line with "FOLD HERE", NOTES section) still draws labels like "TYPE/STACK". It predates v3, or v3 lives only in deployed code.
- Treat the deployed `render.py` as truth.

## 9. Deploy steps (UNVERIFIED as written; from memory)

1. Deploy from the **studio Mac**, which is on the LAN. SSH to the HA Pi (192.168.1.92) with key `~/.ssh/id_ed25519_ha`. The box cannot reach the LAN.
2. Copy the add-on folder into the Pi's local add-ons (or push to the GitHub repo and update via the add-on store). Bump `version` in config.yaml, then rebuild/restart the add-on in HA → Settings → Add-ons.
3. Smoke test with `curl http://192.168.1.92:8787/api/health`, `/api/printers`, and a `POST /api/printers/test`. A label test prints paper, so only run it with Logan's OK.
4. See `addon/INSTALL.md` and `n8n/deploy/` in the export for the original steps.

## 10. Known issues

| Issue | Status |
|---|---|
| n8n API returns 401, so run history can't be read | VERIFIED (≈2026-10-15/16) |
| Intermittent DNS failures and timeouts to the Nextcloud server | VERIFIED in logs (≈2026-10-15/16) |
| "ClickUp list failed" errors; 502s around HA restarts | VERIFIED in logs (≈2026-10-15/16) |
| HA ingress paths don't work for /desk; 8787 is LAN-only | VERIFIED 2026-10-15 |
| Phone feeds: razr has been stale since 10/16, iPhone ANCS bridges unavailable, Pixel Fold is the only live feed and keeps dying | VERIFIED via health checks through 2026-10-20 |
| Mosquitto add-on in error with an empty log (EMQX is running) | UNVERIFIED today (last seen ≈10/16). Mosquitto 7.1.2 is installed per HA MCP 10/21. |
| Zigbee2MQTT in error, Sonoff stick at /dev/ttyUSB0 missing. A migration to the NSPanel Pro is in progress, and alerts are suppressed. | Known/intentional |
| ClickUp "Audit totals" chart shows more than 1,000 tasks vs 779 expected | UNVERIFIED, not investigated |
| Deployed 0.3.2 source isn't on the box (only 0.2.2 + the 0.3.0 patch) | VERIFIED 2026-10-21 |
| Add-on has no API token, so LAN writes are unauthenticated | UNVERIFIED today |

## 11. Display-integration notes for Claude

- **Read-only data:** poll `GET /api/state` (the projector uses a 2 s poll) and/or `GET /api/events`. Alternatively, register a webhook (`POST /api/webhooks`, filter e.g. `project.*,task.*,slip.*`).
- **Notification flow:** use HA events `pass_notification_sorted` / `_acked`, or query `/config/audit.db` read-only.
- **Fetch first:** get `http://192.168.1.92:8787/docs` from the LAN to confirm the 0.3.2 routes before coding.
