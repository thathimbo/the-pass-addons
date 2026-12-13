# Changelog

## 0.4.7
- Scanning the card of a finished project closes it. Nothing prints at the end; the retro is optional.
- Old retro slips scanned on a finished project also close it.

## 0.4.6
- CUPS printing can be set from the always-visible Label printer device field: QUEUE@HOST:PORT (e.g. _D450_2@192.168.1.27:631). The separate CUPS fields still work and take priority.

## 0.4.5
- Printer settings descriptions rewritten for a CUPS printer shared from another computer (the D450 on the Mac); notes where the hidden CUPS queue field is.

## 0.4.4
- New `GET /api/glance`: read-only summary for wall displays, TRMNL and HA REST sensors (status, headline, time left, board columns and counts).
- New `/glance` page: big read-only view for a touch display, with a link to the board.
- Calmer buttons: the bright yellow buttons are now slate.

## 0.4.3
- Board: no redraw unless something changed, the timer strip keeps its height, and taps right after
  a redraw or during a move are ignored (a second project was moved by a shifted button).
- AI step breakdown waits up to 120 s (was 20 s) and retries once; slow local models gave no steps.

## 0.4.2
- **Board** (`/board`, and what HA's **HTC** sidebar item opens): Backlog / To do / In progress /
  Ready to close, with big buttons. "Check out" moves a project to To do and prints its card.
- Moving a project from Backlog to To do (board, API, n8n) prints its card, once.
- Scanning the card prints the next slip **and starts its timer**. Scanning the slip ends it and
  brings up the rating buttons; green prints the next slip and starts that timer.

## 0.4.1
- **AI writes the steps.** A project created with only a title (desk page, API, n8n) gets 3-8 concrete
  steps with minutes from the same `estimate_agent`. AI off or failing: the card itself is the one step.

## 0.4.0
- **Time estimates.** Every step gets `estimate_min`, printed on its slip as `~N MIN`. Set it yourself
  (API, desk page, `Step ~20` when capturing), or let Home Assistant's AI estimate it: option
  `estimate_agent` = an AI Task entity, `ai_task`, or an Assist conversation agent id. Fallback
  `estimate_default_min` (25). Needs `homeassistant_api` (added).
- **Timer loop.** Scan a slip = its timer starts. Scan it again or let it run out = rate it:
  green (done, this card's next step prints), yellow (done), red (+N min or put it back).
  `GET /api/desk`, `POST /api/focus` (pause/resume/toggle/extend/finish/cancel),
  `POST /api/focus/rate`, `GET /api/sessions`. New `focus.*` and `task.estimated` events.
- **Scanner.** Built-in reader for a USB/wireless-dongle scanner (`scanner_device`, `scanner_grab`),
  including serial mode (`serial:auto`, `uart` access). Same code twice within 2 s is ignored.
- Webhooks and printing now happen only after a change is saved (no events for rolled-back work).
- Projector shows the live timer; desk page edits estimates and lists recent timers.

## 0.3.2
- Card is an exact half fold: the strip (title, stack, tasks, due, QR + code, steps) fills the top half; the fold line sits at exactly half the card height; only notes print below the fold.
- Removed the old back-panel heading from the card.

## 0.3.1
- `PATCH /api/projects/{id}` takes `status` (backlog, todo, in_progress, ready_to_close, closed, or new/active/done/archived) and `via`; emits `project.status_changed` with `via`.
- `DELETE /api/projects/{id}` removes a project with its tasks, slips and retro.

## 0.3.0
- Renamed to **HTC (Himbo Task Control)** in the add-on name, sidebar, page titles and printouts.
  The slug (`the_pass`), entity ids, event names and API paths are unchanged.
- Cards are now the HTC flight-progress strip: 6x4 landscape, strip on top (callsign, stack,
  task count, due, QR, first four steps), fold line, full step list + notes on the tab.
- Projects have an optional `due` (POST/PATCH /api/projects); print-card passes due, stack and steps.

## 0.2.2
- New: raw label listener on port 9101 (`label_raw_port`, 0 = off). Each TCP connection is one
  job: CUPS raster (RaS2/RaS3) or a PNG/JPEG image. Every page prints through the normal label
  path (same fit, threshold, heater guard and banding as cards), so The Pass stays the only
  writer to /dev/usb/lp0. Only private/loopback clients are accepted.
- This lets a CUPS queue (e.g. the CUPS add-on, shared over Bonjour/AirPrint) print 4x6 labels
  from a Mac: the queue uses a pass-through PPD and `socket://127.0.0.1:9101`.
- GET /api/printers shows the listener (port, job count, last job).

## 0.2.1
- Fix: the PL80E reset mid-card (judder + beep; USB dropped 1-2 s after each job). The card
  began with a full-width solid black header (83 rows at 96% black) printed at density 10 /
  speed 5. That is a peak-current spike that browns out cheap label printers.
  - The card header is now black text over a rule. No solid bar.
  - Rows over 50% black get their solid interiors hatched (`label_thin`, default 0.5).
  - The bitmap is sent as 200-row BITMAP bands; all-white bands are skipped (`label_band_rows`).
  - New installs default to density 8 and speed 3. Existing installs keep their saved values.
  - Each job starts with a resync CRLF and leaves 2 blank rows at the bottom edge.
- After every USB label job, the device node is watched for 5 s. If the printer drops off USB,
  the print is reported as FAILED ("printer reset") instead of "wrote N bytes".
- New: POST /api/printers/label-diagnostic. Variants: text (no bitmap), bitmap (200x200),
  card (with density/speed/band/thin overrides), solid (power stress), query (status/model,
  prints nothing).
- GET /api/printers now shows the label printer's USB id/name, its IEEE-1284 id, and the job settings.

## 0.2.0
- First Home Assistant add-on packaging (aarch64 + amd64, ingress + port 8787).
- Polono PL80E label printer: direct TSPL BITMAP over USB (/dev/usb/lp0). CUPS fallback.
- ESC/POS network receipt printer: raster slips with retries and cut.
- Printer status + test print endpoints.
