#!/bin/bash
# =============================================================================
# Point Nginx at the blue or the green app container. Runs as root, via sudo.
#
# Install:  sudo install -m 755 -o root -g root starter-switch.sh /usr/local/sbin/starter-switch
# Usage:    sudo starter-switch blue|green    send all traffic to that container
#           sudo starter-switch check         verify the setup, change nothing
#
# Why it exists: deploy.sh runs as the unprivileged deploy user, but changing
# Nginx needs root. sudoers allows exactly the three commands above and nothing
# else, so deploy.sh never gets to write Nginx config or choose an address.
#
# Safety:
#   - Refuses to switch to a container that doesn't answer /health with 200.
#   - Tests the config before reloading, then asks the RUNNING Nginx where it
#     sends traffic. A reload can fail silently and keep the old config.
#   - If anything fails, the previous target is put back.
# =============================================================================
set -euo pipefail
PATH=/usr/sbin:/usr/bin:/sbin:/bin; export PATH   # never trust the caller's PATH
umask 022

ACTIVE_FILE=/etc/nginx/starter-active.conf        # one line: server 127.0.0.1:PORT;
PROBE_URL=http://127.0.0.1:8099/                  # loopback-only server in site.conf
LOCK_FILE=/run/starter-switch.lock

die() { echo "starter-switch: ERROR: $*" >&2; exit 1; }
usage() { echo "usage: starter-switch blue|green|check" >&2; exit 2; }

[[ $# -eq 1 ]] || usage
case "$1" in
  blue)  port=8001 ;;
  green) port=8002 ;;
  check) port="" ;;
  *)     usage ;;
esac
[[ $EUID -eq 0 ]] || die "run as root (sudo)"

exec 9>"$LOCK_FILE"
flock -w 30 9 || die "another switch is still running"

# Prints "<status> <upstream address>" as reported by the running Nginx.
probe() {
  curl -q -s -o /dev/null --noproxy '*' --max-time 5 \
    -w '%{http_code} %header{x-starter-upstream}' "$PROBE_URL" || true
}

[[ -f "$ACTIVE_FILE" ]] || die "$ACTIVE_FILE is missing (see VPS guide, section 11.5)"

if [[ "$1" == "check" ]]; then
  nginx -t -q || die "the Nginx config is invalid"
  live="$(probe)"; live="${live##* }"
  [[ -n "$live" ]] || die "no answer from $PROBE_URL (is Nginx running with the current site.conf?)"
  grep -qxF "server $live;" "$ACTIVE_FILE" \
    || die "Nginx is using $live but $ACTIVE_FILE disagrees; run: sudo starter-switch blue|green"
  echo "starter-switch: OK, traffic goes to $live"
  exit 0
fi

curl -q -fsS -o /dev/null --noproxy '*' --max-time 5 "http://127.0.0.1:$port/health" \
  || die "$1 (port $port) is not healthy; traffic was not moved"

# From here on, finish or undo: don't stop halfway if the SSH session drops.
trap '' HUP INT TERM PIPE

# Write a temp file and rename it, so Nginx can never read half a file.
write_active() {
  local tmp
  tmp="$(mktemp /etc/nginx/.starter-active.XXXXXX)" || return 1
  if printf '%s\n' "$1" > "$tmp" && chmod 644 "$tmp" && mv -f "$tmp" "$ACTIVE_FILE"; then
    return 0
  fi
  rm -f "$tmp"
  return 1
}

apply() {
  local i
  nginx -t -q || return 1
  systemctl reload nginx || return 1
  for (( i = 0; i < 20; i++ )); do
    [[ "$(probe)" == "200 127.0.0.1:$port" ]] && return 0
    sleep 0.5
  done
  return 1
}

previous="$(cat "$ACTIVE_FILE")"
if write_active "server 127.0.0.1:$port;" && apply; then
  echo "starter-switch: traffic now goes to $1 (127.0.0.1:$port)"
  exit 0
fi

write_active "$previous" || die "switch failed AND $ACTIVE_FILE could not be restored; fix it by hand"
if nginx -t -q && systemctl reload nginx; then
  die "switch to $1 failed; previous target restored"
fi
die "switch to $1 failed; $ACTIVE_FILE is restored but Nginx did not reload (run: sudo nginx -t)"
