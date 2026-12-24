# AGENTS.md

## What this repo is

Homelab UPS monitor (Proxmox + ESP32 + Raspberry Pi), being rebuilt as **v2**.
`UPGRADE_PLAN.md` is the source of truth for scope, phased TODOs, acceptance
gates, and locked architecture decisions (Appendix A/B). Read it before any work.

- Branches: `main` (default — all v2 work happens here) and `legacy` (frozen
  sanitized v1 snapshot: `main.cpp`, `ups-monitor.py`, `README.md` = v1 system doc).
- v1 code is inspiration only. v2 code lives in `firmware/`, `pi/`, `deploy/`,
  `hardware/`, `tests/`, and `proxmox/` (the node's shutdown agent, an exact
  copy of `/usr/local/bin/shutdown-webhook.py` + its unit; no deploy script).
- History restart was deliberate: the old repo was deleted because v1 committed
  real secrets. Run `scripts/sanitize.py` before EVERY commit — placeholders
  only, never real credentials.

## Secrets — non-negotiable

- Sources contain `__PLACEHOLDER__` tokens only. Real values live **only** in
  `.env` (chmod 600, git-ignored; template `.env.example`; doesn't exist until created).
- **Always run `python3 scripts/sanitize.py` before every commit AND before any
  push** — including routine ones the user asks for casually. It is a real
  gate: exit 0 = safe, exit 1 = secrets found, commit/push must not proceed.
  `--clean` scrubs in place and exits 0 only after re-verifying the scrub.
  Chain it: `python3 scripts/sanitize.py && git commit ...`
- `scripts/inject.py <file> [--inplace]` fills tokens from env at deploy time —
  deploy scripts write injected copies to `/dev/shm` and delete them on exit.
  Cred-embedded code or `firmware.bin` is **never persisted on this machine**.
- `scripts/load_env.py` parses `.env` without shell evaluation; deploy scripts
  eval non-exported shell vars and export values only to the short-lived step
  that needs them (the `inject.py` subshell, and solely `OTA_PASSWORD` to the
  `pio` upload process). Never `source`/`. ./.env`.
- Targets receive creds **embedded in the code itself**: the Pi's pushed
  `ups-monitor.py` is self-contained (no `.env`, no `EnvironmentFile` on the Pi);
  firmware gets creds at compile time. Pi deploy uses `sshpass -e` (`SSHPASS`),
  sudo password on stdin, root:root `0700` monitor, `0700`/`0600` backups,
  `/var/lib/ups-monitor` `0700`, log `0600`.
- Adding a new secret type: add a `RULES` entry in `scripts/sanitize.py` + a
  matching key in `.env.example`. Gotchas already paid for: regexes must not
  match their own source (build patterns via concatenation), quoted-string
  rules need `(?!__)` to stay idempotent, value patterns must not swallow
  trailing quotes, `.env.example` is skip-listed by name.

## Architecture invariants (do not regress)

- **Mains is sensed by an optocoupler on GPIO 13 / D13 (active-LOW, 3s stable).**
  Never detect mains via network reachability — v1's TCP probe of the extender
  was the root cause of constant fake powercut alerts.
- ESP32 is the autonomy authority (countdowns, shutdown, WOL); the Pi is control
  plane only (Telegram/ntfy, event reconciliation, no state mutation).
- Event flow: ESP32 event ledger (seq + `GET /events?since=N`) → Pi reconciler;
  webhooks are fast-path nudges carrying `&seq=`, auth'd by shared token.
- Locked timings (see `UPGRADE_PLAN.md` Appendix B): 5-min mains delay
  (`/mainsdelay` 1–720, `reset` → 5), 10-min WAN (`/wantimeout` 5–120,
  `reset` → 10); 60s mains real-return proof pauses the countdown; 3-min
  adaptive re-shutdown delay within 1h of a completed wake; WAN double-check
  handshake = 60s suspect + Pi confirm/60s ESP auto-confirm + 30s restore
  sustain; restore = 30s settle → WOL → ping + TCP :8006 every 15s → re-WOL
  after 120s (initial + max 5 re-sends = 6 bursts); wake flutter strict mode =
  5 min continuous mains / abort after 10s down. Manual `/off`/`/on` semantics match v1.

## Live environment (v1 still in production)

- Pi `pi@192.168.0.169` — deploy auth is `sshpass -e` (`SSHPASS`) with `PI_PASS` from `.env`.
- ESP32 `192.168.0.178` (OTA), Proxmox `192.168.0.50` (agent `:9999`, API `:8006`).
- Never OTA the ESP32 mid-incident: `scripts/ota_preflight.py` pre-flight in
  `deploy/ota-esp32.sh` must pass (reachable, clean idle v2 state; malformed
  JSON fails closed; legacy missing v2 fields prints a limited-preflight warning).

## Commands

- `python3 scripts/sanitize.py [--clean]` — secret scan/scrub (whole repo).
- `python3 scripts/load_env.py .env` — safe `.env` parser (never shell-source `.env`).
- `python3 scripts/inject.py <file> [--inplace]` — run with parsed values
  exported only for that command, e.g.
  `(set -a; eval "$(python3 scripts/load_env.py .env)"; python3 scripts/inject.py <file>)`.
- `python3 -m py_compile pi/ups-monitor.py scripts/*.py proxmox/*.py` — quick syntax check.
- `python3 -m pytest -q` — full Pi/deploy/service/sanitize test suite.
- `bash -n deploy/*.sh` — shell syntax check.
- Deploy (only with explicit approval): `deploy/deploy-pi.sh` (supports
  `--dry-run`) and `deploy/ota-esp32.sh`; OTA pre-flight helper is
  `scripts/ota_preflight.py`.

## Conventions

- Personal repo: **short commit messages**, no essays.
- ESP32 target is PlatformIO (`pio run -d firmware`); Pi is plain python3.
