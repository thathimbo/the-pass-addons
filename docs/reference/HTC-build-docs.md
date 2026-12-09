# HTC (Himbo Task Control, formerly "The Pass"): build-out document

Compiled Wed 2026-10-21, about 9:45 PM CT. Read-only: nothing was changed or printed while compiling this.
Base: Grok Bot's `/workspace/htc-docs/HTC-BUILD.md`, re-checked and merged with the add-on source, the n8n workflow JSON, HA, and shared memory.
No secrets are included. Tokens, passwords, API keys, and webhook secrets are left out on purpose.

**Tags**
- **VERIFIED (source, date)**: checked today against the named source.
- **UNVERIFIED**: from memory, notes, or inference, and not re-checked today.

**Primary source.** The add-on repo is `https://github.com/thathimbo/the-pass-addons`, and its box clone is `/workspace/pass/addon-repo/the-pass`.
- **VERIFIED (git ls-remote, 2026-10-21):** GitHub `main` and the box clone are the same commit, `3e2af0b` (2026-10-14 6:27 PM CT).
- `config.yaml` there says **version "0.3.2"**.
- **Correction to the earlier draft:** the claim that "box source is only 0.2.2 plus a 0.3.0 patch" applies only to the 2026-10-14 export copy (`/workspace/htcx/htc-export/...`, version 0.2.2). The current 0.3.2 source *is* on the box and on GitHub.
- **UNVERIFIED:** whether the build running on the Pi includes the last three card-layout commits after `0c5dc15` (v0.3.2). They didn't bump the version number.

---

## 1. Overview

HTC is a kitchen-island task loop for one person, driven only by scans. **Cards are projects**: 4x6 labels from the D450. **Slips are tasks**: receipts from the ESC/POS printer. A barcode scanner is the only input in the kitchen, and HTC never assigns the next task, because scanning a card *is* the choice. **VERIFIED (DOCS.md, config.yaml)**

**The scan loop. VERIFIED (core.py `scan`, `_scan_card`, `_scan_slip`)**
- A task enters the **backlog**. Printing its card moves it to **todo**.
- **Scanning a card:**
  - If the card has no open slip, the next open task goes to `in_progress`, the project goes to `in_progress`, and a task slip prints.
  - If the card already has an open slip, that task is **put back** in the pot: the slip is voided, `put_backs` goes up by 1, and the task returns to `todo`.
  - If a different task is already out, a "HEADS UP / Already on the go" note slip prints and nothing changes. This is `mid_task: note`; `allow` permits it.
  - A one-step project (no tasks) automatically makes a task from its own title.
- **Scanning a slip** marks its task `done`. When the last task is done, the project goes to `ready_to_close` and a **retro slip** prints, with a QR code that opens `/retro/{id}`.
- **Submitting the retro** sets the project to `closed`.
- Scanning a closed card prints a "CLOSED CARD" note. Scanning a ready_to_close card reprints the retro slip.

**History. VERIFIED (memory + CHANGELOG)**
- 2026-10-05: model defined.
- 2026-10-13: renamed to HTC, with cards restyled as ATC flight-progress strips.
- The slug (`the_pass`), entity ids, event names, and API paths stayed the same.

## 2. Architecture

```
 ClickUp (Audit space: HTC list + audit lists) ─┐                       ┌─► D450 label printer, USB /dev/usb/lp0 (TSPL) ── project CARDS
                                                ├─ n8n add-on (bridge) ─┤
 Nextcloud Deck (board HimboTeam) ──────────────┘   webhooks/polling    │   HTC add-on (FastAPI + SQLite)
                                                                        │   HA Pi 192.168.1.92 :8787 (HTTP) :9101 (raw label jobs)
 Mac print dialog ─► CUPS add-on queue D450_Label ─► socket 127.0.0.1:9101 ┤
 Barcode scanner (keyboard wedge) ─► / or /scanner page ─► POST /api/scan  └─► ESC/POS receipt printer 192.168.1.87:9100 ── task SLIPS
 HA: notification intake ─► /config/bin/audit.py + /config/audit.db ─► events pass_notification_sorted / _acked ─► hourly digest slips
```

- **HA host:** HA OS 18.3 on rpi5-64, core-2026.10.1, supervisor-2026.10.3, beta channel. **VERIFIED (HA MCP, 2026-10-21, per Grok Bot)**
- **HTC add-on:** "HTC (Himbo Task Control)" 0.3.2, slug `df1896f6_the_pass`, entity `update.the_pass_update` = off, meaning no update is pending. **VERIFIED (HA MCP, 2026-10-21)**
- **Health and printers:** running, `/api/health` ok, receipt printer online, D450 printed a card reprint at 11:47 AM. **VERIFIED by Grok Bot's health check, 2026-10-21.** I could not check this myself, because the box can't reach the LAN.
- **n8n:** add-on 0.3.8 is installed. **VERIFIED (HA MCP via Grok Bot, 2026-10-21)**
  - Whether its workflows are active and succeeding is **UNVERIFIED**, because the n8n API returns 401.

## 3. Components

### 3.1 Add-on package

**VERIFIED (config.yaml, Dockerfile, 0.3.2)**
- **Basics:** arch aarch64/amd64, `ingress: true` with `ingress_port 8787`, `panel_title: HTC`, `panel_icon: mdi:airplane`, `boot: auto`.
- **Watchdog:** `http://[HOST]:[PORT:8787]/api/health`.
- **Ports:** `8787/tcp` (pages and HTTP API) and `9101/tcp` (raw label jobs).
- **Devices:** `/dev/usb/lp0` and `/dev/usb/lp1`, with `usb: true` and `/share` mapped read-write.
- **Default options:**

| option | default | meaning |
|---|---|---|
| receipt_printer | escpos | `escpos` or `png` (PNG only, no paper) |
| receipt_host / receipt_port | 192.168.1.87 / 9100 | |
| receipt_cut | partial | partial, full, or none |
| label_printer | tspl_usb | `tspl_usb`, `cups`, or `png` |
| label_device | /dev/usb/lp0 | |
| label_density / label_speed | 8 / 3 | lowered to avoid power-spike resets |
| label_gap_mm | 3 | |
| label_invert | false | |
| label_band_rows | 200 | BITMAP band height |
| label_thin | 0.5 | hatches solid black areas |
| label_raw_port | 9101 | 0 turns it off |
| cups_server | 172.30.32.1:631 | `cups_queue` is optional |
| base_url | http://192.168.1.92:8787 | used in the retro QR URLs |
| webhooks | [] | list of URLs |
| mid_task | note | `note` or `allow` |
| out_keep | 3000 | how many PNGs to keep in `/share/the-pass/out/` |

- **Token:** an optional `token` (env `PASS_TOKEN`) protects the write endpoints.
  - **UNVERIFIED:** whether the live add-on has a token set. Memory says it doesn't, so writes would be open on the LAN.
  - The n8n workflows include an `X-Pass-Token` header node.

### 3.2 Modules

**VERIFIED (source, 0.3.2)** `app/pass_app/`:

| Module | Lines | Role |
|---|---|---|
| `web.py` | 369 | FastAPI routes and pages |
| `core.py` | 600 | State machine and scan loop |
| `db.py` | 138 | SQLite at `/data/pass.db`, WAL, included in add-on backups |
| `events.py` | 100 | Event log and webhooks |
| `printers.py` | 664 | ESC/POS, TSPL USB, CUPS, PNG |
| `render.py` | 356 | Slip and legacy card images |
| `strip.py` | 156 | The v3 HTC strip card |
| `rawprint.py` | 165 | The :9101 listener |

`static/` holds `projector.html`, `scanner.html`, and `desk.html`. The PNGs of every printout are served at `/out/<file>`.

- **Not in the 0.3.2 source:** the evdev USB-scanner patch (`/workspace/pass/scanner/addon-0.3.0.patch`). **VERIFIED (grep, 2026-10-21)**
  - So the scanner input path is the keyboard wedge into the `/` or `/scanner` page, which then calls `POST /api/scan`.
  - **UNVERIFIED:** whether the patch was ever deployed some other way.

## 4. HTTP API

**Base URL:** `http://192.168.1.92:8787`. It works only on the home Wi-Fi/LAN.
- HA ingress paths (`/hassio/ingress/...`) **don't work** for these pages. **VERIFIED (Logan and Grok Bot, 2026-10-15)**
- From other add-ons, the address is `http://df1896f6-the-pass:8787`. **VERIFIED (n8n settings)**
- Routes are **VERIFIED in 0.3.2 source**. Their live behavior is **UNVERIFIED** except `/desk` and `/api/health`, which were checked live in October.
- Live OpenAPI docs are at `/docs`.

**Auth.** "W" in the table means the route needs the token *only if one is set*. Send it as the `X-Pass-Token` header, as `Authorization: Bearer`, or as `?token=`. Requests through HA ingress from 172.30.32.2 are exempt.

### Pages (no auth)

| Path | What |
|---|---|
| `/`, `/projector` | Projector view. Polls state and catches scanner keystrokes. |
| `/scanner` | Autofocused scan box |
| `/desk` | Capture a project and print or reprint a card per project. There is deliberately **no "reprint all"**, by Logan's rule. |
| `/retro`, `/retro/{pid}` GET/POST | Retro form, with prompts went_well, was_hard, and next_time |
| `/docs` | OpenAPI |
| `/out/{file}.png` | Saved printout images |

### Endpoints

| Method | Path | Auth | Body / notes |
|---|---|---|---|
| POST | `/api/scan` (and `/scan`) | – | `{"code":"C7VX9QC"}`. Accepts card codes, slip codes, retro URLs, or `?code=` URLs. Returns `{ok, action, message, code, project?, task?, slip_code?, printouts?, open_url?}`. The `action` is one of `started`, `put_back`, `mid_task_note`, `closed_card`, `retro_reprint`, a done or ready action, or unknown. |
| GET | `/api/state` | – | Everything the projector shows. See §5.3. |
| GET | `/api/health` | – | `{"ok":true,"receipt":"escpos","label":"tspl_usb","mid_task":"note","base_url":"…"}` |
| GET | `/api/projects?status=` | – | Projects, each with `tasks[]` |
| POST | `/api/projects` | W | `{title, notes?, due?, tasks?: [str or {title, first_step?, source?, external_id?}], source?, external_id?, print_card?: bool}`. Returns 201. |
| GET | `/api/projects/{pid}` | – | Project view |
| PATCH | `/api/projects/{pid}` | W | `{title?, notes?, due?, status?, via?}`. Status can be backlog, todo, in_progress, ready_to_close, or closed, or the aliases new, active, done, or archived. Emits `project.status_changed` with `via`. (0.3.1) |
| DELETE | `/api/projects/{pid}` | W | Removes the project and its tasks, slips, and retro, and emits `project.deleted`. (0.3.1) |
| POST | `/api/projects/{pid}/tasks` | W | TaskIn |
| POST | `/api/projects/{pid}/print-card` | W | Prints the card. The response includes `png`. |
| POST | `/api/projects/{pid}/retro` | W | `{went_well, was_hard, next_time, notes}`. Sets the project to closed. |
| GET | `/api/tasks?status=` | – | |
| POST | `/api/tasks` | W | Capture: `{title, project_id?, first_step?, notes?, source?, external_id?}` |
| GET / PATCH | `/api/tasks/{tid}` | –/W | Patch takes `{title?, first_step?, position?}` |
| POST | `/api/print/reminder` | W | `{title, body?, when?, checkoff?: bool, source?}` |
| POST | `/api/print/notification` | W | `{title, body?, checkoff?, source?}` |
| GET | `/api/printers` | – | Reachability, USB id/name, IEEE-1284 id, last sends, and :9101 listener stats |
| POST | `/api/printers/test` | W | `{"device":"receipt"\|"label"}`. **This prints paper.** |
| POST | `/api/printers/label-diagnostic` | W | `{variant: text\|bitmap\|card\|solid\|query, density?, speed?, band_rows?, thin?, rows?, invert?}` |
| GET | `/api/printouts?limit=30` | – | Recent printouts with device, kind, path, and ref |
| GET/POST | `/api/webhooks` | W | `{url, events:"*", secret?}` |
| DELETE | `/api/webhooks/{wid}` | W | |
| POST | `/api/webhooks/{wid}/test` | W | |
| GET | `/api/webhooks/deliveries?limit=50` | W | |
| GET | `/api/events?since_id=0&limit=100` | – | Pollable feed: `[{id, event, at, data}]` |

**Raw label port 9101/TCP. VERIFIED (source and CHANGELOG 0.2.2)**
- One TCP connection is one job, either CUPS raster (RaS2/RaS3) or a PNG/JPEG image.
- Jobs print through the normal label path, so HTC stays the only writer to `/dev/usb/lp0`.
- Only private or loopback clients are accepted.
- Example: `nc 192.168.1.92 9101 < label.png`.

## 5. Data model

### 5.1 SQLite `/data/pass.db`

**VERIFIED (db.py 0.3.2)**

- **projects:** `id, code UNIQUE ("C"+6), title, notes, status (backlog|todo|in_progress|ready_to_close|closed), source, external_id, created_at, updated_at, card_printed_at, started_at, ready_at, closed_at, due` (`due` was added in 0.3.0)
- **tasks:** `id, project_id, title, first_step, position, status (backlog|todo|in_progress|done), source, external_id, put_backs, created_at, updated_at, started_at, done_at`
- **slips:** `id, code UNIQUE ("S"+6), kind (task|retro|reminder|notification|void_notice|note), project_id, task_id, status (open|done|void|info), title, body, created_at, resolved_at`
- **retros:** `project_id, went_well, was_hard, next_time, notes`
- **Event and delivery tables:** `webhooks`, `events`, `deliveries`
- **printouts:** `device, kind, path, ref`
- **scans:** `code, action, message`

**Codes.** The alphabet is `23456789ABCDEFGHJKMNPQRSTVWXYZ`, which leaves out characters that are easy to confuse.

| Code | Meaning |
|---|---|
| `C` + 6 | Card |
| `S` + 6 | Slip |
| `RETRO:<pid>` | Retro URL |
| `N` + code | Notification ack. This comes from `/config/bin/audit.py` and is handled in HA, not by the add-on. **VERIFIED (export digest source), UNVERIFIED live** |

**Timestamps** are ISO 8601 in local time, with an offset.

**Live data.** One open project, "Uploading videos" (P1, code C7VX9QC, ready_to_close). **UNVERIFIED** (last seen by Grok Bot 2026-10-15, restated 2026-10-21).

### 5.2 Event types and webhooks

**VERIFIED (events.py)**

- **Event list:**
  - project.created, project.updated, project.status_changed, project.card_printed, project.ready_to_close, project.closed, project.deleted
  - retro.recorded
  - task.created, task.updated, task.status_changed, task.started, task.done, task.put_back
  - slip.printed, slip.voided
  - reminder.printed, reminder.acknowledged, notification.printed
  - scan.received
  - webhook.test
- **Envelope:** `{"id":12,"event":"task.done","at":"2026-10-05T20:31:00-05:00","data":{...}}`.
  - Headers are `X-Pass-Event` and, when a secret is set, `X-Pass-Signature: sha256=<HMAC>`.
  - Delivery is attempted 3 times, and the results are logged in `deliveries`.
- **Filters:** `*`, exact names, or `prefix.*`, comma-separated.
- **Webhook 1** posts to n8n at `http://a0d7b954-n8n:5678/webhook/pass-events`. **VERIFIED (memory 2026-10-07 and h2d.json path)**
  - A second n8n webhook path is `htc-clickup`. **VERIFIED (h2c.json)**
  - Whether it's registered live is **UNVERIFIED**.

### 5.3 `GET /api/state` shape

**VERIFIED (core.py `state()`)**

```json
{ "now": {"code","project_id","task_id","created_at","task_title","project_title","card_code",
          "first_step","step","steps","started_at","after"} | null,
  "also_active": [...],
  "in_progress": [project+{open_count,task_count,next_open}], "todo": [...], "backlog": [...],
  "ready_to_close": [...], "done": [last 10 tasks {id,title,done_at,project_title}],
  "closed": [last 6 {id,title,closed_at}], "last_scan": {code,action,message,created_at} | null,
  "server_time": "ISO" }
```

## 6. Home Assistant side

**Entities and automations. VERIFIED (HA MCP search, 2026-10-21)**
- `update.the_pass_update`
- `automation.the_pass_inbox_webhook_siri_share_sheet_email`
- `automation.the_pass_inbox_assist_voice`
- `automation.the_pass_inbox_say_so_if_a_note_didn_t_go_through`
- `automation.himbodex_worksheet_submit_save_marks` (mentions the add-on in its config)
- The search was partial: 78 YAML automations and 65+ YAML scripts couldn't be scanned through the connector. That means the digest, print, and ack automations weren't confirmed live.

**HA → HTC rest_commands.** `pass_reminder` and `pass_notification` call `/api/print/*` at `local-the-pass:8787`. **VERIFIED in DOCS.md as a template.** Whether they're installed is **UNVERIFIED**.

**Notification digest. VERIFIED in the export source (`/workspace/pass/digest/`); live versions UNVERIFIED**
- **`pass_notification_sorted`:** fired once per classified notification. Fields: `audit_id, stage, section, section_name, print_now, kind, by, sender, app, title, person, known`.
- **`pass_notification_acked`:** fired when an N-code is scanned. Fields: `code, slip, scope, audit_ids, label, first, printed_at`.
- **`/config/audit.db`:** written by `/config/bin/audit.py`, which only accepts SELECT/WITH queries. `script.audit_view` is the viewer. Tables:
  - `raw`
  - `items`
  - `decisions`
  - `grok_calls`
  - `prints`
  - `events`
  - `acks`
- **Digest sections:** From people, Has a date, Money and accounts, Counts only, Everything else.
- **Printing:** the digest prints hourly and skips empty hours. DMs print right away. **UNVERIFIED (memory, 2026-10-07/10)**
- **Feeds:** Pixel Fold and razr companion apps. The razr has been silent since 10/15–16. The iPhone ANCS ESP bridges are unavailable and still a work in progress. **VERIFIED via Grok Bot health checks through 2026-10-21**

**MQTT.** Mosquitto 7.1.2 is installed, but it was in an error state around 10/16, and EMQX is running. **UNVERIFIED today.** HTC itself does **not** publish to MQTT. **VERIFIED (no MQTT code in source)**

## 7. Sync flows (n8n; HTC is the hub, with one link per app)

The workflow JSON is **VERIFIED** (`/workspace/pass/n8n/sync2/*.json`, `n8n/README.md`). Logan and Grok Bot built and verified these flows on 10/14. Whether they're running now is **UNVERIFIED**: the n8n API returns 401, and the logs show undated 502s and "Offer expired" task-runner errors.

### HTC: ClickUp → HTC (`c2h.json`, every 3 min)

- **Source:** the ClickUp Audit space, HTC list. Tasks are matched on the custom field "HTC ID". The Notifications list is skipped.
- **New tasks:** a task in the HTC list without an HTC ID becomes an HTC project with `source: clickup` and no print. The HTC ID is then written back to ClickUp.
- **Audit lists:** "Needs my call" creates an HTC project plus a printed strip card, capped at `max_prints` = 5 per run.
- **Status mapping:**

| ClickUp status | HTC status |
|---|---|
| Found | backlog |
| Keep | in_progress |
| Done | closed (via `PATCH /api/projects/{id}`) |
| Cancel | closed (`cancel_maps_to = done`) |

### HTC: HTC → ClickUp (`h2c.json`)

- **Trigger:** the n8n webhook `htc-clickup`, on project and task created events and on status_changed.
- **New items:** HTC-born items become tasks in the HTC list with HTC ID `P<id>` or `T<id>`.
- **Status mapping:**

| HTC status | ClickUp status |
|---|---|
| backlog | Found |
| in_progress | Keep |
| ready_to_close, closed, done | Done |
| todo | (no change) |

- **Loop guard:** the update is skipped if ClickUp already has that status or ClickUp changed after the event. The newest change wins.

### Deck → HTC ("The Pass: Deck -> The Pass", `d2h.json`, every minute)

- **Source:** Deck board 2 "HimboTeam", feed stacks `Backlog, To Do, Doing`.
- **Card mapping:** each card becomes an HTC project with `source: nextcloud-deck` and `external_id "<board>:<card>"`, without duplicates.
  - Unticked `- [ ]` lines become tasks.
  - With no checklist, the card becomes a one-step project.
- **Notes:** each project's notes start with `deck_stack:`, `deck_labels:`, `deck_card:`, and `deck_due:` lines.
- **Status:** the workflow also sets HTC status from the card's stack.
- **Skipped cards:** cards labeled "To review" are skipped. **UNVERIFIED (memory)**

### HTC → Deck ("The Pass: progress -> Deck", `h2d.json`)

- **Trigger:** the webhook `pass-events`, on `project.status_changed`.
- **Moves:** `status_to_stack` = `todo=To Do, in_progress=Doing, ready_to_close=Done`.

### Inbox curator ("The Pass: inbox + curator")

- **Inputs:** Siri "pass note", the share sheet, email, HA voice, Alexa to-do, and /desk.
- **Processing:** text matching plus Grok AI tidying, landing cards in Deck Backlog with the label "To review".
- **Status:** **UNVERIFIED (memory, 2026-10-07)**

## 8. Printing

**Receipt printer (slips).** ESC/POS at 192.168.1.87:9100. Each slip is a 576-dot-wide raster image with a partial cut, retried 3 times if the printer is busy. **VERIFIED (source); online per health check 2026-10-21**

**Label printer (cards).**
- **Hardware:** QIN "LabelPrinter" D450, USB `2e3c:5756`, on `/dev/usb/lp0`. It replaced a Polono PL80E on 2026-10-06. **VERIFIED (memory; last reprint OK 2026-10-21 11:47 AM per Grok Bot)**
- **Job format:** direct TSPL with SIZE, GAP 3 mm, DIRECTION, REFERENCE, SET TEAR, SPEED, DENSITY, and CLS, followed by 200-row `BITMAP` bands (all-white bands are skipped) and `PRINT 1,1`.
- **Reset protection:** rows that are more than 50% black get hatched. After each job, the USB node is watched for 5 seconds so a printer reset is reported as a failure. **VERIFIED (source and CHANGELOG)**
- **Fallback:** `label_printer: cups`.
- **No HA sensor:** the D450 doesn't have one.

**From a Mac.** The CUPS add-on queue **`D450_Label`** (4x6 at 203 dpi, with the pass-through PPD `cups/D450_Label.ppd`) sends to `socket://127.0.0.1:9101`.
- It's shared over Bonjour and added on the Mac as `QIN_D450_Label`.
- **VERIFIED:** the queue name and PPD are in the repo DOCS and the PPD file, and memory from 2026-10-10 confirms it.
- **Security issue:** the CUPS add-on still used its default admin login as of 2026-10-10. **UNVERIFIED today.**

**Printout archive.** Every printout is also saved as a PNG in `/share/the-pass/out/`, and the newest 3000 are kept.

## 9. Card spec: v3 half-fold

**Approved. Document it, don't change it.**

**VERIFIED (strip.py at 3e2af0b and CHANGELOG 0.3.2).** **UNVERIFIED:** whether the Pi runs exactly 3e2af0b. Reference renders are in `/workspace/pass/htc/htc-halffold-v3-print.png` and `-preview.png`.

**Canvas.** 6x4 in landscape, **1218 x 812 px at 203 dpi**, 1-bit.

**Strip (rows 10 to about 256, `TOP` = 264).**
- **Row 1:** small cells for TYPE/STACK (`kind/stack initial`), TASKS (`done/total`), and DUE (`due` or `--`).
- **Row 2:** the callsign. This is the `short` field if set, otherwise the first 1–2 words of the title in uppercase. It shrinks to fit and is never cut mid-word.
- **Row 3:** small cells, plus an outlined (not solid) "HTC" mark.
- **QR block:** a 190 px QR code with the C-code printed under it in monospace.
- **Step cells:** up to 4 numbered step cells (`01`…), each with a diagonal when done and est/actual values. "+N" shows when there are more steps.
- **OTHER:** a column on the right.

**Fold.** A dashed fold line sits at exactly **y = 406** (H/2). The full title prints on the line(s) just above the fold, and "FOLD HERE ✂ STRIP ABOVE" prints at the right just below it.

**Below the fold.** The full step list, as `mark NN name` with optional `est`, and on the right a NOTES column.

**Rules.**
- No solid black blocks, because of the thermal power spikes.
- Logan's design rule: drop descriptive labels and keep data and functional text.
- **Conflict to note:** commit `0c5dc15` removed field labels, but commit `8a86ddf` restored the 0.3.1 strip, which still draws tiny TYPE/STACK, TASKS, and DUE captions. Logan approved the printed v3. Ask before touching it.

**Optional, not built.** A short-title field for projects. `strip_card` already accepts `short`/`callsign` from the project row, but there is no DB column or API field for it. **VERIFIED (source)**

## 10. Deploy

1. **Repo.** Edit `/workspace/pass/addon-repo/the-pass`, bump `version` in `config.yaml`, update `CHANGELOG.md`, and push to `github.com/thathimbo/the-pass-addons`. **VERIFIED (repo layout)**
2. **Get it onto the Pi.** The box **can't reach the LAN**, so deploys run from the **studio Mac** over SSH to `root@192.168.1.92` (the Advanced SSH add-on) with the Mac's HA key. **VERIFIED (memory, 2026-10-07)** The exact command sequence is **UNVERIFIED**. One of two routes:
   - Copy the add-on into the Pi's local add-ons and rebuild.
   - Update through the add-on store from GitHub.
3. **Restart and check.**
   - Run `curl http://192.168.1.92:8787/api/health` and `/api/printers`.
   - Load `/desk`.
   - Test prints use paper, so only run them with Logan's OK.
4. **n8n workflows.** They're built from `n8n/sync2/build.py` and deployed with the `*_body.sh` and `deploy_*.sh` helpers. Those need the n8n API key, which currently returns 401. **UNVERIFIED as runnable**

## 11. Interfaces that exist today


| Interface | What it gives you | Status |
|---|---|---|
| `GET /api/state` | Full live view: current task, stacks, recent done/closed items, last scan. This is what `/projector` polls. | VERIFIED in source |
| `GET /api/events?since_id=` | Incremental event feed, good for polling | VERIFIED in source |
| `POST /api/webhooks` | Push events to any HTTP listener on the LAN, filterable, with optional HMAC | VERIFIED in source |
| `POST /api/scan` | Perform a scan action, just like the barcode scanner | VERIFIED in source |
| `/out/*.png` + `GET /api/printouts` | Images of every printed card and slip | VERIFIED in source |
| `/docs` | Live OpenAPI for the deployed build | UNVERIFIED live |
| HA events `pass_notification_sorted` / `pass_notification_acked` (HA websocket `subscribe_events` or REST) | Notification digest stream. Separate from the add-on's task events, which are **not** fired on the HA bus. | VERIFIED in source, UNVERIFIED live |
| MQTT | **None from HTC.** | VERIFIED (source) |

## 12. Known issues and gaps

| Item | Status |
|---|---|
| n8n API returns 401, so run history can't be checked | VERIFIED (about 10/15–21) |
| 502s and "Offer expired" task-runner errors in the n8n logs (undated); "ClickUp list failed" errors; DNS timeouts to Nextcloud | VERIFIED in logs, dates unknown |
| On hold: the urgent-print automation is broken, the watchdog isn't running, and the digest re-scans the same 12 items | UNVERIFIED (handoff) |
| The ClickUp "Audit totals" chart shows more than 1000 tasks vs 779 expected | UNVERIFIED |
| Whether the Pi build includes the 3 post-0.3.2 card commits | UNVERIFIED |
| Whether an API token is set | UNVERIFIED |
| Whether the evdev scanner patch is deployed | UNVERIFIED (not in source) |
| The live HA digest, ack, and print automations are YAML and couldn't be scanned through the connector | UNVERIFIED |
| The razr feed is stale and the iPhone ANCS bridges are down | VERIFIED (health checks) |
| CUPS default admin login | UNVERIFIED today, flagged 10/10 |
