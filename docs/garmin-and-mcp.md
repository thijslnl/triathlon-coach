# Garmin sync and the Claude connector (MCP)

Back to the [README](../README.md).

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

## Garmin sync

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

## MCP server (tricoach-mcp)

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

## Testing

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

## Revoking access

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
