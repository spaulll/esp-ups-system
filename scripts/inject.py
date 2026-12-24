#!/usr/bin/env python3
"""
inject.py — fill __PLACEHOLDER__ tokens from environment variables.

Used by deploy scripts: parse .env with scripts/load_env.py into plain shell
variables, export them only inside a short-lived subshell around this
command, and pipe a source file through it — pushing the result straight to
the target (or building from it inside /dev/shm). The cred-embedded output is
NEVER written to persistent disk here.

Usage:
  (set -a; eval "$(python3 scripts/load_env.py .env)"; \
      python3 scripts/inject.py pi/ups-monitor.py > /dev/shm/out.py)
  python3 scripts/inject.py /dev/shm/fw/src/main.cpp --inplace

Exits non-zero if any placeholder has no (non-empty, for required keys)
matching env var, or a value that is unsafe inside a string literal.
"""
import os
import re
import sys

TOKEN_RX = re.compile(r"__([A-Z0-9_]+)__(?!_)")  # won't match ___X___ oddities
# Keys whose empty value is a valid configuration (feature disabled).
OPTIONAL_EMPTY = {"TG_OWNER_ID", "TG_PROXY"}


def fill(text):
    def repl(m):
        return os.environ.get(m.group(1), m.group(0))
    return TOKEN_RX.sub(repl, text)


def main():
    args = [a for a in sys.argv[1:] if a != "--inplace"]
    inplace = "--inplace" in sys.argv
    if not args:
        print("usage: inject.py <file> [--inplace]", file=sys.stderr)
        return 2

    path = args[0]
    text = open(path).read()

    # Check placeholders against the source, not the substituted output: a
    # legitimate env value may itself contain a token-shaped substring.
    names = set(TOKEN_RX.findall(text))
    # An empty value is as bad as a missing one (empty NOTIFY_TOKEN = open
    # webhook, empty WIFI_PASS = firmware that never rejoins WiFi), except
    # for keys that are optional by design.
    missing = sorted(n for n in names
                     if os.environ.get(n, "") == "" and n not in OPTIONAL_EMPTY)
    if missing:
        print("UNFILLED PLACEHOLDERS: " + ", ".join(missing), file=sys.stderr)
        return 1
    # Every placeholder sits inside a "..." string literal (C and Python):
    # a quote, backslash or control char would break the build or silently
    # change the value through escape processing.
    unsafe = sorted(n for n in names
                    if any(c in '"\\' or ord(c) < 32 or ord(c) == 127
                           for c in os.environ.get(n, "")))
    if unsafe:
        print("UNSAFE VALUE (contains quote, backslash or control char): "
              + ", ".join(unsafe), file=sys.stderr)
        return 1

    out = fill(text)

    if inplace:
        open(path, "w").write(out)
    else:
        sys.stdout.write(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
