# Known issues / not verified

- **Firmware is compiled, not yet run on the board.** Touch calibration and mirror values are the
  Stoplight's placeholders; copy the values that worked on the device. Battery divider (x2) unconfirmed.
- A card scan whose step has no estimate yet waits up to 5 s for HA's AI; during that wait other
  requests (desk polls) are held. Normally estimates are made when steps are created, so this is rare.
- The desk's HTTP requests block its loop (ESPHome behaviour); timeout is 1.5 s and polling backs off
  to 10 s while HTC is unreachable, so the manual timer stays usable.
- `/api/desk` text is folded to ASCII for the display fonts (accents dropped).
- Only one timer runs at a time; with `mid_task: allow`, a second slip's scan answers `timer_busy`.
- Clocky's analog face was not ported (palette-dependent hands); Minimal is a digital face instead.
