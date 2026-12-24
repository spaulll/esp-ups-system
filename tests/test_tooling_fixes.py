"""Regression tests for deploy/secret tooling fixes from the review."""
import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SAFE_PATH = "/usr/local/bin:/usr/bin:/bin"


def _load(name):
    spec = importlib.util.spec_from_file_location(name + "_t", ROOT / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _secret(key, val):
    # Built at runtime so this file never trips sanitize.py itself.
    return key + "=" + val


@pytest.mark.parametrize("text", [
    'NOTIFY_' + 'TOKEN       = "Zx81abcdefgh"',
    'const char* NOTIFY_' + 'TOKEN = "Zx81abcdefgh";',
    _secret("PI_" + "PASS", "hunter2"),
    "sshpass" + " -p hunter2 ssh pi@x",
    'TG_OWNER' + '_ID = "123456789"',
    "TG_CHAT" + "_ID=-1001234567890",
    "WIFI_" + "PASS='a b'",
])
def test_sanitize_catches_previously_missed_forms(text):
    mod = _load("sanitize")
    assert mod.scan(text), text
    cleaned = mod.clean(text)
    assert not mod.scan(cleaned) and "__" in cleaned, cleaned


@pytest.mark.parametrize("text", [
    "OTA_" + "PASSWORD=$OTA_PASS pio run",
    "pm.NOTIFY_" + "TOKEN = old",
    'TG_OWNER' + '_ID = ""',
])
def test_sanitize_no_false_positive_on_code(text):
    assert not _load("sanitize").scan(text), text


def _git(repo, *args):
    env = {"PATH": SAFE_PATH, "HOME": str(repo), "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_AUTHOR_NAME": "t",
           "GIT_AUTHOR_EMAIL": "t@x.invalid", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@x.invalid"}
    r = subprocess.run(["git", *args], cwd=str(repo), env=env,
                       capture_output=True, text=True)
    assert r.returncode == 0, (args, r.stderr)


def test_sanitize_blocks_staged_secret_even_after_clean(tmp_path):
    repo = tmp_path / "r"
    (repo / "scripts").mkdir(parents=True)
    shutil.copy2(ROOT / "scripts" / "sanitize.py", repo / "scripts" / "sanitize.py")
    _git(repo, "init", "-q")
    f = repo / "conf.py"
    f.write_text(_secret("PI_" + "PASS", "hunter2") + "\n")
    _git(repo, "add", ".")
    r = subprocess.run([sys.executable, "scripts/sanitize.py", "--clean"],
                       cwd=str(repo), capture_output=True, text=True)
    assert r.returncode == 1, r.stdout
    assert "(staged) conf.py" in r.stdout
    assert "hunter2" not in f.read_text() and "hunter2" not in r.stdout
    _git(repo, "add", ".")
    r = subprocess.run([sys.executable, "scripts/sanitize.py"],
                       cwd=str(repo), capture_output=True, text=True)
    assert r.returncode == 0, r.stdout


def test_sanitize_scans_env_backups_and_tracked_extensionless(tmp_path, monkeypatch):
    mod = _load("sanitize")
    monkeypatch.setattr(mod, "ROOT", tmp_path)
    (tmp_path / ".env.bak").write_text("x")
    (tmp_path / ".env").write_text("x")
    (tmp_path / ".env.example").write_text("x")
    names = {p.name for p in mod.iter_files()}
    assert ".env.bak" in names and ".env" not in names and ".env.example" not in names


def test_gitignore_covers_env_variants_and_binaries():
    for name, ignored in ((".env.bak", True), (".env.local", True),
                          ("firmware.bin", True), (".env.example", False)):
        r = subprocess.run(["git", "check-ignore", "-q", name], cwd=str(ROOT))
        assert (r.returncode == 0) == ignored, name


def _inject(tmp_path, src, env):
    f = tmp_path / "src.py"
    f.write_text(src)
    return subprocess.run([sys.executable, str(ROOT / "scripts" / "inject.py"), str(f)],
                          env={"PATH": SAFE_PATH, **env}, capture_output=True, text=True)


def test_inject_rejects_empty_required_but_allows_optional(tmp_path):
    r = _inject(tmp_path, 'A = "__NOTIFY_TOKEN__"\n', {"NOTIFY_TOKEN": ""})
    assert r.returncode == 1 and "NOTIFY_TOKEN" in r.stderr
    r = _inject(tmp_path, 'A = "__TG_PROXY__"\n', {"TG_PROXY": ""})
    assert r.returncode == 0 and r.stdout == 'A = ""\n'


def test_inject_rejects_values_unsafe_in_string_literal(tmp_path):
    for bad in ('ab"c', "a\\x41", "a\nb"):
        r = _inject(tmp_path, 'A = "__WIFI_PASS__"\n', {"WIFI_PASS": bad})
        assert r.returncode == 1 and "UNSAFE VALUE" in r.stderr, bad
        assert bad not in r.stderr


def test_load_env_hash_value_and_bad_quotes():
    mod = _load("load_env")
    assert mod.parse_env("A=#abc")["A"] == "#abc"
    assert mod.parse_env("A= #comment")["A"] == ""
    assert mod.parse_env('A="x" # c')["A"] == "x"
    for bad in ('A="Qz9secret', 'A="Qz9secret" Qz9tail'):
        with pytest.raises(ValueError) as ei:
            mod.parse_env(bad)
        assert "Qz9" not in str(ei.value), ei.value


@pytest.mark.parametrize("args", [["--dryrun"], ["-n"], ["--dry-run", "x"]])
def test_deploy_pi_rejects_unknown_args_before_anything(tmp_path, args):
    r = subprocess.run(["bash", str(ROOT / "deploy" / "deploy-pi.sh"), *args],
                       cwd=str(tmp_path), capture_output=True, text=True,
                       env={"PATH": SAFE_PATH})
    assert r.returncode == 2 and "usage" in r.stderr


def test_ota_rejects_args():
    r = subprocess.run(["bash", str(ROOT / "deploy" / "ota-esp32.sh"), "--force"],
                       capture_output=True, text=True, env={"PATH": SAFE_PATH})
    assert r.returncode == 2 and "usage" in r.stderr


def test_deploy_pi_verifies_stability_and_rolls_back():
    text = (ROOT / "deploy" / "deploy-pi.sh").read_text()
    assert "rollback()" in text and "|| rollback" in text
    assert "NRestarts" in text and "sleep $VERIFY_SEC" in text
    assert "/etc/logrotate.d/ups-monitor \\\n      /var/backups/ups-monitor/$STAMP/logrotate-ups-monitor" in text


def test_sanitize_dq_rule_does_not_span_or_break_code():
    mod = _load("sanitize")
    text = 'x = "WIFI_' + 'SSID " + y + "z"\nWIFI_' + 'PASS\n"abc"'
    assert not mod.scan(text), mod.scan(text)


def test_unpushed_scan_skips_env_example(tmp_path):
    bare = tmp_path / "bare.git"
    repo = tmp_path / "r"
    (repo / "scripts").mkdir(parents=True)
    shutil.copy2(ROOT / "scripts" / "sanitize.py", repo / "scripts" / "sanitize.py")
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "init")
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "-q", "-u", "origin", "main")
    (repo / ".env.example").write_text("TG_CHAT" + "_ID=123456789\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "ex")
    r = subprocess.run([sys.executable, "scripts/sanitize.py"], cwd=str(repo),
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stdout
    (repo / "leak.py").write_text("TG_CHAT" + "_ID=123456789\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "leak")
    (repo / "leak.py").write_text("x = 1\n")   # scrubbed on disk, still in commit
    r = subprocess.run([sys.executable, "scripts/sanitize.py"], cwd=str(repo),
                       capture_output=True, text=True)
    assert r.returncode == 1 and "(unpushed commits)" in r.stdout, r.stdout
