# Using the app

Back to the [README](../README.md).

## Usage

1. **Upload** — export an activity from Garmin Connect ("Export Original"),
   choose the zip in the sidebar, optionally type a **note** (e.g. "felt tired",
   "meant as interval training") and click **Uploaden en analyseren** (upload
   and analyse). Only then is it read, stored and analysed. Uploading twice is
   safe (deduplication on the start time from the FIT file). For bike and run
   sessions with GPS, the wind during the session is fetched automatically
   (Open-Meteo, free) as objective context for the feedback; sessions without
   GPS (swimming) simply continue without wind.
2. **Overzicht / Trends / sport tabs** (overview) — weekly volume, time in zones
   and the most important chart: pace at the same heart rate (Z2) over time.
   Each sport is read against its own threshold, see
   [zones](zones.md).
3. **Garmin sync** (sidebar) — one click fetches the daily wellness data
   (resting heart rate, HRV, sleep, body battery, stress, VO2 max, training
   readiness) and new activities as original FIT files. Activities go through
   exactly the same import pipeline as a manual upload (archive, training log,
   feedback) and are deduplicated twice: on Garmin activity ID before
   downloading and on the start time key in the pipeline. Sessions you uploaded
   by hand or deleted therefore never come back as duplicates or unnoticed.
   Optionally the app syncs automatically when it opens (settings tab). The
   **🌙 Herstel** (recovery) tab shows the trends (the 7-day average is what
   counts) and how they relate to your training load; the coach feedback gets
   the recent recovery data as context, not as a judgement.
4. **Coaching** (advice, trend analysis, planning, questions about your data) goes
   through the MCP server in Claude, not through the app.
5. **Heatmap** — for fun: every GPS track you ever cycled, ran or swam in open
   water on one dark map (CartoDB Dark Matter), brighter where you passed more
   often. Filter by sport and period, with a **privacy zone** around your home
   address that is on by default. See [the heatmap](heatmap.md), in
   particular why density is counted over distance and not over time.
6. **Instellingen** (settings) — race details (name, date), the **thresholds per
   sport** (run LTHR, FTP and bike LTHR) and the Claude model. At the bottom is
   the usage: calls, tokens and estimated Anthropic costs (parsed from
   memory/llm_log.md). Note: saving rewrites config.yaml.

## Project structure

```
app.py                  Streamlit dashboard (UI)
config.yaml             thresholds per sport, races, LLM model, paths (not in git)
config.example.yaml     example without personal data (in git)
tricoach/
  fit_parser.py         zip/FIT -> parsed activities (fitdecode, incl. GPS)
  sportzones.py         thresholds and zones PER SPORT (the single decision point)
  zones.py              time in heart rate zones based on %LTHR
  ramptest.py           recognise an FTP test + propose an FTP
  migrate_sportzones.py one-off recalculation to the thresholds per sport
  storage.py            SQLite (activities, records, lengths)
  wellness.py           daily wellness data (resting heart rate, HRV, sleep, ...)
  garmin_sync.py        Garmin Connect sync: wellness + activities (dedup on
                        activity ID, start time and overlap with device preference
                        bike computer > indoor app > watch; throttling; lock; MFA)
  garmin_cli.py         CLI for the periodic sync (login / sync / status)
  pending_feedback.py   queue: coach feedback when the app opens, for sessions
                        the periodic sync brought in
  weather.py            wind data per session via Open-Meteo (free, no key)
  importer.py           the import pipeline (parse -> archive -> store -> log)
  archive.py            archive of original uploads (uploads/yyyy/mm/, versions)
  transport.py          transport marking (a ride to the pool ≠ training)
  heatmap.py            GPS heatmap: extraction from the FIT archive, resampling
                        at a fixed distance, density per grid cell, privacy zone
  nutrition/            nutrition planner, fully deterministic (no screen in the app)
    rules.py            the guidelines as named constants + pure functions
    products.py         the editable product database (nutrition_products)
    duration.py         duration estimate from your own sessions, as a range
    plan.py             the planner: timeline, packing list, warnings
    store.py            saved plans + feedback (tolerance)
    explain.py          optional explanation of 2-3 sentences (LLM, no figures)
  trainingslog.py       markdown entries in memory/trainingslog.md
  analysis.py           weekly volumes, zone times, pace-at-HR trends
  llm/                  router, Anthropic client, llm_log
memory/                 the tool's readable memory (markdown)
  doelen.md             race goals and preferences (from the intake interview)
  trainingslog.md       every session: key figures + observation
  adviezen.md           every piece of advice given, with date and reasoning
  llm_log.md            every LLM call (model, shortened prompt and answer, tokens)
  externe_data_log.md   every Open-Meteo wind request (location, hour, wind values)
  inzichten.md          long-term patterns
  beslissingen.md       architecture decisions and why
data/training.db        SQLite with the raw session and per-second data, the
                        wellness days, the stored coach feedback per session
                        (session_feedback), the nutrition products and plans
                        (nutrition_products, nutrition_plans,
                        nutrition_feedback), the GPS points for the heatmap
                        (track_points) and the sync status
data/garmin_tokens/     tokens of the Garmin login (not in git, root only)
data/logs/garmin_sync.log  log of the periodic sync (only counts/errors)
mcp_server/             MCP server for Claude (own container, read-only, OAuth)
docker-compose.mcp.yml  container definition of the MCP server
scripts/garmin-sync.sh  cron script for the periodic Garmin sync
data/heatmap_privacy.json  centre and radius of the heatmap's privacy zone,
                        deliberately in data/ (never in git): the centre is
                        your home address
uploads/                immutable archive of every uploaded FIT original
                        (uploads/yyyy/mm/yyyy-mm-dd_HHmm_<activityid>.fit;
                        re-uploads with different content become _v2, _v3, ...)
garmin_import/          place for export zips (the archive catch-up on
                        the settings tab reads from here)
tests/                  standalone test scripts (python tests/test_<name>.py, run
                        on temporary data and do not touch the real database).
                        Tests that need real FIT recordings are left out.
```

## Principles

- **Memory by design**: interpretations, decisions and advice are in readable
  markdown under `memory/`; measurements and a copy of the feedback are in SQLite.
- **One LLM**: all tasks go to Claude Sonnet 5.5 via the Anthropic API. The local
  Ollama model was phased out on 29-09-2026. A different model or token limit per
  task is possible via `llm.anthropic.task_models` / `task_max_tokens`.
- **Sparing with API calls**: advice is cached; an ordinary page load never sends a
  request.
- **A backup before every change**: the database is copied before a write, at most once
  per ten minutes. If the copy fails, the write is refused.
