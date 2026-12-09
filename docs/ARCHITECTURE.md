# HTC architecture

```
 ClickUp / Deck --n8n--> HTC add-on (HA box, :8787) <--- scanner (HA box / Linux / Mac)
                          |  SQLite /data/pass.db
                          |-- receipt printer (slips, ESC/POS)   label printer (cards, QIN D450)
                          |-- Home Assistant AI (estimates, via Supervisor proxy)
                          |-- webhooks: focus.* -> HA (ha/packages/htc.yaml)
                          |             project.*,task.* -> n8n
                          `-- GET /api/desk every 2 s <- HTC Desk (ESP32 4" + lamps + button)
```

## The loop
1. A step is created -> HTC asks HA's AI for minutes (background) -> `estimate_min`.
2. Scan a card -> its next step's slip prints with `~N MIN`. Desk: "scan the slip to start".
3. Scan the slip -> timer starts. Lamp green, yellow for the last 20%.
4. Timer runs out (chime) or slip scanned again / Done on screen -> rating screen, red lamp pulses.
   Green = done + next slip prints; Yellow = done; Red = +5/+10/+15 or put it back.
5. Top button: short = pause/resume, hold 2 s = cancel (slip stays open).
Only HTC decides state; the desk only displays it and posts button presses. If HTC is unreachable
for 15 s the desk falls back to the old manual Stoplight timer and shows "HTC OFFLINE".

## Events
project.created/status_changed/ready_to_close/closed/deleted, task.created/started/done/put_back/
estimated/status_changed, slip.printed/voided, scan.received, focus.started/paused/resumed/extended/
ended/rated/cancelled, reminder.acknowledged, notification.printed, webhook.test.
Delivered only after the database change commits.
