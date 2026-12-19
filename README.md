# Triathlon training dashboard with AI coach

A self-hosted training dashboard for triathletes, with an LLM as coach. It syncs Garmin workouts and recovery data, does the
maths in code, and lets Claude explain what it means for your races.

I built it so an LLM can act as my triathlon coach, without giving a third party access to my Garmin account or uploading
files by hand. Through the built-in MCP server, Claude gives me a daily update on yesterday's workouts and health metrics, with
the planned training.

This is a cleaned copy of a personal project: settings, training data and the coach's memory are left out, and all examples
and test data are made up. The app and most code comments are in Dutch. Only want Claude to read your Garmin data? Use the
smaller [garmin-mcp](https://github.com/thijslnl/garmin-mcp).

## Architecture

```mermaid
flowchart LR
    G[Garmin Connect] -->|every 15 min| S[Sync]
    S --> D[(SQLite, original FIT files<br/>and notes in markdown)]
    D <--> A[Dashboard<br/>Streamlit]
    D <--> K[Strength app<br/>FastAPI, for the phone]
    A <-->|feedback per session| C[Claude Sonnet 5.5<br/>Anthropic API]
    D -->|read-only| M[MCP server<br/>7 tools, OAuth]
    M <--> L[Claude<br/>coaching and planning]
```

- **Code calculates, the model explains.** Zones, load, power, splits and trends are plain Python. For each new session the
  model gets those figures plus comparable sessions, recent load, recovery, race goals and its own previous advice.
- **Two ways to use the model.** The app makes a few fixed calls: an observation and feedback per session, a comment on
  body measurements, and reading a scale screenshot. Open questions and planning go through the MCP server.
- **Everything can be read back.** Feedback, advice and every model call are logged in markdown under `memory/`.

More detail: [using the app](docs/usage.md), [Garmin sync and MCP](docs/garmin-and-mcp.md), [strength app](docs/strength-app.md),
[zones](docs/zones.md), [heatmap](docs/heatmap.md), [nutrition planner](docs/nutrition.md).

## Security and trust

- **The MCP server only reads.** The database is opened and mounted read-only. The container runs without root, does not get
  `.env`, and asks for a password and authenticator code through OAuth 2.1 with PKCE.
- **The model in the app has no tools.** Its answer is saved and shown as text. Values it reads from a screenshot only fill in a
  form, which you check before saving.
- **The dashboard and strength app have no login.** They are meant for your own network only.
- **Credentials** are in `.env`, outside git and the images. Garmin tokens are stored in `data/`.
- **A backup before changes.** The database is copied before a write, at most once per ten minutes. If that fails, the write is
  refused.

**What leaves your machine**

| To | What |
|---|---|
| Anthropic | Session figures, heart rate and recovery data, your notes, race goals, body measurements and scale screenshots. No GPS positions |
| Your MCP client | Whatever a tool returns. No GPS positions |
| Open-Meteo | Start position of rides and runs with GPS, to about 10 metres, and the date, to look up the wind |
| CARTO | Requests for map tiles, which show the area you are viewing |

Set `llm.auto_feedback: false` to stop the automatic model calls after an import.

## How I know it works

There are 24 test files, covering zones per sport, power, training load, backups, deleting and restoring sessions, the strength
app and the full OAuth flow of the MCP server. All but the MCP test bring their own made-up data.

I read the daily update almost every day and find it detailed and useful, but that is one user's opinion: the quality of the
coaching is not measured. The prompt tells the model to use only figures from the context and to say
when data is missing, but nothing checks that afterwards.

## Quick start

You need Linux with Docker, a Garmin account and an Anthropic API key. The dashboard also works without the key, but then
without feedback.

```bash
git clone https://github.com/thijslnl/triathlon-coach.git && cd triathlon-coach
cp .env.example .env                    # ANTHROPIC_API_KEY, GARMIN_EMAIL, GARMIN_PASSWORD
cp config.example.yaml config.yaml      # your thresholds and races
docker compose up -d --build            # dashboard on port 8501

docker exec -it -w /app triatlon-coach python -m tricoach.garmin_cli login
docker exec -w /app triatlon-coach python -m tricoach.garmin_cli sync --since 2026-01-01
```

The scheduled sync, MCP server and strength app are separate steps, described in the docs above.

Run the tests that need no extra packages:

```bash
docker exec -w /app triatlon-coach sh -c 'for t in $(ls tests/test_*.py | grep -vE "kracht_app|mcp_server"); do python $t > /dev/null 2>&1 && echo "ok   $t" || echo "FAIL $t"; done'
```

## Limitations and next steps

- It uses the unofficial Garmin Connect API, so a change at Garmin can break the sync. Not affiliated with Garmin.
- Built for one athlete. There are no user accounts.
- The dashboard container runs as root and can read the whole project folder, including `.env`.
- Notes and goals go into the prompt as plain text, not marked as untrusted.
- The nutrition planner works and is tested, but has no screen in the app at the moment.
- `app.py` is one file of 4,500 lines and should be split up.
- This is training information, not medical or dietary advice.
- Next: check the model's feedback against the figures it was given.
