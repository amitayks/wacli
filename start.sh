#!/bin/sh
# Session keeper + send/read shim, Tom-pattern hardened. Pairing is deliberate
# (WACLI_PAIR=1) so the container never loops pairing into WhatsApp's limiter.
# sync --follow posts live messages to the shim's /hook (tracked-contact lane).
set -e
STORE=/data/store
mkdir -p "$STORE" /data/config
# stale-LOCK cleanup (Tom's ExecStartPre): clear artifacts left by a hard kill
if [ -f "$STORE/LOCK" ]; then
  kill -0 "$(cat "$STORE/LOCK" 2>/dev/null)" 2>/dev/null || rm -f "$STORE/LOCK" "$STORE/HEARTBEAT" "$STORE/.send.sock"
fi
python3 /app/shim.py &

STATUS="$(wacli --store "$STORE" auth status 2>&1 || true)"
echo "[start] auth status: $STATUS"
if echo "$STATUS" | grep -qiE "not authenticated|no session|run .?wacli auth"; then
  if [ "$WACLI_PAIR" = "1" ] && [ "$WACLI_PAIR_MODE" = "qr" ]; then
    # QR pairing (one cycle): raw QR payloads ("2@...") print to stdout for an
    # external renderer. On success fall through to normal sync, no 2nd deploy.
    echo "[start] PAIRING by QR (one cycle) -- scan in WhatsApp > Linked devices"
    rm -f "$STORE/session.db" "$STORE/session.db-wal" "$STORE/session.db-shm" "$STORE/SESSION_REVOKED"
    wacli --store "$STORE" auth --qr-format text --history-days ${WACLI_PAIR_HISTORY_DAYS:-3} --idle-exit 60s || echo "[start] QR pairing cycle ended without approval"
    STATUS="$(wacli --store "$STORE" auth status 2>&1 || true)"
    echo "[start] auth status after QR: $STATUS"
    if echo "$STATUS" | grep -qiE "not authenticated|no session|run .?wacli auth"; then
      echo "[start] idling to avoid WhatsApp 429; redeploy to retry"
      exec tail -f /dev/null
    fi
    echo "[start] QR PAIRED"
  elif [ "$WACLI_PAIR" = "1" ] && [ -n "$WACLI_PAIR_PHONE" ]; then
    echo "[start] PAIRING (one cycle) $WACLI_PAIR_PHONE -- approve the code in WhatsApp > Linked devices"
    # a dead session left on the volume (phone logged the device out) makes
    # auth reuse it and stop with 401 instead of printing a code. Only reached
    # when auth status already says not authenticated: delete the dead
    # credentials (session.db) + revoked marker; the message store stays.
    echo "[start] clearing stale local session"
    rm -f "$STORE/session.db" "$STORE/session.db-wal" "$STORE/session.db-shm" "$STORE/SESSION_REVOKED"
    wacli --store "$STORE" auth --phone "$WACLI_PAIR_PHONE" || echo "[start] pairing cycle ended without approval"
    echo "[start] idling to avoid WhatsApp 429; set WACLI_PAIR=1 + redeploy to retry"
    exec tail -f /dev/null
  else
    echo "[start] not paired; idling (zero WhatsApp calls). Set WACLI_PAIR=1 + redeploy to pair."
    exec tail -f /dev/null
  fi
fi
{
  # ONLINE PULSE: WhatsApp warns "this device will log out" when a linked
  # device never shows as available (quiet mode). On every start, show as
  # online for WACLI_ONLINE_PULSE_SEC (default 90), then run quiet as usual.
  PULSE="${WACLI_ONLINE_PULSE_SEC:-90}"
  if [ "$PULSE" -gt 0 ] 2>/dev/null; then
    echo "[start] online pulse ${PULSE}s (presence normal)"
    timeout -s INT "$PULSE" wacli --store "$STORE" sync --follow --max-db-size 512MB \
      --presence-mode normal \
      --webhook "http://127.0.0.1:${PORT:-8080}/hook" \
      --webhook-secret "${WACLI_WEBHOOK_SECRET}" \
      --webhook-events message \
      --webhook-allow-private || true
    sleep 3
    if [ -f "$STORE/LOCK" ]; then
      kill -0 "$(cat "$STORE/LOCK" 2>/dev/null)" 2>/dev/null || rm -f "$STORE/LOCK" "$STORE/.send.sock"
    fi
    echo "[start] online pulse done"
  fi
  echo "[start] session found -> sync --follow (webhook -> shim /hook)"
  exec wacli --store "$STORE" sync --follow --max-db-size 512MB \
    --presence-mode quiet \
    --webhook "http://127.0.0.1:${PORT:-8080}/hook" \
    --webhook-secret "${WACLI_WEBHOOK_SECRET}" \
    --webhook-events message \
    --webhook-allow-private
}
