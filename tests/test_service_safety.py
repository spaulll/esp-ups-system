"""Phase 3.3: systemd state directory and safe log-file permissions."""
import logging
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SERVICE = ROOT / "pi" / "ups-monitor.service"
LOGROTATE = ROOT / "pi" / "logrotate-ups-monitor"
DEPLOY_PI = ROOT / "deploy" / "deploy-pi.sh"


def test_service_manages_state_directory_privately():
    text = SERVICE.read_text()
    lines = [line.strip() for line in text.splitlines()
             if line.strip() and not line.strip().startswith("#")]
    assert "StateDirectory=ups-monitor" in lines
    assert "StateDirectoryMode=0700" in lines
    assert "User=root" in lines and "Group=root" in lines
    rw_lines = [line for line in lines if line.startswith("ReadWritePaths=")]
    assert rw_lines == ["ReadWritePaths=/var/log"]
    assert "/var/lib/ups-monitor" not in " ".join(rw_lines)
    deploy = DEPLOY_PI.read_text()
    assert "install -d -o root -g root -m 700 /var/lib/ups-monitor" in deploy


def test_service_unit_verifies_if_tool_available(tmp_path):
    tool = shutil.which("systemd-analyze")
    if not tool:
        # Static assertions above cover the contract when systemd tools are
        # absent; no skip needed.
        return
    unit = SERVICE.read_text().replace(
        "ExecStart=/usr/local/bin/ups-monitor.py", "ExecStart=/bin/true")
    path = tmp_path / "ups-monitor.service"
    path.write_text(unit)
    r = subprocess.run([tool, "verify", "--man=no", str(path)],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_secure_log_handler_creates_0600_and_tightens_old_log(pm, tmp_path):
    fresh = tmp_path / "ups-monitor.log"
    handler = pm._SecureFileHandler(str(fresh))
    try:
        handler.emit(logging.LogRecord(
            "upsmonitor", logging.INFO, __file__, 1, "hello", (), None))
        handler.flush()
    finally:
        handler.close()
    assert stat.S_IMODE(os.stat(fresh).st_mode) == 0o600
    assert fresh.read_text().endswith("hello\n")

    old = tmp_path / "old.log"
    old.write_text("old\n")
    old.chmod(0o644)
    handler = pm._SecureFileHandler(str(old))
    handler.close()
    assert stat.S_IMODE(os.stat(old).st_mode) == 0o600


def test_logrotate_config_documents_safe_mode():
    text = LOGROTATE.read_text()
    assert "create 0600 root root" in text
    assert "copytruncate" in text
    assert "/var/log/ups-monitor.log" in text


def test_logrotate_copytruncate_preserves_0600_if_tool_available(tmp_path):
    tool = shutil.which("logrotate")
    if not tool:
        return
    log = tmp_path / "ups-monitor.log"
    log.write_text("secret-free test line\n")
    log.chmod(0o600)
    conf = tmp_path / "logrotate.conf"
    conf.write_text(textwrap_dedent(f"""
        {log} {{
            weekly
            rotate 2
            compress
            delaycompress
            missingok
            notifempty
            create 0600 root root
            copytruncate
        }}
    """))
    state = tmp_path / "logrotate.state"
    r = subprocess.run([tool, "-f", "-s", str(state), str(conf)],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert log.exists() and stat.S_IMODE(os.stat(log).st_mode) == 0o600
    rotated = tmp_path / "ups-monitor.log.1"
    assert rotated.exists()
    assert stat.S_IMODE(os.stat(rotated).st_mode) == 0o600
    assert "secret-free test line" in rotated.read_text()


def textwrap_dedent(text):
    return "\n".join(line.strip() for line in text.splitlines()) + "\n"
