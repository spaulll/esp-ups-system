"""Static contract checks for firmware paths without a hardware harness."""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MAIN = ROOT / "firmware" / "src" / "main.cpp"


def test_notify_query_percent_encodes_event_and_token():
    """URL-special chars in NOTIFY_TOKEN must survive Pi parse_qs()."""
    text = MAIN.read_text()
    assert "String urlEncode(const char* s)" in text
    assert '"?event=" + urlEncode(evt)' in text
    assert '"&token=" + urlEncode(NOTIFY_TOKEN)' in text
    assert '"&token=" + NOTIFY_TOKEN' not in text
    assert "out += '%';" in text
    assert 'HEX_DIGITS[c >> 4]' in text and 'HEX_DIGITS[c & 0x0F]' in text
