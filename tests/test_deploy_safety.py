"""Phase 3.2 / 3.4: deploy permission, temp and credential-handling safety."""
import glob
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
DEPLOY_PI = ROOT / "deploy" / "deploy-pi.sh"
DEPLOY_OTA = ROOT / "deploy" / "ota-esp32.sh"
LOAD_ENV = ROOT / "scripts" / "load_env.py"
SAFE_PATH = "/usr/local/bin:/usr/bin:/bin"


def _fw_version():
    import re
    text = (ROOT / "firmware" / "src" / "main.cpp").read_text()
    return re.search(r'FW_VERSION\s*=\s*"([^"]+)"', text).group(1)


def _load_env_module():
    spec = importlib.util.spec_from_file_location("load_env_test", LOAD_ENV)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_load_env_preserves_values_without_shell_expansion():
    mod = _load_env_module()
    text = "\n".join([
        "PLAIN=hello world # trailing comment",
        "HASH=abc#keep",
        "EMPTY=   # blank",
        "export EXPORTED=ok",
        "SINGLE='a $HOME `id` $(touch pwned)'",
        'DOUBLE="a \\"quoted\\" \\\\ value" # c',
        "PASS=pa's$word`id`$(touch pwned)",
    ]) + "\n"
    values = mod.parse_env(text)
    assert values["PLAIN"] == "hello world"
    assert values["HASH"] == "abc#keep"
    assert values["EMPTY"] == ""
    assert values["EXPORTED"] == "ok"
    assert values["SINGLE"] == "a $HOME `id` $(touch pwned)"
    assert values["DOUBLE"] == 'a "quoted" \\ value'
    assert values["PASS"] == "pa's$word`id`$(touch pwned)"


def test_rendered_assignments_eval_literally_in_bash(tmp_path):
    mod = _load_env_module()
    marker = tmp_path / "pwned"
    tricky = f"pa's$word`touch {marker}`$(touch {marker})#keep"
    spaces = "a b ' c \" d # e"
    rendered = mod.render_assignments({
        "TRICKY": tricky,
        "SPACES": spaces,
        "EMPTY": "",
    })
    assert "export " not in rendered
    script = rendered + '\nprintf "%s\\n%s\\n" "$TRICKY" "$SPACES"\n'
    r = subprocess.run(["bash", "-c", script], cwd=str(tmp_path),
                       capture_output=True, text=True,
                       env={"PATH": SAFE_PATH, "HOME": str(tmp_path)})
    assert r.returncode == 0, r.stderr
    assert not marker.exists(), "shell expanded parsed .env value"
    assert r.stdout == f"{tricky}\n{spaces}\n"


def test_load_env_errors_do_not_leak_contents(tmp_path):
    bad = tmp_path / "bad.env"
    bad.write_text("GOOD=1\nthis line leaks secretvalue-xyz\n")
    r = subprocess.run([sys.executable, str(LOAD_ENV), str(bad)],
                       capture_output=True, text=True, env={"PATH": SAFE_PATH})
    assert r.returncode == 1
    assert "line 2" in r.stderr
    assert "secretvalue-xyz" not in r.stderr + r.stdout

    missing = tmp_path / "missing.env"
    r = subprocess.run([sys.executable, str(LOAD_ENV), str(missing)],
                       capture_output=True, text=True, env={"PATH": SAFE_PATH})
    assert r.returncode == 1 and "cannot read" in r.stderr


def test_inject_allows_token_shaped_env_values(tmp_path):
    src = tmp_path / "src.txt"
    src.write_text("value=__VALUE__\n")
    marker_val = "pre__" + "KEEP" + "__post"
    r = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "inject.py"), str(src)],
        capture_output=True, text=True,
        env={"PATH": SAFE_PATH, "VALUE": marker_val})
    assert r.returncode == 0, r.stderr
    assert r.stdout == f"value={marker_val}\n"

    r = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "inject.py"), str(src)],
        capture_output=True, text=True, env={"PATH": SAFE_PATH})
    assert r.returncode == 1
    assert "UNFILLED PLACEHOLDERS: VALUE" in r.stderr


def test_deploy_shells_parse_both_scripts():
    for script in (DEPLOY_PI, DEPLOY_OTA):
        r = subprocess.run(["bash", "-n", str(script)],
                           capture_output=True, text=True)
        assert r.returncode == 0, r.stderr


def test_deploy_scripts_never_source_or_put_passwords_in_argv():
    pi = DEPLOY_PI.read_text()
    ota = DEPLOY_OTA.read_text()
    for text in (pi, ota):
        assert "scripts/load_env.py" in text
        assert "set -a; . ./.env" not in text
        assert ". ./.env" not in text
        assert ". .env" not in text

    assert "sshpass -p" not in pi
    assert 'SSHPASS="$PASS" sshpass -e' in pi
    assert 'printf \'%s\\n\' "$PASS" | SSH "$PI"' in pi
    assert "sudo -S -p '' bash -c $(printf '%q' \"$*\")" in pi
    assert "echo '$PASS'" not in pi
    # Safe parser values are exported only to the short-lived steps that need them.
    assert 'set -a; eval "$ENV_ASSIGNMENTS"' in pi
    assert 'set -a; eval "$ENV_ASSIGNMENTS"' in ota


def test_deploy_pi_permissions_and_temp_lifecycle_static():
    text = DEPLOY_PI.read_text()
    required = [
        "mktemp -d /tmp/ups-pi-deploy.XXXXXX",
        '[[ ! "$RMTMP" =~ ^/tmp/ups-pi-deploy\\.[A-Za-z0-9]+$ ]]',
        "umask 077 && mktemp -d /tmp/ups-pi-deploy.XXXXXX",
        'SSH "$PI" "rm -rf -- $(printf \'%q\' "$RMTMP")"',
        "install -d -o root -g root -m 700 \\\n    /var/backups/ups-monitor /var/backups/ups-monitor/$STAMP",
        "install -o root -g root -m 600 /usr/local/bin/ups-monitor.py",
        "install -o root -g root -m 600 /etc/systemd/system/ups-monitor.service",
        "install -o root -g root -m 700 $RMTMP/ups-monitor.py /usr/local/bin/ups-monitor.py",
        "install -d -o root -g root -m 700 /var/lib/ups-monitor",
        '(umask 077; set -a; eval "$ENV_ASSIGNMENTS";',
        'RMTMP=""   # unvalidated path must never reach cleanup\'s rm -rf',
    ]
    for needle in required:
        assert needle in text, needle
    assert "$PI:/tmp/" not in text
    assert "chmod 755 /usr/local/bin/ups-monitor.py" not in text
    assert "SCP \"$TMP/ups-monitor.py\"     \"$PI:$RMTMP/ups-monitor.py\"" in text
    assert text.index("systemctl is-active ups-monitor") < text.index('TAG="pi-')
    ota = DEPLOY_OTA.read_text()
    assert ota.index('GOT=$(python3') < ota.index('TAG="esp-')


def _copy_dry_run_tree(dest):
    files = [
        "deploy/deploy-pi.sh",
        "scripts/load_env.py",
        "scripts/inject.py",
        "scripts/sanitize.py",
        "pi/ups-monitor.py",
        "pi/ups-monitor.service",
        "pi/logrotate-ups-monitor",
    ]
    for rel in files:
        src = ROOT / rel
        dst = dest / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)


def _prepare_pi_repo(dest, tricky_pass):
    _copy_dry_run_tree(dest)
    env_values = {
        "TG_BOT_TOKEN": "test-tg-token",
        "TG_CHAT_ID": "123456789",
        "TG_OWNER_ID": "",
        "TG_PROXY": "",
        "NTFY_URL": "http://192.0.2.1:2586",
        "NTFY_TOPIC": "ups",
        "NOTIFY_TOKEN": "test-notify-token",
        "ESP32_IP": "192.0.2.10",
        "PROXMOX_IP": "192.0.2.20",
        "PROXMOX_NODE": "prox",
        "PVE_TOKEN": "test-pve-token",
        "MAINS_DELAY_MIN": "5",
        "WAN_TIMEOUT_MIN": "10",
        "PI_SSH": "pi@192.0.2.10",
        "PI_PASS": tricky_pass,
    }
    env_file = dest / ".env"
    env_file.write_text("".join(f"{k}={v}\n" for k, v in env_values.items()))
    env_file.chmod(0o600)
    return dest


def _git_base_env(tmp_path):
    return {
        "PATH": SAFE_PATH,
        "HOME": str(tmp_path),
        "LANG": "C.UTF-8",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_AUTHOR_NAME": "test",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "test",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
    }


def _init_git_repo(repo, base_env):
    for cmd in (["git", "init", "-q"], ["git", "add", "."],
                ["git", "commit", "-q", "-m", "init"]):
        r = subprocess.run(cmd, cwd=str(repo), env=base_env,
                           capture_output=True, text=True)
        assert r.returncode == 0, (cmd, r.stdout, r.stderr)


def _git_tags(repo, base_env):
    r = subprocess.run(["git", "tag", "--list"], cwd=str(repo), env=base_env,
                       capture_output=True, text=True)
    assert r.returncode == 0, (r.stdout, r.stderr)
    return r.stdout.splitlines()


def test_deploy_pi_dry_run_with_tricky_fake_env_does_not_execute_or_persist(tmp_path):
    repo = tmp_path / "repo"
    marker = tmp_path / "pwned"
    tricky_pass = f"pa's$word`touch {marker}`$(touch {marker})#keep"
    _prepare_pi_repo(repo, tricky_pass)

    shm_before = set(glob.glob("/dev/shm/ups-pi-*"))
    r = subprocess.run(
        ["bash", "deploy/deploy-pi.sh", "--dry-run"],
        cwd=str(repo), capture_output=True, text=True,
        env={"PATH": SAFE_PATH, "HOME": str(tmp_path), "LANG": "C.UTF-8"},
    )
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert "dry-run OK: injected" in r.stdout
    assert not marker.exists(), "fake .env command substitution executed"
    assert tricky_pass not in r.stdout + r.stderr
    assert not (repo / "deploy" / "artifacts").exists()
    assert set(glob.glob("/dev/shm/ups-pi-*")) == shm_before, \
        "dry-run left injected credentials in /dev/shm"


def test_deploy_pi_rejects_unexpected_remote_temp_dir_without_cleanup_rm(tmp_path):
    repo = tmp_path / "repo"
    _prepare_pi_repo(repo, "test-pi-pass")
    base_env = _git_base_env(tmp_path)
    _init_git_repo(repo, base_env)

    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    log = tmp_path / "ssh.log"
    sshpass = fakebin / "sshpass"
    sshpass.write_text(
        "#!/bin/sh\n"
        "[ \"$1\" = -e ] && shift\n"
        "exec \"$@\"\n"
    )
    sshpass.chmod(0o755)
    ssh = fakebin / "ssh"
    ssh.write_text(
        "#!/bin/sh\n"
        "printf 'ssh_args=%s\\n' \"$*\" >> \"$HARNESS_LOG\"\n"
        "printf '%s\\n' '/tmp/ups-pi-deploy.BAD!;echo pwned'\n"
    )
    ssh.chmod(0o755)

    env = dict(base_env)
    env["PATH"] = f"{fakebin}:{SAFE_PATH}"
    env["HARNESS_LOG"] = str(log)
    shm_before = set(glob.glob("/dev/shm/ups-pi-*"))
    r = subprocess.run(["bash", "deploy/deploy-pi.sh"], cwd=str(repo),
                       env=env, capture_output=True, text=True)
    assert r.returncode != 0
    assert "unexpected remote temp dir" in r.stdout + r.stderr, r.stdout + r.stderr
    lines = log.read_text().splitlines()
    assert len(lines) == 1, f"unvalidated path reached cleanup: {lines}"
    assert all("rm -rf" not in l for l in lines), lines
    assert not [t for t in _git_tags(repo, base_env) if t.startswith("pi-")]
    assert set(glob.glob("/dev/shm/ups-pi-*")) == shm_before


def test_ota_upload_passes_password_via_env_not_argv():
    text = DEPLOY_OTA.read_text()
    env_line = "OTA_" + "PASSWORD=$OTA_PASS"
    assert env_line + ' pio run -d "$TMP/firmware" -t upload --upload-port "$ESP"' in text
    assert "--auth" not in text
    # platformio.ini uses the custom uploader, which reads OTA_PASSWORD from
    # env and calls espota in-process (no password in argv/log output).
    ini = (ROOT / "firmware" / "platformio.ini").read_text()
    assert "upload_protocol = espota" in ini
    assert "upload_command =" in ini
    assert "ota_upload.py" in ini
    assert "--espota" in ini
    assert "${sysenv.OTA_PASSWORD}" not in ini
    assert "upload_flags" not in ini


def test_ota_upload_helper_reads_password_from_env_only(tmp_path):
    record = tmp_path / "record.json"
    fake = tmp_path / "espota.py"
    fake.write_text(
        "import json, os\n"
        "PROGRESS = False\n"
        "TIMEOUT = 0\n"
        "FLASH = 0\n"
        "def serve(remoteAddr, localAddr, remotePort, localPort, password,\n"
        "          filename, command=FLASH):\n"
        "    with open(os.environ['FAKE_RECORD'], 'w') as f:\n"
        "        json.dump({'remoteAddr': remoteAddr, 'localAddr': localAddr,\n"
        "                   'remotePort': remotePort, 'localPort': localPort,\n"
        "                   'password': password, 'filename': filename,\n"
        "                   'command': command, 'progress': PROGRESS,\n"
        "                   'timeout': TIMEOUT}, f)\n"
        "    return 0\n"
    )
    image = tmp_path / "firmware.bin"
    image.write_bytes(b"fake")
    fake_pass = "test-" + "ota-pass"
    env = {
        "PATH": SAFE_PATH,
        "OTA_PASSWORD": fake_pass,
        "FAKE_RECORD": str(record),
    }
    r = subprocess.run(
        [sys.executable, str(ROOT / "firmware" / "ota_upload.py"),
         "--espota", str(fake), "--host", "192.0.2.10", "--image", str(image)],
        capture_output=True, text=True, env=env)
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert fake_pass not in r.stdout + r.stderr
    data = json.loads(record.read_text())
    assert data["password"] == fake_pass
    assert data["remoteAddr"] == "192.0.2.10"
    assert data["filename"] == str(image)
    assert data["command"] == 0
    assert data["progress"] is True and data["timeout"] == 10

    missing = subprocess.run(
        [sys.executable, str(ROOT / "firmware" / "ota_upload.py"),
         "--espota", str(fake), "--host", "192.0.2.10", "--image", str(image)],
        capture_output=True, text=True, env={"PATH": SAFE_PATH})
    assert missing.returncode != 0
    assert "OTA_PASSWORD not set" in missing.stderr


def _make_ota_harness_repo(tmp_path):
    repo = tmp_path / "repo"
    files = [
        "deploy/ota-esp32.sh",
        "scripts/load_env.py",
        "scripts/inject.py",
        "scripts/sanitize.py",
        "scripts/ota_preflight.py",
        "firmware/platformio.ini",
        "firmware/ota_upload.py",
        "firmware/src/main.cpp",
        ".gitignore",
    ]
    for rel in files:
        src = ROOT / rel
        dst = repo / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)

    # Build synthetic hardware-looking values at runtime so the repo's secret
    # scanner (which scans test sources too) does not flag them as real creds.
    bssid_bytes = "{" + ",".join(
        f"0x{b:02X}" for b in (0xDE, 0xAD, 0xBE, 0xEF, 0x00, 0x11)) + "}"
    mac = ":".join(f"{b:02X}" for b in (0x00, 0x11, 0x22, 0x33, 0x44, 0x55))
    env_values = {
        "ESP32_IP": "192.0.2.10",
        "OTA_PASSWORD": "test-ota-pass",
        "WIFI_SSID": "test-wifi",
        "WIFI_PASS": "test-wifi-pass",
        "WIFI_BSSID_BYTES": bssid_bytes,
        "PROXMOX_IP": "192.0.2.20",
        "PROXMOX_SHUTDOWN_URL": "http://192.0.2.20:9999/shutdown",
        "MAC": mac,
        "WOL_BROADCAST": "192.0.2.255",
        "PI_NOTIFY_URL": "http://192.0.2.30:9997/notify",
        "NOTIFY_TOKEN": "test-notify-token",
        "MAINS_DELAY_MIN": "5",
        "WAN_TIMEOUT_MIN": "10",
    }
    (repo / ".env").write_text("".join(f"{k}={v}\n" for k, v in env_values.items()))
    (repo / ".env").chmod(0o600)

    base_env = _git_base_env(tmp_path)
    _init_git_repo(repo, base_env)
    return repo, base_env


def _install_ota_fakes(tmp_path, incident=False):
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    log = tmp_path / "pio.log"
    pio = fakebin / "pio"
    pio.write_text(
        "#!/bin/sh\n"
        "mode=build\n"
        "for a in \"$@\"; do\n"
        "  [ \"$a\" = upload ] && mode=upload\n"
        "done\n"
        "{\n"
        "  printf '%s_args=' \"$mode\"\n"
        "  printf '%s ' \"$@\"\n"
        "  printf '\\n'\n"
        "  if [ -n \"${OTA_PASSWORD:-}\" ]; then\n"
        "    printf '%s_env=set\\n' \"$mode\"\n"
        "  else\n"
        "    printf '%s_env=unset\\n' \"$mode\"\n"
        "  fi\n"
        "} >> \"$HARNESS_LOG\"\n"
        "exit 0\n"
    )
    pio.chmod(0o755)
    sd_mains = "true" if incident else "false"
    state = (
        '{"fw":"' + _fw_version() + '","espUptimeMs":15000,"mainsUp":true,"wanUp":true,'
        f'"sdMains":{sd_mains},"sdWAN":false,"sdManual":false,'
        '"mainsFailSinceMs":0,"wanFailSinceMs":0,'
        '"wanSuspect":false,"mainsReturnSuspect":false,'
        '"wakePhase":0,"sdPhase":0,"gpioTestOverride":-1}'
    )
    curl = fakebin / "curl"
    curl.write_text(
        "#!/bin/sh\n"
        "out=\"\"\n"
        "while [ $# -gt 0 ]; do\n"
        "  if [ \"$1\" = -o ]; then out=\"$2\"; shift 2; else shift; fi\n"
        "done\n"
        f"printf '%s\\n' '{state}' > \"$out\"\n"
    )
    curl.chmod(0o755)
    slp = fakebin / "sleep"
    slp.write_text("#!/bin/sh\nexit 0\n")
    slp.chmod(0o755)
    return fakebin, log


def test_ota_script_upload_receives_password_env_only(tmp_path):
    """End-to-end OTA script run with fake pio/curl: the build process must not
    see OTA_PASSWORD, the upload process gets it via env (not argv), and no
    credential-bearing temp copy survives."""
    repo, base_env = _make_ota_harness_repo(tmp_path)
    fakebin, log = _install_ota_fakes(tmp_path)

    env = dict(base_env)
    env["PATH"] = f"{fakebin}:{SAFE_PATH}"
    env["HARNESS_LOG"] = str(log)
    shm_before = set(glob.glob("/dev/shm/ups-fw-*"))
    r = subprocess.run(["bash", "deploy/ota-esp32.sh"], cwd=str(repo),
                       env=env, capture_output=True, text=True)
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert "OTA verified" in r.stdout
    lines = log.read_text().splitlines()
    assert "build_env=unset" in lines, lines
    assert "upload_env=set" in lines, lines
    assert any(l.startswith("upload_args=") and "upload" in l for l in lines), lines
    assert all("test-ota-pass" not in l for l in lines), lines
    assert "test-ota-pass" not in r.stdout + r.stderr
    assert [t for t in _git_tags(repo, base_env) if t.startswith("esp-")], \
        "successful OTA must create its timestamped tag"
    assert set(glob.glob("/dev/shm/ups-fw-*")) == shm_before, \
        "OTA script left credential-bearing temp copy in /dev/shm"


def test_ota_preflight_failure_leaves_no_tag_or_temp(tmp_path):
    repo, base_env = _make_ota_harness_repo(tmp_path)
    fakebin, log = _install_ota_fakes(tmp_path, incident=True)

    env = dict(base_env)
    env["PATH"] = f"{fakebin}:{SAFE_PATH}"
    env["HARNESS_LOG"] = str(log)
    shm_before = set(glob.glob("/dev/shm/ups-fw-*"))
    r = subprocess.run(["bash", "deploy/ota-esp32.sh"], cwd=str(repo),
                       env=env, capture_output=True, text=True)
    assert r.returncode != 0
    assert "pre-flight FAILED" in r.stdout + r.stderr, r.stdout + r.stderr
    lines = log.read_text().splitlines()
    assert any(l.startswith("build_args=") for l in lines), lines
    assert not any(l.startswith("upload_") for l in lines), lines
    assert not [t for t in _git_tags(repo, base_env) if t.startswith("esp-")], \
        "failed preflight must not leave a deploy tag"
    assert set(glob.glob("/dev/shm/ups-fw-*")) == shm_before, \
        "failed preflight left credential-bearing temp copy in /dev/shm"
