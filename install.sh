#!/bin/sh
# Install/refresh holoci.service from the durable workspace copy.
# Substitutes the egress-proxy URL from the CURRENT shell env into the
# /etc copy only; the workspace copy keeps the @PROXY_URL@ placeholder.
#
# PAUSE GATE FIRST (2026-12-13 economy swap): while PAUSED.json stands
# in any form -- valid, malformed, unreadable, broken symlink -- this
# script refuses before touching systemd: no install, no enable, no
# restart, no network. Any gate error also refuses (fail closed).
# Lifting the marker is the operator's explicit act, never this script's.
# Env cure (2026-12-13): the canonical marker and the gate script are
# fixed paths -- HOLOCI_PAUSE_GATE is ignored, and HOLOCI_PAUSE_MARKER
# can only TIGHTEN (an additional marker that must also be absent,
# which is how the synthetic test drives a refusal); no env value can
# clear a standing canonical marker.
set -e
H=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
MARKER="$H/PAUSED.json"
GATE="$H/github_pause_gate.py"
if [ -n "${HOLOCI_PAUSE_MARKER:-}" ] && [ "$HOLOCI_PAUSE_MARKER" != "$MARKER" ]; then
  if ! /usr/bin/python3 "$GATE" --marker "$HOLOCI_PAUSE_MARKER" --caller holoci-install.sh; then
    echo "holoci install REFUSED: additional pause marker standing or gate failed ($HOLOCI_PAUSE_MARKER); daemon not started" >&2
    exit 3
  fi
fi
if ! /usr/bin/python3 "$GATE" --marker "$MARKER" --caller holoci-install.sh; then
  echo "holoci install REFUSED: pause marker standing or gate failed ($MARKER); daemon not started" >&2
  exit 3
fi
PROXY="${https_proxy:-${HTTPS_PROXY:-}}"
if [ -z "$PROXY" ]; then
  echo "no proxy in env; installing without proxy lines" >&2
fi
sed -e "s|@PROXY_URL@|${PROXY}|g" -e "s|@HOLOCI_DIR@|${H}|g" "$H/holoci.service" \
  > /etc/systemd/system/holoci.service
chmod 600 /etc/systemd/system/holoci.service
systemctl daemon-reload
systemctl enable holoci.service
systemctl restart holoci.service
systemctl is-active holoci.service
