# Deploying HTC 0.4.0

Each step changes something live. Do them in order; each is independently reversible.

## 1. Back up Home Assistant
Settings → System → Backups → Create backup (include the HTC add-on). This also keeps `/data/pass.db`.

## 2. Push to the add-on repository
Push this repo to the **same** GitHub repo, `thathimbo/the-pass-addons`. A different repo URL makes HA
treat it as a different add-on and the existing `pass.db` is stranded.
```bash
cd ~/projects/htc && git remote add origin https://github.com/thathimbo/the-pass-addons.git
```
```bash
git push --force-with-lease origin HEAD:main
```
(Check first what is on `main` there; this repo replaces its layout.)

## 3. Update the add-on
Settings → Add-ons → HTC → Check for updates → Update to 0.4.0. Then in its Configuration:
- `estimate_agent`: your AI Task entity (e.g. `ai_task.openai_ai_task`) or conversation agent id.
  Empty = every step gets `estimate_default_min`.
- `scanner_device`: leave `auto` for now (step 6).
- Consider setting `token`, now that the desk device writes. If you do, put the same value in the
  desk's `htc_token` secret and any n8n flows that write.
Check: `http://192.168.1.92:8787/api/health` shows `"version": "0.4.0"` and an `estimates` block.

## 4. Home Assistant package
- Copy `ha/packages/htc.yaml` and the updated `notification_intake.yaml` into `/config/packages/`.
- If `focus.yaml` / `timer.focus_pomodoro` still exist, remove them (nothing else uses them).
- Check configuration, restart.
- Register the webhook in HTC (once):
```bash
curl -X POST http://192.168.1.92:8787/api/webhooks -H 'Content-Type: application/json' -d '{"url":"http://192.168.1.92:8123/api/webhook/htc-focus-9f4c2e7a1b","events":"focus.*"}'
```
- n8n: make sure the HTC webhooks used by "progress → Deck" and "HTC → ClickUp" filter
  `project.*,task.*` (so `focus.*` traffic stays out). `GET /api/webhooks` lists them.

## 5. Flash the desk
In the HA **ESPHome Device Builder**: new device → paste `firmware/desk/htc-desk.yaml`; add
`htc_token` to the builder's secrets (`""` if no token). For the first flash only, uncomment
`use_address: stoplight.local` (the board still answers as the Stoplight) and install wirelessly;
then comment it out again. If the board runs Clocky instead, the first flash is over USB.

Hardware checklist after flashing:
- [ ] Touch hits the right buttons (else copy the Stoplight's calibration/mirror values).
- [ ] Idle: ambient face; tapping cycles Dashboard/Minimal/Flip; HA "Palette" select recolours.
- [ ] Scan a card: desk shows the step and "scan the slip to start".
- [ ] Scan the slip: green lamp, countdown; top button short press pauses (lamps off), again resumes.
- [ ] Last 20%: yellow lamp. At zero: chime, red pulsing, rating screen.
- [ ] Green prints the next slip; Yellow returns to the clock; Red → +5 restarts, Put it back voids.
- [ ] Hold top button 2 s while running: timer cancelled, slip still open.
- [ ] Stop the add-on: within 15 s "HTC OFFLINE" and the manual timer works.
- [ ] Night: when `binary_sensor.logan_asleep` turns on, screen dims and lamps go off.

## 6. Scanner
Plug the dongle into the HA box, restart the add-on, open `/api/health` → `scanner`. If not picked,
set `scanner_device: usb:VVVV:PPPP` from its `seen` line. For the island computer or the Mac, see
`tools/scanner/README.md`.

## Wall displays and TRMNL
- Island touch display: open `http://192.168.1.92:8787/glance` in kiosk mode.
- Any display or script: `GET http://192.168.1.92:8787/api/glance` (read-only JSON, no token).
  Useful keys: `status`, `headline`, `subline`, `time_left`, `counts`, `board`.
- TRMNL: a Private Plugin in polling mode fetches from TRMNL's cloud, so it needs a URL reachable
  from the internet (or a self-hosted TRMNL server on the LAN). Point it at `/api/glance` and use
  `{{ headline }}`, `{{ status }}`, `{{ time_left }}` in the markup.
