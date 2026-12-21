"""Phase 3.5: sanitize.py scans config/state formats and stays idempotent."""
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SANITIZE = ROOT / "scripts" / "sanitize.py"


def _load_sanitize():
    spec = importlib.util.spec_from_file_location("sanitize_test", SANITIZE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _tg_token():
    # Built at runtime so this test file never trips sanitize.py itself.
    return "1234567890:" + "A" * 35


@pytest.mark.parametrize("name", [
    "state.json", "config.yaml", "config.yml", "settings.toml",
    "app.conf", "app.cfg", "ups.ini", "Dockerfile", "Makefile",
])
def test_new_extensions_and_known_extensionless_files_are_scanned(
        tmp_path, monkeypatch, name):
    mod = _load_sanitize()
    monkeypatch.setattr(mod, "ROOT", tmp_path)
    path = tmp_path / name
    path.write_text("value: " + _tg_token() + "\n")
    files = {p.name for p in mod.iter_files()}
    assert name in files
    hits = mod.scan(path.read_text())
    assert "TG_BOT_TOKEN" in hits


def test_dotenv_and_example_remain_excluded(tmp_path, monkeypatch):
    mod = _load_sanitize()
    monkeypatch.setattr(mod, "ROOT", tmp_path)
    token = _tg_token()
    (tmp_path / ".env").write_text(token + "\n")
    (tmp_path / ".env.example").write_text(token + "\n")
    (tmp_path / "scanned.json").write_text(token + "\n")
    names = {p.name for p in mod.iter_files()}
    assert ".env" not in names
    assert ".env.example" not in names
    assert "scanned.json" in names


def test_skip_directories_still_ignored(tmp_path, monkeypatch):
    mod = _load_sanitize()
    monkeypatch.setattr(mod, "ROOT", tmp_path)
    for d in (".git", ".pio", "__pycache__", "node_modules", ".venv",
              "artifacts"):
        p = tmp_path / d / "secret.json"
        p.parent.mkdir(parents=True)
        p.write_text(_tg_token())
    assert list(mod.iter_files()) == []


def test_cleaning_notify_token_query_preserves_delimiter():
    mod = _load_sanitize()
    secret = "synthetic" + "notifytoken"
    source = "http://192.0.2.1/notify?token=" + secret
    cleaned = mod.clean(source)
    assert cleaned == "http://192.0.2.1/notify?token=__NOTIFY_TOKEN__"
    assert mod.scan(cleaned) == {}
    assert mod.clean(cleaned) == cleaned

    source2 = "http://192.0.2.1/notify?event=mains_down&token=" + secret
    assert mod.clean(source2) == (
        "http://192.0.2.1/notify?event=mains_down&token=__NOTIFY_TOKEN__"
    )


def test_cleaning_new_formats_is_idempotent(tmp_path, monkeypatch):
    mod = _load_sanitize()
    monkeypatch.setattr(mod, "ROOT", tmp_path)
    samples = [
        "token: " + _tg_token(),
        "pve: PVEAPI" + "Token=test-value",
        "notify: NOTIFY_" + "TOKEN=abcdef123456",
        "uuid: " + "-".join(["12345678", "1234", "1234", "1234",
                             "123456789abc"]),
        "mac: " + ":".join(["aa", "bb", "cc", "dd", "ee", "ff"]),
    ]
    text = "\n".join(samples)
    cleaned = mod.clean(text)
    assert cleaned != text
    assert mod.scan(cleaned) == {}
    assert mod.clean(cleaned) == cleaned
    # Placeholders are never re-matched, including in newly scanned formats.
    path = tmp_path / "state.json"
    path.write_text(cleaned)
    assert mod.scan(path.read_text()) == {}
