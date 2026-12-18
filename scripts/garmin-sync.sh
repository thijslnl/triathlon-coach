#!/bin/bash
# tricoach — periodieke Garmin-sync (cron).
#
# Crontab:  4,19,34,49 * * * *  /pad/naar/triatlon-coach/scripts/garmin-sync.sh
#           (elk kwartier, niet op :00)
#
# Draait de sync ín de triatlon-coach-container (zelfde code, .env, tokens en
# database als de app). Activiteiten elke run (1 lijst-call + downloads van
# wat nieuw is), wellness hooguit eens per 2 uur. Nooit twee runs tegelijk:
# een host-lock hier, en in de container een lock die ook de sync-knop van de
# app respecteert.
#
# Exitcodes: 0 ok/niets te doen (ook: vorige run liep nog), 1 deels mislukt,
# 2 inloggen nodig, 4 Garmin rate limit, 5 fout, 6 container draait niet,
# 7 time-out. Bij 2 komt er (max. 1x per dag) een regel in het log.

CONTAINER=triatlon-coach
PROJECT="$(cd "$(dirname "$0")/.." && pwd)"
LOG_DIR="$PROJECT/data/logs"
LOG="$LOG_DIR/garmin_sync.log"
LOCK=/tmp/tricoach-garmin-sync.host.lock

mkdir -p "$LOG_DIR"
ts() { date '+%Y-%m-%d %H:%M:%S'; }

# Eenvoudige rotatie: boven 5 MB naar .1 (één generatie bewaren).
if [ -f "$LOG" ] && [ "$(stat -c%s "$LOG")" -gt 5242880 ]; then
    mv -f "$LOG" "$LOG.1"
fi

exec 9>"$LOCK"
if ! flock -n 9; then
    echo "$(ts) INFO host: vorige run loopt nog, overgeslagen" >> "$LOG"
    exit 0
fi

if [ "$(docker inspect -f '{{.State.Running}}' "$CONTAINER" 2>/dev/null)" != "true" ]; then
    echo "$(ts) ERROR host: container $CONTAINER draait niet" >> "$LOG"
    exit 6
fi

timeout 900 docker exec -w /app "$CONTAINER" python -m tricoach.garmin_cli sync >> "$LOG" 2>&1
rc=$?

case $rc in
    0|3) exit 0 ;;
    2)
        MARK=/tmp/tricoach-garmin-login-notified
        if [ ! -f "$MARK" ] || [ "$(find "$MARK" -mmin +1440)" ]; then
            touch "$MARK"
            echo "$(ts) ERROR host: opnieuw inloggen nodig: docker exec -it -w /app $CONTAINER python -m tricoach.garmin_cli login" >> "$LOG"
        fi
        exit 2 ;;
    124) echo "$(ts) ERROR host: time-out na 15 min" >> "$LOG"; exit 7 ;;
    *) exit "$rc" ;;
esac
