#!/usr/bin/env python3
"""Safely parse a KEY=VALUE .env file into shell assignment statements.

Never executes or expands shell syntax from the file: values containing
`$`, backticks, apostrophes, spaces or `#` are preserved literally and
emitted single-quoted via shlex.quote for `eval` by the caller.

Assignments are deliberately *not* exported. Deploy scripts eval them as
shell variables and export them only to the short-lived step that needs them
(the `inject.py` subshell, or solely `OTA_PASSWORD` to the `pio` upload
process), so other child processes (ssh/scp/curl) do not inherit credentials
they do not need.

Usage:  eval "$(python3 scripts/load_env.py .env)"
"""
import re
import shlex
import sys

LINE_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$")


def _strip_inline_comment(text, start_is_value=False):
    """Strip an unquoted ` #...` comment; keep `#` inside values like abc#1.

    start_is_value: the value began right after `=` (KEY=#abc), so a `#`
    at position 0 is part of the value, not a comment.
    """
    for i, ch in enumerate(text):
        if ch != "#":
            continue
        if i == 0 and not start_is_value:
            return ""
        if i > 0 and text[i - 1].isspace():
            return text[:i]
    return text


def _parse_quoted(text, quote):
    """Parse a well-formed quoted value; return (value, rest) or None."""
    out = []
    i = 1
    escaped = False
    while i < len(text):
        ch = text[i]
        if quote == '"' and escaped:
            if ch in ('"', "\\"):
                out.append(ch)
            else:
                out.append("\\")
                out.append(ch)
            escaped = False
        elif quote == '"' and ch == "\\":
            escaped = True
        elif ch == quote:
            return "".join(out), text[i + 1:]
        else:
            out.append(ch)
        i += 1
    return None


def _parse_value(raw):
    s = raw.lstrip()
    if s == "":
        return ""
    if s[0] in ('"', "'"):
        parsed = _parse_quoted(s, s[0])
        if parsed is None:
            raise ValueError("unterminated quoted value")
        value, tail = parsed
        tail_nows = tail.lstrip()
        if tail_nows == "" or (tail_nows.startswith("#") and tail[:1].isspace()):
            return value
        raise ValueError("unexpected text after closing quote")
    value = _strip_inline_comment(s, start_is_value=(s == raw)).rstrip()
    return value


def parse_env(text):
    if "\x00" in text:
        raise ValueError("NUL byte in .env")
    text = text.lstrip("\ufeff")
    values = {}
    for lineno, line in enumerate(text.splitlines(), 1):
        line = line.rstrip("\r")
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        m = LINE_RE.match(line)
        if not m:
            raise ValueError(f"malformed .env line {lineno}")
        try:
            values[m.group(1)] = _parse_value(m.group(2))
        except ValueError as e:
            # Name the key/line only — never echo the (secret) value.
            raise ValueError(f"line {lineno} ({m.group(1)}): {e}") from None
    return values


def render_assignments(values):
    return "\n".join(f"{key}={shlex.quote(val)}"
                     for key, val in values.items())


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    path = argv[0] if argv else ".env"
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
        values = parse_env(text)
    except OSError as e:
        print(f"load_env: cannot read {path}: {e.strerror or e}",
              file=sys.stderr)
        return 1
    except ValueError as e:
        print(f"load_env: {e}", file=sys.stderr)
        return 1
    except Exception as e:
        print(f"load_env: failed to parse {path} ({type(e).__name__})",
              file=sys.stderr)
        return 1
    rendered = render_assignments(values)
    if rendered:
        sys.stdout.write(rendered)
        sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
