#!/usr/bin/env bash
# deploy-pi.sh — env-inject, push, install, verify (UPGRADE_PLAN §7.1)
#
# Usage: ./deploy/deploy-pi.sh [--dry-run]
#   --dry-run  run gates + inject only; nothing touches the Pi
#
# Idempotent: safe to run twice in a row (backup -> copy -> restart -> verify).
# The pushed ups-monitor.py is self-contained (creds embedded); the RAM copy in
# /dev/shm dies with this script. The Pi itself has no .env.
set -euo pipefail
cd "$(dirname "$0")/.."

DRY=0
if [ "${1:-}" = "--dry-run" ]; then DRY=1; fi

[ -f .env ] || { echo ".env missing — cp .env.example .env"; exit 1; }
ENV_ASSIGNMENTS=$(python3 scripts/load_env.py .env) || {
    echo "failed to parse .env safely"; exit 1;
}
eval "$ENV_ASSIGNMENTS"
PI="${PI_SSH:?set PI_SSH in .env}"
PASS="${PI_PASS:?set PI_PASS in .env}"

echo "==> 0. Gates: sanitize, stub check, clean tree"
if ! python3 scripts/sanitize.py >/dev/null; then
    echo "REFUSING: sanitize gate failed — run python3 scripts/sanitize.py"
    exit 1
fi

for f in pi/ups-monitor.py pi/ups-monitor.service pi/logrotate-ups-monitor; do
    if grep -q "__STUB__" "$f"; then
        echo "REFUSING: $f is a Phase-0 stub (real code lands in Phase 2)."
        exit 1
    fi
done

if [ "$DRY" -eq 0 ] && [ -n "$(git status --porcelain)" ]; then
    echo "REFUSING: dirty git tree — commit first so the tag matches the code."
    exit 1
fi

SSH() { SSHPASS="$PASS" sshpass -e ssh "$@"; }
SCP() { SSHPASS="$PASS" sshpass -e scp "$@"; }
# Run the WHOLE command chain as root over non-interactive SSH: pipe the
# password on stdin (never in an argv string) and safely single-quote the
# remote command with printf %q. sudo reads the password, then bash -c runs.
SUDO() {
    printf '%s\n' "$PASS" | SSH "$PI" \
        "sudo -S -p '' bash -c $(printf '%q' "$*")"
}

STAMP=$(date +%Y%m%d-%H%M%S)
TMP=""
RMTMP=""
cleanup() {
    local rc=$?
    trap - EXIT
    if [ -n "$TMP" ] && [ -d "$TMP" ]; then
        rm -rf -- "$TMP" || true
    fi
    if [ -n "$RMTMP" ]; then
        SSH "$PI" "rm -rf -- $(printf '%q' "$RMTMP")" >/dev/null 2>&1 || true
    fi
    exit "$rc"
}
trap cleanup EXIT
TMP=$(mktemp -d /dev/shm/ups-pi-XXXXX)

echo "==> 1. Inject env -> self-contained RAM copy (creds embedded, never on disk here)"
# Export parsed values only in this subshell so inject.py sees them while
# later ssh/scp/git children inherit no credentials from .env.
(umask 077; set -a; eval "$ENV_ASSIGNMENTS"; \
    python3 scripts/inject.py pi/ups-monitor.py > "$TMP/ups-monitor.py")
unset ENV_ASSIGNMENTS

if [ "$DRY" -eq 1 ]; then
    echo "dry-run OK: injected $(wc -l < "$TMP/ups-monitor.py") lines; no changes made."
    exit 0
fi

command -v sshpass >/dev/null || { echo "sshpass not installed"; exit 1; }

echo "==> 2. Remote private temp dir + backup"
RMTMP=$(SSH "$PI" 'umask 077 && mktemp -d /tmp/ups-pi-deploy.XXXXXX')
if [[ ! "$RMTMP" =~ ^/tmp/ups-pi-deploy\.[A-Za-z0-9]+$ ]]; then
    echo "REFUSING: unexpected remote temp dir"
    RMTMP=""   # unvalidated path must never reach cleanup's rm -rf
    exit 1
fi
SUDO "install -d -o root -g root -m 700 \
    /var/backups/ups-monitor /var/backups/ups-monitor/$STAMP && \
  if [ -f /usr/local/bin/ups-monitor.py ]; then \
    install -o root -g root -m 600 /usr/local/bin/ups-monitor.py \
      /var/backups/ups-monitor/$STAMP/ups-monitor.py; \
  fi && \
  if [ -f /etc/systemd/system/ups-monitor.service ]; then \
    install -o root -g root -m 600 /etc/systemd/system/ups-monitor.service \
      /var/backups/ups-monitor/$STAMP/ups-monitor.service; \
  fi && \
  echo backup OK"

echo "==> 3. Push code (self-contained) + service + logrotate"
SCP "$TMP/ups-monitor.py"     "$PI:$RMTMP/ups-monitor.py"
SCP pi/ups-monitor.service    "$PI:$RMTMP/ups-monitor.service"
SCP pi/logrotate-ups-monitor  "$PI:$RMTMP/logrotate-ups-monitor"

echo "==> 4. Install + restart + verify"
SUDO "install -d -o root -g root -m 700 /var/lib/ups-monitor && \
  install -o root -g root -m 700 $RMTMP/ups-monitor.py /usr/local/bin/ups-monitor.py && \
  install -o root -g root -m 644 $RMTMP/ups-monitor.service /etc/systemd/system/ups-monitor.service && \
  install -o root -g root -m 644 $RMTMP/logrotate-ups-monitor /etc/logrotate.d/ups-monitor && \
  systemctl daemon-reload && systemctl restart ups-monitor && sleep 5 && \
  systemctl is-active ups-monitor && journalctl -u ups-monitor -n 10 --no-pager"

TAG="pi-$(date +%Y%m%d-%H%M%S)"
git rev-parse -q --verify "refs/tags/$TAG" >/dev/null || git tag "$TAG"
echo "tagged $TAG"
echo "Deploy OK — /status from Telegram is the human check."
