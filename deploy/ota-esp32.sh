#!/usr/bin/env bash
# ota-esp32.sh — env-inject, build in RAM, OTA, verify (UPGRADE_PLAN §7.2)
#
# Usage: ./deploy/ota-esp32.sh
#
# firmware.bin embeds WiFi/OTA creds — built only inside /dev/shm, never
# archived on this machine. Rollback = git checkout <old tag> + re-run.
set -euo pipefail
cd "$(dirname "$0")/.."
if [ "$#" -ne 0 ]; then echo "usage: $0   (takes no arguments)" >&2; exit 2; fi

[ -f .env ] || { echo ".env missing — cp .env.example .env"; exit 1; }
ENV_ASSIGNMENTS=$(python3 scripts/load_env.py .env) || {
    echo "failed to parse .env safely"; exit 1;
}
eval "$ENV_ASSIGNMENTS"
ESP="${ESP32_IP:?set ESP32_IP in .env}"
OTA_PASS="${OTA_PASSWORD:?set OTA_PASSWORD in .env}"

echo "==> 0. Gates: sanitize, stub check, fw version, clean tree"
if ! python3 scripts/sanitize.py >/dev/null; then
    echo "REFUSING: sanitize gate failed — run python3 scripts/sanitize.py"
    exit 1
fi

if grep -q "__STUB__" firmware/src/main.cpp; then
    echo "REFUSING: firmware is a Phase-0 stub (real fw lands in Phase 1)."
    exit 1
fi

FW=$(grep -oP 'FW_VERSION\s*=\s*"\K[^"]+' firmware/src/main.cpp) || {
    echo "FW_VERSION not found in firmware/src/main.cpp"; exit 1;
}

if [ -n "$(git status --porcelain)" ]; then
    echo "REFUSING: dirty git tree — commit first so the tag matches the code."
    exit 1
fi

command -v pio >/dev/null || { echo "pio (PlatformIO CLI) not installed"; exit 1; }

TMP=$(mktemp -d /dev/shm/ups-fw-XXXXX); trap 'rm -rf "$TMP"' EXIT

echo "==> 1. Copy project to RAM + inject env"
cp -r firmware "$TMP/firmware"
(umask 077; set -a; eval "$ENV_ASSIGNMENTS"; \
    python3 scripts/inject.py "$TMP/firmware/src/main.cpp" --inplace)
chmod 600 "$TMP/firmware/src/main.cpp"
unset ENV_ASSIGNMENTS

echo "==> 2. Build V$FW"
pio run -d "$TMP/firmware"

echo "==> 3. Pre-flight: reachable + idle (never OTA mid-incident)"
curl -sf -m 5 "http://$ESP/state" -o "$TMP/state.json"
python3 scripts/ota_preflight.py "$TMP/state.json"

echo "==> 4. OTA push"
# platformio.ini uses the custom in-process uploader (ota_upload.py):
# OTA_PASSWORD is read from env inside that Python process and passed straight
# to espota.serve() — never on a command line or in upload logs.
OTA_PASSWORD=$OTA_PASS pio run -d "$TMP/firmware" -t upload --upload-port "$ESP"

echo "==> 5. Verify"
# Retry for ~60s: WiFi rejoin after the OTA reboot can take a while. The
# uptime check proves a reboot really happened (a not-bumped FW_VERSION on
# the old image must not pass as "verified").
GOT=""
for _ in $(seq 1 12); do
    sleep 5
    if curl -sf -m 8 "http://$ESP/state" -o "$TMP/state2.json"; then
        GOT=$(python3 -c 'import json,sys
s=json.load(open(sys.argv[1]))
up=s.get("espUptimeMs")
print(s.get("fw","?") if isinstance(up,int) and up < 180000 else "no-reboot")' "$TMP/state2.json" 2>/dev/null || echo "?")
        [ "$GOT" = "$FW" ] && break
    fi
done
if [ "$GOT" = "$FW" ]; then
    TAG="esp-$(date +%Y%m%d-%H%M%S)"
    git rev-parse -q --verify "refs/tags/$TAG" >/dev/null || git tag "$TAG"
    echo "tagged $TAG"
    echo "OTA verified"
else
    echo "MISMATCH (got ${GOT:-no answer})"; exit 1
fi
