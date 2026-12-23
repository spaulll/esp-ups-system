"""Static contract checks for firmware paths without a hardware harness."""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MAIN = ROOT / "firmware" / "src" / "main.cpp"
PI = ROOT / "pi" / "ups-monitor.py"


def test_wan_probe_uses_tcp_443_not_dns_53():
    """WAN egress probe must not depend on commonly blocked/intercepted :53."""
    fw = MAIN.read_text()
    assert 'WAN_TARGET_1 = "8.8.8.8"' in fw
    assert 'WAN_TARGET_2 = "1.1.1.1"' in fw
    assert "const int   WAN_PORT     = 443;" in fw
    pi = PI.read_text()
    assert 'socket.create_connection(("8.8.8.8", 443)' in pi
    assert '("8.8.8.8", 53)' not in pi


def test_notify_query_percent_encodes_event_and_token():
    """URL-special chars in NOTIFY_TOKEN must survive Pi parse_qs()."""
    text = MAIN.read_text()
    assert "String urlEncode(const char* s)" in text
    assert '"?event=" + urlEncode(evt)' in text
    assert '"&token=" + urlEncode(NOTIFY_TOKEN)' in text
    assert '"&token=" + NOTIFY_TOKEN' not in text
    assert "out += '%';" in text
    assert 'HEX_DIGITS[c >> 4]' in text and 'HEX_DIGITS[c & 0x0F]' in text
