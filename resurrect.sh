#!/bin/sh
# HoloCI fast resurrection -- holoci-death root-cause repair, 2026-12-21.
#
# Root cause (EVIDENCE: the operator's repair record): the
# daemon's systemd unit lives only in the ephemeral rootfs
# (/etc/systemd/system). A VM replacement provisions a fresh rootfs --
# new machine-id, new journal, wtmp from scratch -- and holoci.service
# simply does not exist on the new instance. Nothing in persistent
# storage brought it back; the 2h holoci-watch was the only resurrection
# path (and was disabled during the ~60h Dec 13 death).
#
# This script is the persistent resurrection path. It lives in the
# workspace (survives replacement) and is run every 10 minutes by the
# holoci-resurrect cron job (a scheduler job defined in persistent storage),
# whose definition also lives in persistent storage. The 2h holoci-watch
# remains the second line (heartbeat/storm/stall-tripwire checks).
#
# Semantics, in order:
#   1. PAUSE GATE FIRST: while PAUSED.json stands in ANY form (valid,
#      malformed, unreadable, broken symlink) the daemon is deliberately
#      held down -- log HELD, start nothing, exit 0. Resurrecting into a
#      deliberate pause is a fault; this gate is the same canonical
#      github_pause_gate the unit and install.sh use.
#   2. Service active -> quiet OK (state file updated, no log spam).
#   3. Service inactive or unit missing -> capture last_poll BEFORE
#      reinstall (watch wiring), reinstall via install.sh with the
#      AUTHLESS proxy form (the shell env's token-bearing proxy URL is
#      bound to a dead exec session; proven 2026-12-21), verify active,
#      log RESURRECTED, and record the death in the repeat-failure
#      registry keyed holoci-death:<last_poll> (the registry dedupes by
#      event_id, so the watch recording the same death counts once).
#
# Verdict is one line on stdout: OK | HELD | RESURRECTED ... | FAILED ...
#
# Gen-2 seam (2026-12-22; evidence in the operator's record):
# death recording goes through death_record.py. A death cured within
# the 1200s stall bound is ledgered and held as a pending note; it
# enters the repeat-failure registry only if the cure is never
# confirmed by a fresh poll, the daemon dies again first, the cure
# exceeded the bound, or the reinstall failed. Uncured deaths count
# exactly as they did under the gen-1 wiring (same detail/event_id).
set -u
H=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
LOG="$H/resurrect.log"
STATE="$H/resurrect-state.json"
NOW=$(date -u +%Y-%m-%dT%H:%M:%SZ)
NOW_EPOCH=$(date -u +%s)

# Run the recording seam; log its verdict unless it is NOTHING.
# A seam failure is named in the log, never hidden, and never
# allowed to fail the resurrection itself.
death_record() {
  OUT=$(/usr/bin/python3 "$H/death_record.py" "$@" --now "$NOW_EPOCH" 2>&1) \
    || OUT="death-record seam FAILED ($*): $OUT"
  case "$OUT" in
    NOTHING) ;;
    *) echo "$NOW $OUT" >> "$LOG" ;;
  esac
}

write_state() {
  /usr/bin/python3 - "$STATE" "$NOW" "$1" <<'PYEOF'
import json, os, sys
path, now, verdict = sys.argv[1], sys.argv[2], sys.argv[3]
tmp = f"{path}.tmp.{os.getpid()}"
with open(tmp, "w") as f:
    json.dump({"last_check": now, "verdict": verdict}, f)
os.replace(tmp, path)
PYEOF
}

# 1. Pause gate first (exit 3 = marker standing in any form).
if ! /usr/bin/python3 "$H/github_pause_gate.py" --marker "$H/PAUSED.json" \
      --caller holoci-resurrect >/dev/null 2>&1; then
  echo "$NOW HELD pause marker standing; daemon not started" >> "$LOG"
  write_state "HELD"
  echo "HELD"
  exit 0
fi

# 2. Alive?
if systemctl is-active --quiet holoci.service; then
  death_record tick-ok
  write_state "OK"
  echo "OK"
  exit 0
fi

# 3. Resurrect. A standing pending note means the previous cure was
# never confirmed and the daemon is down again: record that death
# before handling this one.
death_record down
LASTPOLL=$(/usr/bin/python3 -c "
import json
try:
    _s = json.load(open('$H/state.json'))
    print(next(iter(_s['repos'].values()))['last_poll'])
except Exception:
    print('unreadable')
" 2>/dev/null)
echo "$NOW DOWN last_poll=$LASTPOLL; reinstalling" >> "$LOG"
if [ -n "${HOLOCI_EGRESS_PROXY:-}" ]; then
  env https_proxy="$HOLOCI_EGRESS_PROXY" \
      HTTPS_PROXY="$HOLOCI_EGRESS_PROXY" \
      sh "$H/install.sh" >> "$LOG" 2>&1
else
  sh "$H/install.sh" >> "$LOG" 2>&1
fi
RC=$?
if systemctl is-active --quiet holoci.service; then
  echo "$NOW RESURRECTED last_poll_before=$LASTPOLL install_rc=$RC" >> "$LOG"
  write_state "RESURRECTED"
  death_record cured --last-poll "$LASTPOLL"
  echo "RESURRECTED last_poll_before=$LASTPOLL"
  exit 0
fi
death_record failed --last-poll "$LASTPOLL"
echo "$NOW FAILED install_rc=$RC last_poll_before=$LASTPOLL" >> "$LOG"
write_state "FAILED"
echo "FAILED install_rc=$RC"
exit 1
