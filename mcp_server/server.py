"""De tricoach MCP-server (streamable HTTP op ``/mcp``, achter OAuth).

Start: ``python -m mcp_server.server`` (zie Dockerfile / docker-compose.mcp.yml).

Endpoints (allemaal via de SDK, behalve /login en /healthz):

- ``POST /mcp``                                   MCP (Bearer-token vereist)
- ``/.well-known/oauth-protected-resource[/mcp]`` RFC 9728-metadata
- ``/.well-known/oauth-authorization-server``     RFC 8414-metadata
- ``/register`` ``/authorize`` ``/token`` ``/revoke``   OAuth 2.1 + DCR
- ``GET/POST /login``                             wachtwoord + TOTP
- ``GET /healthz``                                liveness, zonder data

Stateless + JSON-antwoorden: elk MCP-verzoek is een gewone request/response,
zonder langlevende SSE-stream — eenvoudig en robuust.
De server leest alleen; er zijn geen schrijf-tools en hij
triggert nooit een Garmin-sync.
"""

from __future__ import annotations

import functools
import logging
import time

import uvicorn
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse

from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations

from mcp_server import settings, tools
from mcp_server.auth import AuthStore, TricoachAuthProvider
from mcp_server.limits import GuardMiddleware
from mcp_server.login import make_handlers

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("mcp_server")
tool_log = logging.getLogger("mcp_server.tools")

INSTRUCTIONS = """\
Read-only access to the athlete's triathlon training data (tricoach): Garmin
activities (run/bike/swim, synced every 15 min), daily wellness (HRV, resting
HR, sleep, Body Battery, stress, VO2max, weight), strength sessions and the
coach profile (zones, LTHR, FTP, goals). Start with get_athlete_profile for
context; use list_activities to find ids, then get_activity for details.
Dates are YYYY-MM-DD, times are local (Europe/Amsterdam). Ranges are capped
at 366 days per call. Day-to-day wellness noise is large: judge 7-day trends.
The athlete is Dutch; answer in Dutch unless asked otherwise."""

store = AuthStore()
provider = TricoachAuthProvider(store)

mcp = MCPServer(
    "tricoach",
    title="tricoach training data",
    instructions=INSTRUCTIONS,
    version="1.0.0",
    auth_server_provider=provider,
    auth=AuthSettings(
        issuer_url=settings.PUBLIC_URL,
        resource_server_url=f"{settings.PUBLIC_URL}/mcp",
        required_scopes=[settings.SCOPE],
        client_registration_options=ClientRegistrationOptions(
            enabled=True, valid_scopes=[settings.SCOPE], default_scopes=[settings.SCOPE]),
        revocation_options=RevocationOptions(enabled=True),
        # Tokens worden hier zelf uitgegeven en alleen hier geaccepteerd;
        # de resource-indicator wordt in authorize() al gecontroleerd.
        validate_token_resource=False,
    ),
)

RO = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True,
                     openWorldHint=False)


def _logged(fn):
    """Log naam, duur en omvang van elke tool-aanroep — nooit argumenten of inhoud."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        start = time.monotonic()
        try:
            out = fn(*args, **kwargs)
            tool_log.info("tool=%s ok chars=%d ms=%d", fn.__name__, len(out),
                          (time.monotonic() - start) * 1000)
            return out
        except tools.ToolInputError as e:
            tool_log.info("tool=%s input_error ms=%d", fn.__name__, (time.monotonic() - start) * 1000)
            raise ToolError(str(e)) from None  # boodschap gaat naar Claude
        except Exception as e:
            tool_log.error("tool=%s error=%s", fn.__name__, type(e).__name__)
            raise ToolError("internal error while reading training data") from None
    return wrapper


@mcp.tool(annotations=RO)
@_logged
def get_athlete_profile(include_goals_document: bool = False) -> str:
    """Athlete profile from the coach app: max HR, run/bike LTHR, FTP, HR and power zones
    per sport, races and goals, training rhythm, latest weight and VO2max.
    Set include_goals_document=true for the full goals/preferences document (long)."""
    return tools.athlete_profile(include_goals_document)


@mcp.tool(annotations=RO)
@_logged
def list_activities(start: str, end: str | None = None, sport: str | None = None,
                    limit: int = 200) -> str:
    """One line per activity between start and end (YYYY-MM-DD, inclusive; end defaults to
    today): id, local time, sport, moving time, distance, pace/speed, avg HR, power with
    NP/IF/TSS for rides, TRIMP load and flags. sport: running|cycling|swimming|walking.
    Max 366 days, max 300 rows (most recent kept)."""
    return tools.list_activities(start, end, sport, limit)


@mcp.tool(annotations=RO)
@_logged
def get_activity(activity_id: str) -> str:
    """Full detail for one activity (id from list_activities, or a Garmin activity id):
    summary, HR zones, TRIMP, derived metrics (bike: NP/IF/TSS/VI/EF, power zones,
    Pw:HR decoupling; run: cadence, running dynamics, Pa:HR decoupling), splits (run per
    km, outdoor bike per 5 km, indoor per 10 min, swim per 100 m with strokes), weather,
    athlete note/label and brick/triathlon combo membership."""
    return tools.get_activity(activity_id)


@mcp.tool(annotations=RO)
@_logged
def get_activity_samples(activity_id: str, from_sec: int | None = None,
                         to_sec: int | None = None, resolution: int | None = None) -> str:
    """Time series for one activity as CSV (t_s, hr, speed_kmh, power_w, cadence, alt_m,
    dist_m), averaged per resolution-second bucket. Default: whole activity downsampled to
    ~240 rows; with from_sec/to_sec and no resolution, a window up to 1200 s comes at full
    1 s resolution. Max 1200 rows per call."""
    return tools.get_activity_samples(activity_id, from_sec, to_sec, resolution)


@mcp.tool(annotations=RO)
@_logged
def get_wellness(start: str, end: str | None = None, metrics: list[str] | None = None) -> str:
    """Daily Garmin wellness between start and end (YYYY-MM-DD) as CSV: resting_hr,
    hrv_last_night, hrv_weekly_avg, hrv_status, hrv_baseline_low/high, sleep durations
    and stages (h:mm), sleep_score, body_battery_high/low, stress_avg, vo2max_run/bike,
    training_readiness, readiness_level, weight_kg, body_fat_pct. Optionally pass a subset
    in metrics. Max 366 days."""
    return tools.get_wellness(start, end, metrics)


@mcp.tool(annotations=RO)
@_logged
def get_training_summary(start: str, end: str | None = None, granularity: str = "week") -> str:
    """Volume and load per day|week|month between start and end: per sport sessions, moving
    time, distance (and TSS for rides with power), strength sessions, total TRIMP and
    CTL/ATL/TSB (fitness/fatigue/form, TRIMP-based) at the end of each period.
    Max 366 days (120 for day granularity)."""
    return tools.get_training_summary(start, end, granularity)


@mcp.tool(annotations=RO)
@_logged
def get_strength_sessions(start: str, end: str | None = None) -> str:
    """Strength workouts between start and end (YYYY-MM-DD): template, phase, session RPE,
    legs feel, and per exercise the working sets (reps x kg, time or distance, RPE), plus
    core exercises logged per day. Max 366 days."""
    return tools.get_strength_sessions(start, end)


login_get, login_post = make_handlers(provider)
mcp.custom_route("/login", methods=["GET"])(login_get)
mcp.custom_route("/login", methods=["POST"])(login_post)


@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(request: Request):
    return PlainTextResponse("ok")


@mcp.custom_route("/", methods=["GET"])
async def root(request: Request):
    return PlainTextResponse("tricoach MCP server. Add it in Claude as a custom connector: "
                             f"{settings.PUBLIC_URL}/mcp\n")


@mcp.custom_route("/.well-known/oauth-protected-resource", methods=["GET"])
async def prm_root(request: Request):
    """Ook op het root-pad (naast /…/mcp van de SDK), voor clients die daar kijken."""
    return JSONResponse({
        "resource": f"{settings.PUBLIC_URL}/mcp",
        "authorization_servers": [f"{settings.PUBLIC_URL}"],
        "scopes_supported": [settings.SCOPE],
        "bearer_methods_supported": ["header"],
    }, headers={"Cache-Control": "public, max-age=3600"})


def build_app():
    host = settings.PUBLIC_URL.split("://", 1)[1]
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[host, f"{host}:443", "localhost:*", "127.0.0.1:*", *settings.EXTRA_HOSTS],
        allowed_origins=["https://claude.ai", "https://claude.com", f"https://{host}"],
    )
    app = mcp.streamable_http_app(stateless_http=True, json_response=True,
                                  transport_security=security, host=host)
    return GuardMiddleware(app)


app = build_app()


def main() -> None:
    log.info("tricoach MCP on %s:%d, url %s, db %s (read-only)",
             settings.HOST, settings.PORT, settings.PUBLIC_URL, settings.DB_PATH)
    uvicorn.run(app, host=settings.HOST, port=settings.PORT, proxy_headers=False,
                forwarded_allow_ips=None, server_header=False, log_level="warning")


if __name__ == "__main__":
    main()
