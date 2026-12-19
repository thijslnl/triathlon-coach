# Strength app (Kracht-app)

Back to the [README](../README.md).

Since 27-11-2026 strength and core training is logged in a separate, light web
app for the phone: `kracht_app/` (FastAPI + one static page, no build step), in
its own container `kracht`. The Kracht tab in Streamlit is gone: there, every
tap reloaded the whole app (~3.3 s). Here the start screen takes ~20 ms and a
set ~35 ms, and a set shows up on the screen straight away.

- **Same data.** The app uses `tricoach.strength` and `tricoach.coretraining` on
  `data/training.db`, with the automatic backup before every write. The MCP
  (`get_strength_sessions`) and the coach export keep reading it as before.
- **In the gym.** One tap per set (values are ready: today's previous set,
  otherwise the same round of last time), left/right switches by itself, session
  timer and rest timer (adjustable target, vibrates on Android), the screen stays
  on during a session, no zoom on double tap. Without a connection, sets go into
  a queue that sends itself later (`client_id` prevents duplicates).
- **Also in the app:** core & mobility (ticking off, short day, 14-day schedule,
  calendar, managing the exercises and the weekly counter), strength history
  (with editing), progress per exercise, managing templates/exercises/bars, the
  strength phase and the coach export (ZIP). With that, both the Kracht and the
  Core tab in Streamlit are gone.
- **What stays in Streamlit:** strength time per week as "Kracht" in the chart
  *Weekvolume per sport* (completed sessions, `store.weekly_strength_hours`).

Starting:

```bash
docker compose -f docker-compose.kracht.yml up -d --build
```

The button in the coach app's sidebar uses `links.kracht_app` in `config.yaml`.

After a code change: `docker restart kracht` (no hot reload). If you change
`app.js`/`app.css`, also raise `?v=` in `index.html` and `CACHE` in `sw.js`,
otherwise the phone keeps the old version.

Tests: `tests/test_kracht_app.py` (API flow, idempotency, core, management).
