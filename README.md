# Triathlon training dashboard with AI coach

Local Streamlit dashboard that manages Garmin workouts (FIT files), shows
trends and gives training advice towards your own races. All LLM tasks, from
short session observations to the actual coaching work, go to the Anthropic API
(Claude Sonnet 5.5).

This is a cleaned copy of a personal project: settings, training data and the
coach's memory are not included, and all names, places, dates and numbers in the
examples and tests are made up. The notes under `memory/` that the code and this
README refer to are created on your own machine or are not part of this copy.

The app itself is in Dutch, so tab names, buttons and file names are quoted here
as they appear, with a translation where needed.

## Installation

```bash
# 1. Virtual environment (once)
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# 2. Anthropic API key (for the automatic session feedback; the rest works without it)
export ANTHROPIC_API_KEY="sk-ant-..."
```

The Garmin connection (wellness data + automatic activity sync) needs two more
lines in `.env` (kept out of git):

```
GARMIN_EMAIL=you@example.com
GARMIN_PASSWORD=...
```

The connection uses the unofficial Connect API (python-garminconnect): log in
once with the sync button (MFA is handled in the sidebar), after which the
stored tokens in `data/garmin_tokens/` keep working for months. A failed sync
never breaks the dashboard: you get a message and the existing data stays as it
is.

Put `ANTHROPIC_API_KEY` in `.env`. The settings are in `config.yaml`; that file
is **not** in git because it holds personal data (heart rate thresholds, races,
training rhythm). On first start [config.example.yaml](config.example.yaml) is
copied automatically; after that, adjust your values on the settings tab. The
model is set under `llm.anthropic.model` (`task_models` overrides it per task).

## Starting

```bash
.venv/bin/streamlit run app.py
```

Or in Docker on a Linux server: `docker compose up -d --build` (port 8501; the
docker commands below assume this). The apps have no login of their own and are
meant for use inside your own network.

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
   Each sport is read against its own threshold, see below.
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
4. **Voeding** (nutrition) — enter what you are going to do (sport, distance or
   duration, intensity, temperature, which products you have with you) and get a
   concrete nutrition plan: a timeline of what to take when, a packing list and
   warnings where the constraints get tight. See
   [the nutrition planner](#the-nutrition-planner) below.
5. **Coaching** (advice, trend analysis, planning) goes through the MCP server
   in Claude, no longer through the app.
6. **Chat** — ask questions about your data (Claude).
7. **Heatmap** — for fun: every GPS track you ever cycled, ran or swam in open
   water on one dark map (CartoDB Dark Matter), brighter where you passed more
   often. Filter by sport and period, with a **privacy zone** around your home
   address that is on by default. See [the heatmap](#the-heatmap) below, in
   particular why density is counted over distance and not over time.
8. **Instellingen** (settings) — race details (name, date), the **thresholds per
   sport** (run LTHR, FTP and bike LTHR) and the Claude model. At the bottom is
   the usage: calls, tokens and estimated Anthropic costs (parsed from
   memory/llm_log.md). Note: saving rewrites config.yaml.

You can also test without the dashboard:

```bash
.venv/bin/python tests/test_voeding.py  # nutrition planner (on made-up data)
```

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
  nutrition/            nutrition planner (🥤 Voeding tab), fully deterministic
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
  llm_log.md            ALL LLM communication (model, prompt, answer, tokens)
  externe_data_log.md   every Open-Meteo wind request (location, hour, wind values)
  inzichten.md          long-term patterns
  beslissingen.md       architecture decisions and why
data/training.db        SQLite with the raw session and per-second data, the
                        wellness days, the stored coach feedback per session
                        (session_feedback), the nutrition products and plans
                        (nutrition_products, nutrition_plans,
                        nutrition_feedback) and the sync status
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

## Garmin auto-sync and the Claude connector (MCP)

```
Garmin Connect ──(every 15 min, cron)──► triatlon-coach container
                                          python -m tricoach.garmin_cli sync
                                                 │ writes
                                                 ▼
                                          data/training.db  (rollback journal)
                                                 │ reads (mode=ro, mount :ro)
Claude ──(OAuth)──► tricoach-mcp container (read-only)
```

Everything runs on your own Linux server.

### Garmin sync

**Log in once** (asks for the MFA code if Garmin wants one; the credentials come
from `.env`, which is in `.gitignore`/`.dockerignore`):

```bash
docker exec -it -w /app triatlon-coach python -m tricoach.garmin_cli login
```

The tokens go into `data/garmin_tokens/` (bind mount, root only) and refresh
themselves; logging in again is only needed when Garmin revokes them. The sync
then stops with exit code 2 and writes a line to the log once per day.
(`python-garminconnect` ≥ 0.3 no longer uses `garth`: garth is deprecated since
Garmin changed the mobile auth flow.)

**Periodic (cron).** Run `scripts/garmin-sync.sh` from the crontab of a user that
may use Docker, every 15 minutes (not at :00):

```
4,19,34,49 * * * * /path/to/triatlon-coach/scripts/garmin-sync.sh
```

- Each run: the activity list (one call) + download of what is new; wellness at
  most once every 2 hours (the last 2 days are always refreshed, gaps in the
  last 7 days are filled). Normally 1–15 Garmin calls per run, 1 s pause in
  between, backoff on 429/5xx, stop on repeated 429.
- Lock: never two runs at the same time (host lock) and never together with the
  app's sync button/auto-sync (lock in the container).
- Log: `data/logs/garmin_sync.log` (only counts and error types; never health
  values or credentials). Exit codes: 0 ok, 1 partly failed, 2 login needed,
  4 rate limit, 5 error, 6 container not running, 7 timeout.
- New sessions get their coach feedback (or the transport question) as soon as
  you open the app. A backfill of old sessions (> 3 days) does not queue
  feedback.
- Idempotent: a run without new Garmin data writes nothing (and so makes no
  database backup either; the sync bookkeeping itself does not count).

**Backfill / manual:**

```bash
docker exec -w /app triatlon-coach python -m tricoach.garmin_cli sync --since 2026-05-31
docker exec -w /app triatlon-coach python -m tricoach.garmin_cli sync --only wellness --force-wellness
docker exec -w /app triatlon-coach python -m tricoach.garmin_cli status
```

**Dedup.** (1) Garmin activity ID before downloading, including soft-deleted
sessions and duplicate recordings that were skipped earlier
(`garmin_activity_seen`); (2) the start time key in the import pipeline;
(3) overlap: same sport and a start within 3 min or ≥ 50 % overlap in time. On
overlap the better device wins: **bike computer > indoor app > watch**. If the
bike computer ride arrives later than the bike split of the multisport watch, that split is
soft-deleted (recoverable on the Sessie tab) and the better ride takes over the
combo slot, note/label and feedback. A session that was deleted on purpose or
merged by hand does not come back through another Garmin ID either.

**Tables** (since 04-11-2026): `garmin_sync_status` (last attempt/success/error
per data type), `garmin_activity_seen` (every Garmin ID and the dedup decision),
`garmin_pending_feedback` (queue), `wellness.weight_kg` and
`wellness.body_fat_pct` (weight from Garmin; `body_composition` is left alone).

### MCP server (tricoach-mcp)

Own image and container; reads the database strictly read-only (URI `mode=ro` +
`query_only`, and the folder is mounted read-only), does not get `.env`, runs as
an unprivileged user with a read-only root filesystem, and only writes to
`mcp_state/` (auth.db with hashes only + request log). It never triggers a Garmin sync.

Build and start:

```bash
mkdir -p mcp_state && sudo chown 1000:1000 mcp_state
docker compose -f docker-compose.mcp.yml up -d --build
```

User 1000 needs read access to `config.yaml`, `data/` and `memory/`. By default
the server only listens on the machine itself (`http://localhost:8790/mcp`).
`MCP_PUBLIC_URL` sets the address clients use; it is also the OAuth issuer.

After a code change in `mcp_server/` or `tricoach/`: `docker restart tricoach-mcp`.

**Set password + TOTP** (once; shows a QR code for your authenticator app and
asks for a code to check it):

```bash
docker exec -it tricoach-mcp python -m mcp_server.admin init
```

**Tools** (all read-only, compact text, date range max. 366 days):
`get_athlete_profile`, `list_activities(start, end, sport?)`,
`get_activity(id)`, `get_activity_samples(id, from_sec?, to_sec?, resolution?)`,
`get_wellness(start, end, metrics?)`, `get_training_summary(start, end,
granularity)`, `get_strength_sessions(start, end)`.

**OAuth** (MCP authorization spec, OAuth 2.1): protected resource metadata at
`/.well-known/oauth-protected-resource/mcp`, authorization server metadata at
`/.well-known/oauth-authorization-server`, dynamic client registration (only
Claude's callback URLs `https://claude.ai/api/mcp/auth_callback` and
`https://claude.com/api/mcp/auth_callback` are accepted), PKCE S256 required,
login with password + TOTP (5 errors = 15 min block, no TOTP replay), access
token 1 hour, refresh token 30 days with rotation (reusing an old refresh token
revokes the whole family). Rate limits per IP (login 10/15 min, registration
10/hour, /mcp 300/5 min).

### Testing

```bash
curl -s -i -X POST http://localhost:8790/mcp -H 'Content-Type: application/json' -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | head -5
```

Expected: `401 Unauthorized` with `WWW-Authenticate: Bearer ...
resource_metadata="http://localhost:8790/.well-known/oauth-protected-resource/mcp"`.
The whole flow (registration, login, PKCE, tokens, refresh rotation, revoking,
rate limit and the tools on the real data) is tested by
`tests/test_mcp_server.py`, with a temporary auth database:

```bash
docker run --rm --user 1000:1000 -v $PWD:/src:ro -v $PWD/data:/app/data:ro -v $PWD/tricoach:/app/tricoach:ro -v $PWD/mcp_server:/app/mcp_server:ro -v $PWD/config.yaml:/app/config.yaml:ro -v $PWD/memory:/app/memory:ro tricoach-mcp:latest python /src/tests/test_mcp_server.py
```

You can also test interactively with the MCP Inspector
(`npx @modelcontextprotocol/inspector`, transport *Streamable HTTP*, URL above):
it goes through the same OAuth flow.

### Revoking access

```bash
docker exec tricoach-mcp python -m mcp_server.admin clients
```

```bash
docker exec tricoach-mcp python -m mcp_server.admin revoke-all
```

`revoke-client <id-prefix>` revokes one client; `set-password` and `reset-totp`
replace the login details. Revoking takes effect immediately (also for access
tokens in use). Afterwards, optionally remove the connector in Claude. Emergency
brake: `docker stop tricoach-mcp`.

## Strength app: Kracht-app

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

## The nutrition planner

Enter beforehand what you are going to do, and get back how many carbohydrates
to take when, from which product, and what to bring
([tricoach/nutrition/](tricoach/nutrition/), tab **🥤 Voeding**).

> This is a starting point based on general sports nutrition guidelines, meant to
> be tested in training. It is not dietary advice. When in doubt or with stomach
> problems: consult a sports dietitian. The same line is shown above the tab.

**The algorithm does the maths; the language model explains at most.** Every
number (duration, grams per hour, timing, quantities) comes from Python, and
every threshold is a named constant in [rules.py](tricoach/nutrition/rules.py).
The same input always gives the same plan. If you want an explanation of 2-3
sentences with it, one click does that (task `nutrition_note`, via Claude), but
that model gets the finished plan and may not add a single figure to it.

**The duration comes from your own sessions, not from a table.** Comparable
sessions are looked up by power window (cycling, %FTP) or heart rate window
(running), corrected for temperature and scaled to the target distance with
Riegel. You always get a **range** ("3:05-3:25") with the reasoning below it, and
you can override it. For cycling the range is widest: wind is the dominant
uncertainty there and it is not in your history. How much pace heat costs you is
estimated from your own sessions; if there is too little data for that, it falls
back to 0.4% per degree above 18 °C and the app says so.

**Two hard constraints, in this order.** They can contradict each other, so the
order is a choice:

| # | Constraint | What the planner does |
|---|---|---|
| A | **Single-source limit.** Glucose/maltodextrin uses one intestinal transporter and tops out at ~60 g/hour. | If your selection only has single-source products, the advice is capped at 60 g/hour, with the message to add a dual-source product (glucose + fructose, ~1:0.8). With that, the plan can go to 90 g/hour, and up to 120 with a trained gut. |
| B | **Concentration limit.** Sports drink is isotonic around 6-8% carbohydrates; more in the same bottle makes it hypertonic and actually slows down absorption. | The planner first fills as much as possible from drink (carbohydrates, fluid and sodium in one go) but not beyond 8% of the **total** planned fluid volume; the rest moves to gels automatically. If no gel is selected, the plan reports that the target is not met instead of quietly making the bottle stronger. |

That the check is on the *total* volume and not per product is deliberate: a
concentrated sachet (Beta Fuel, 80 g per 500 ml) is fine as soon as you add extra
water to it, which is how it is meant to be used.

**An unknown source counts as single-source.** The Lidl HealthyFit lists four
sugars but no ratio. Such a product is in the database as `onbekend` (unknown)
and is conservatively treated as single-source: a ceiling that is too low costs
some performance, a ceiling that is too high costs you your race.

**Fluid, sodium and caffeine.** Fluid runs from 400 ml/hour in cold weather to
800 ml/hour from 30 °C; sodium from 300 mg/l to 600 mg/l around 25 °C, and only
in heat and longer than three hours up to ~1000 mg/l. The app calculates how much
sodium your products provide and reports a shortage. Caffeine gels are
deliberately planned in the second half and never above 3 mg per kg body weight
(that weight comes from your latest measurement on the Lichaam (body) tab).

**Timing.** First intake after ~30 minutes, not right at the start, then every
20-30 minutes, and in a brick or triathlon T1 and T2 are fixed eating moments:
those are the calmest moments of the race. You cannot take anything while
swimming, so the need is spread over the bike, the run and the transitions.

**Feedback is the most valuable part.** Save a plan with a planned session and
afterwards fill in what you really took and how your stomach reacted (good /
slight discomfort / complaints). After a few sessions you have it in black and
white what *your* gut can handle: "100 g/hour went well on 9 August" weighs more
than any general guideline. The saved plans keep the calculation as JSON, so a
product that changes later does not retroactively change what was once planned.

The verification scenarios are in `tests/test_voeding.py`.

## The heatmap

Our own Strava-like heatmap of all GPS tracks
([tricoach/heatmap.py](tricoach/heatmap.py), tab **🗺️ Heatmap**). Not a training
analysis, so transport rides do count here: it is about where you go, not about
the training stimulus.

**Line density, not point density.** This is the whole trick. The watch logs every
second, so where you go slowly (traffic lights, a climb, waiting at a crossing)
the points pile up. A heatmap that counts raw GPS points lights up there although
you did not go there more often: on our own data a single standstill reaches
**320 points in one grid cell**, while a route ridden ten times reaches 10. The
traffic light would then be brighter than the daily commute, which is exactly
wrong. That is why every track is **resampled to points at a fixed distance**
before counting (every 10 m, interpolating between the logged points). Every metre
ridden then weighs the same; ten minutes of standing still gives one point. Jumps
of more than 500 m (pause, car ride) are not bridged, so no dead straight ghost
lines appear.

After that the number of **passes** per grid cell (20 m by default) is counted:
consecutive points in the same cell within one track count as one pass, a later
return as a new one. That way the angle at which you cross a cell no longer
matters either.

**Colour scale.** From dull dark red (one pass) via orange and yellow to white,
and never linear, because one daily route would otherwise flatten everything else
to just above black. Two scales that answer different questions:

| Scale | What you see |
|---|---|
| logarithmic (default) | the proportions between counts stay recognisable; a route ridden ten times is clearly brighter than one ridden twice |
| percentile | everything you did more than once jumps far up; answers "where do I go more than once", at the cost of the distinction at the top |

**Cache.** The coordinates come from the original FIT files in `uploads/` (the
`records` table stores no positions). FIT stores positions in *semicircles*:
`degrees = semicircles × 180 / 2³¹`. The resampled points go into `track_points`,
with one row per activity in `track_extract`, also for sessions **without** GPS, so
that a pool session or virtual ride is not opened again on every render. Each FIT
file is therefore parsed once; opening the tab only updates new activities.

**Initial view.** The map opens on the area that holds at least 90% of your grid
cells, not on the full bounding box: a single run abroad would otherwise zoom the
map out to country level and turn your own surroundings into a speck. Those distant
routes are still there: they only fall outside the initial view, and zooming out
brings them back (the UI reports how many cells that is). Trimming quantiles
symmetrically works badly there: if a distant group is just above the allowed
fraction, the boundary ends up in the middle of it and the map stays zoomed out just
as far. That is why `view_bounds` at each step pulls in the edge that gains the most
map width per cell given up: a compact distant group disappears in one go, while an
evenly spread distribution largely stays in view.

**Privacy.** Tracks start and end at the front door. The privacy zone (adjustable
centre, 400 m radius by default) leaves out points inside it and is on by default;
the routes simply continue up to the edge of the zone. The centre is stored in
`data/heatmap_privacy.json` and **not** in config.yaml: the centre *is* the home
address and therefore belongs in `data/`, which never goes into git. If nothing has been saved yet, the zone uses an
estimate from the median of all starting points.

The map background is CartoDB Dark Matter (free, no API key) via pydeck; the
required attribution (OpenStreetMap contributors and CARTO) is shown below the map
in the UI.

## Thresholds and zones per sport

Each sport has its **own threshold**; they are not interchangeable. Everything is
decided in [tricoach/sportzones.py](tricoach/sportzones.py), so that import,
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

## Principles

- **Memory by design**: every interpretation, decision and piece of advice is in
  readable markdown under `memory/`; only raw measurement data is in SQLite.
- **One LLM**: all tasks go to Claude Sonnet 5.5 via the Anthropic API. The local
  Ollama model was phased out on 29-09-2026. A different model or token limit per
  task is possible via `llm.anthropic.task_models` / `task_max_tokens`.
- **Sparing with API calls**: advice is cached; an ordinary page load never sends a
  request.
- **Privacy**: no GPS routes or personal data go to the Anthropic API; the API key
  only comes from the environment variable `ANTHROPIC_API_KEY`. For the wind data
  only the starting coordinate + day goes to Open-Meteo (a separate, free weather
  service); the coach only gets the derived wind line, no route. GPS coordinates are
  not kept in the database. The attribution "Weather data by Open-Meteo.com"
  (CC BY 4.0) is in the sidebar.
