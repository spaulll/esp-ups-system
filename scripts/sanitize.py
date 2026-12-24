#!/usr/bin/env python3
"""
sanitize.py — detect & scrub embedded secrets from repo text files.

Replaces secrets with __PLACEHOLDER__ tokens; deploy scripts fill them
from .env at build/push time (see scripts/inject.py). Idempotent —
placeholders are never re-matched.

Usage:
  python3 scripts/sanitize.py             # gate: exit 0 = clean, 1 = secrets found
  python3 scripts/sanitize.py --clean     # scrub in place, then re-verify

Run before EVERY commit and before any push. Chainable:
  python3 scripts/sanitize.py && git commit ...
"""
import argparse
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKIP_DIRS = {".git", ".pio", "__pycache__", "artifacts", "node_modules", ".venv"}
SCAN_EXT = {".py", ".cpp", ".h", ".hpp", ".md", ".sh", ".ini", ".txt",
            ".service", ".env", ".json", ".yaml", ".yml", ".toml",
            ".conf", ".cfg"}
# Common extensionless config/build files worth scanning. `.env` itself is
# deliberately excluded (real values live only there, outside git); the
# template `.env.example` is skipped by policy.
SCAN_FILES = {".gitignore", ".dockerignore", "Dockerfile", "Containerfile",
              "Makefile", "Procfile", "Vagrantfile", "Jenkinsfile",
              "Rakefile", "Gemfile", "Brewfile", "Pipfile", "Caddyfile",
              "CODEOWNERS", "LICENSE", "NOTICE"}
# `.env.example` is a format template by policy — never holds real secrets.
SKIP_FILES = {".env.example", ".env"}

# (label, compiled regex, replacement) — specific rules BEFORE generic ones.
# NB: key names are split across concatenations so this file never matches
# itself; (?!__) keeps every rule idempotent (a __PLACEHOLDER__ never
# re-matches) and value classes exclude quotes so a trailing quote survives.
_SECRET_KEYS = ("NOTIFY_" + "TOKEN", "PI_" + "PASS", "WIFI_" + "PASS",
                "OTA_" + "PASSWORD", "WIFI_" + "SSID")
_QUOTED_KEYS = _SECRET_KEYS

RULES = [
    ("TG_BOT_TOKEN",   re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{30,}\b"), "__TG_BOT_TOKEN__"),
    # [^\s"]+ (not \S+) so a trailing quote is never swallowed.
    ("PVE_TOKEN",      re.compile("PVEAPI" + r"Token=[^\s\"]+"), "__PVE_TOKEN__"),
    ("UUID_SECRET",    re.compile(
        r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
        r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"), "__PVE_TOKEN_SECRET__"),
    # -? and (?!\d): group/supergroup ids (-100…, 13+ digits) scrub whole.
    ("TG_CHAT_ID",     re.compile(
        r'((?:TG_CHAT_ID|CHAT_ID)\s*=\s*["\']?)(-?\d{7,15})(?!\d)'),
        r"\g<1>__TG_CHAT_ID__"),
    ("TG_OWNER_ID",    re.compile(
        "(TG_" + r"OWNER_ID\s*=\s*[\"']?)(\d{5,15})(?!\d)"),
        r"\g<1>__TG_OWNER_ID__"),
    ("TG_PROXY",       re.compile(r"socks5h?://[^\s\"']+"), "__TG_PROXY__"),
    # Fully quoted values first (they may contain spaces)…
    *[(key + "_DQ", re.compile(r"((?:#define[ \t]+" + key + r"[ \t]+)|(?:\b" + key + r'[ \t]*=[ \t]*))"(?!__)[^"\n]+"'),
       r'\1"__' + key + '__"') for key in _QUOTED_KEYS],
    *[(key + "_SQ", re.compile(r"(\b" + key + r"[ \t]*=[ \t]*)'(?!__)[^'\n]+'"),
       r"\1'__" + key + "__'") for key in _QUOTED_KEYS],
    # …then unquoted env-style KEY=value (no spaces: code like `X = var` is
    # not a literal) and -DKEY=\"v\" build flags. (?!__|\$) skips
    # placeholders and shell references such as OTA_PASSWORD=$OTA_PASS.
    *[(key, re.compile(r"((?:(?<=-D)|\b)" + key + r"=\\?[\"']?)(?!__|\$)[^\s\"'\\;]+"),
       r"\g<1>__" + key + "__") for key in _SECRET_KEYS],
    ("SSHPASS_ARGV",   re.compile("(sshpass" + r"\s+-p\s*[\"']?)(?!__|\$)[^\s\"']+"),
     r"\g<1>__PI_PASS__"),
    ("WIFI_BSSID_HEX", re.compile(
        r"\{\s*0x[0-9A-Fa-f]{2}\s*(?:,\s*0x[0-9A-Fa-f]{2}\s*){5}\}"),
        "__WIFI_BSSID_BYTES__"),
    ("MAC",            re.compile(r"\b(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}\b"), "__MAC__"),
    ("NTFY_DDNS",      re.compile(r"\b[\w-]+\.duckdns\.org\b"), "__NTFY_DDNS_HOST__"),
    ("NOTIFY_TOKEN_Q", re.compile(r"((?:[?&])token=)(?!__)[^\s&\"']{8,}"), r"\1__NOTIFY_TOKEN__"),
]


def _git(*args):
    """Run git in ROOT; None when not a repo / git missing / command fails."""
    try:
        r = subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True,
                           timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 else None


def _scannable(p):
    if p.name in SKIP_FILES:
        return False
    # .env backups/variants (.env.bak, .env.local, .env~) hold real values.
    if p.name.startswith(".env"):
        return True
    return p.suffix in SCAN_EXT or p.name in SCAN_FILES


def iter_files():
    seen = set()
    for p in sorted(ROOT.rglob("*")):
        if any(part in SKIP_DIRS for part in p.relative_to(ROOT).parts):
            continue
        if p.is_file() and _scannable(p):
            seen.add(p)
            yield p
    # Every git-tracked file too, whatever its name (e.g. extensionless
    # pi/logrotate-ups-monitor).
    out = _git("ls-files", "-z")
    for rel in (out or b"").decode(errors="replace").split("\0"):
        if not rel:
            continue
        p = ROOT / rel
        if p in seen or p.name in SKIP_FILES or not p.is_file():
            continue
        if any(part in SKIP_DIRS for part in Path(rel).parts):
            continue
        seen.add(p)
        yield p


def iter_staged():
    """(path, text) for staged blobs — what `git commit` will really record."""
    out = _git("diff", "--cached", "--name-only", "-z", "--diff-filter=ACMR")
    for rel in (out or b"").decode(errors="replace").split("\0"):
        if not rel or Path(rel).name in SKIP_FILES:
            continue
        blob = _git("show", ":" + rel)
        if blob is None or b"\0" in blob:
            continue
        yield rel, blob.decode("utf-8", errors="replace")


def unpushed_patch():
    """Added lines of commits not on the upstream yet ('' if no upstream)."""
    if _git("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}") is None:
        return ""
    out = _git("log", "-p", "--format=", "--no-color", "@{u}..HEAD")
    if not out:
        return ""
    lines = []
    skip = False
    for ln in out.decode("utf-8", errors="replace").splitlines():
        if ln.startswith("+++ "):
            # Same skip-list as the tree/index scans (.env.example template).
            skip = Path(ln[4:].strip()).name in SKIP_FILES
        elif ln.startswith("+") and not skip:
            lines.append(ln[1:])
    return "\n".join(lines)


def scan(text):
    """Return {label: [line_numbers]} without printing any secret content."""
    hits = {}
    for label, rx, _repl in RULES:
        for m in rx.finditer(text):
            line = text.count("\n", 0, m.start()) + 1
            hits.setdefault(label, []).append(line)
    return hits


def clean(text):
    for _label, rx, repl in RULES:
        text = rx.sub(repl, text)
    return text


def _report(name, hits):
    detail = ", ".join(f"{k}:{len(v)}" for k, v in hits.items())
    print(f"{name}  [{detail}]")
    for label, lines in hits.items():
        print(f"    {label:15s} line(s) {','.join(map(str, lines[:8]))}"
              + (" …" if len(lines) > 8 else ""))
    return sum(len(v) for v in hits.values())


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--clean", action="store_true",
                    help="rewrite files in place (default: report only)")
    args = ap.parse_args()

    total = 0
    cleaned = []
    for path in iter_files():
        try:
            text = path.read_text()
        except UnicodeDecodeError:
            continue          # binary file
        except OSError as e:
            print(f"ERROR: cannot read {path.relative_to(ROOT)}: {e.strerror or e}")
            return 1

        hits = scan(text)
        if not hits:
            continue
        total += _report(str(path.relative_to(ROOT)), hits)
        if args.clean:
            path.write_text(clean(text))
            cleaned.append(path)

    # The working tree is not what gets committed/pushed: check the index
    # and unpushed commits too. --clean cannot fix these (re-stage, or
    # rewrite the commit), so they always block.
    blocked = 0
    for rel, text in iter_staged():
        hits = scan(text)
        if hits:
            blocked += _report(f"(staged) {rel}", hits)
    hits = scan(unpushed_patch())
    if hits:
        blocked += _report("(unpushed commits)", hits)

    if total and args.clean:
        # Rules are idempotent, so a re-scan must be empty. A hit here means
        # a broken rule — fail the gate rather than trust the scrub.
        residual = sum(len(scan(p.read_text())) for p in cleaned)
        if residual:
            print(f"\nERROR: {residual} occurrence(s) survived --clean — fix RULES.")
            return 1
        print(f"\nCLEANED: {total} occurrence(s) in the working tree.")

    if blocked:
        print(f"\nFOUND: {blocked} occurrence(s) in staged content / unpushed commits"
              " — COMMIT/PUSH BLOCKED.")
        print("Re-stage scrubbed files (git add), or amend/rewrite the unpushed commit.")
        return 1

    if total and not args.clean:
        print(f"\nFOUND: {total} occurrence(s) — COMMIT/PUSH BLOCKED until clean.")
        print("Run with --clean to scrub.")
        return 1

    print("Repo is clean — no secrets detected.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
