# Thresholds and zones per sport

Back to the [README](../README.md).

Each sport has its **own threshold**; they are not interchangeable. Everything is
decided in [tricoach/sportzones.py](../tricoach/sportzones.py), so that import,
recalculation, UI and coach prompt never diverge.

| Sport | Primary measure | Zones |
|---|---|---|
| Running | heart rate — **run LTHR** | %LTHR (Z1–Z5) |
| Cycling | **power — FTP** once known | %FTP, Coggan (P1–P6) |
| Cycling without FTP or without power data | heart rate — **bike LTHR** | %LTHR, reported as an *interim solution* |
| Swimming | — | **no zone judgement** (distance, pace/100 m, stroke rate, SWOLF; CSS as a separate reference) |

The bike LTHR is 8 bpm below the run LTHR by default (5–10 is usual) and can be
overridden on the settings page. Maximum heart rate remains a separate profile
field: %max is only a fallback, %threshold leads.

If you change a threshold on the settings tab, the zone times of ALL sessions are
recalculated (each session against the threshold of its own sport) and the change
is recorded in `memory/lthr_geschiedenis.md` and the changelog of
`memory/doelen.md`. You can also recalculate by hand:

```bash
.venv/bin/python -m tricoach.migrate_sportzones --dry-run  # show
.venv/bin/python -m tricoach.migrate_sportzones            # apply
```

**Determining FTP.** If you ride a ramp test on a smart trainer (indoor, power rising in
blocks), the 🔍 Sessie tab recognises it and proposes an FTP: 75% of your best
minute. For a 20-minute field test it is 95% of that power. The proposal is never
saved automatically: you confirm it with one click, after which the power zones of
all rides are recalculated and the result (date + method) is recorded in
`memory/inzichten.md`.

> 🩺 **A dip in the Garmin threshold after a brick is an artefact.** If you do a
> brick (bike, then run), your running heart rates are higher at the same pace
> because your legs are pre-fatigued. Garmin reads that as a lower lactate threshold
> and temporarily lowers its estimate. Do not adopt that dip: only a shift that
> returns over several **separate** run sessions is a real signal. The coach prompts
> know this and draw no conclusion from it.
