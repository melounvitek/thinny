import datetime as dt
import hashlib
import io
import subprocess
import tarfile
from dataclasses import replace

import pytest
import yaml

from thinny import checks, host, proxy, settings, update
from thinny.registry import Registry
from thinny.settings import Settings, SettingsError
from thinny.system import CommandError


def config(text):
    return settings.parse('[access]\ndefault="local"\n[cli_proxy_api]\n' + text)


def test_off_does_nothing(monkeypatch):
    monkeypatch.setattr(proxy, "run", lambda *a, **k: pytest.fail(str(a)))
    proxy.apply(Settings(), Registry())
    assert config("").proxy_access == "off"
    assert config('access="all"').proxy_ui == "local"


@pytest.mark.parametrize("bad", ['access="on"', 'web_ui="url"', "port=65535", "port=9119", "port=9120",
                                 "port=9200\n[dashboard]\nenabled=true"])
def test_settings(bad):
    with pytest.raises(SettingsError):
        config('access="all"\n' + bad if not bad.startswith("access") else bad)


def test_private_config_preserves_accounts(tmp_path, monkeypatch):
    monkeypatch.setattr(proxy, "STATE", tmp_path)
    s = Settings(proxy_access="all")
    key = proxy.token("upstream")
    assert key and key == proxy.token("upstream") != proxy.token("management")
    assert (tmp_path / "upstream").stat().st_mode & 0o777 == 0o600
    original = {"upstream": {"openai-compatibility": [{"name": "work"}]}, "access": {"api-keys": []}}
    text = proxy.config(s, yaml.safe_dump(original), key)
    data = yaml.safe_load(text)
    assert data["server"]["host"] == "127.0.0.1" and data["server"]["port"] == 8317
    assert data["access"]["api-keys"] == [key] and data["upstream"] == original["upstream"]
    assert data["management"]["secret-key"] and proxy.token("management") not in text
    assert proxy.config(s, text, key) == text
    assert not yaml.safe_load(proxy.config(replace(s, proxy_ui="off"), text, key))["management"]["secret-key"]
    with pytest.raises(CommandError):
        proxy.config(s, text, "")


def test_doctor_checks_gate_isolation_without_showing_keys(monkeypatch):
    s = Settings(proxy_access="all")
    proxy.STATE.mkdir()
    key = proxy.token("upstream")
    (proxy.STATE / "gate.env").write_text(f"UPSTREAM={key}\n")
    (proxy.STATE / "gate.env").chmod(0o600)
    proxy.GATE_FILE.write_text(proxy.gate_config(s, "", 0))
    monkeypatch.setattr(checks.system, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0,
                        "LISTEN 0 100 0.0.0.0:8318 0.0.0.0:*\n" if cmd[0] == "ss" else "active\n", ""))
    monkeypatch.setattr(proxy, "request", lambda *args, **kwargs: (200, b"{}"))
    monkeypatch.setattr(proxy, "verify_listener", lambda *args: None)
    result = list(checks.inference(s, Registry()))
    assert key not in str(result) and "8318" in str(result)
    assert any(level == "FAIL" and "anonymous" in message for level, message, _ in result)


def test_verified_download(tmp_path, monkeypatch):
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as f:
        item = tarfile.TarInfo("cli-proxy-api")
        item.size = 3
        f.addfile(item, io.BytesIO(b"CPA"))
    data = archive.getvalue()
    digest = hashlib.sha256(data).hexdigest()
    monkeypatch.setattr(proxy.platform, "machine", lambda: "aarch64")
    monkeypatch.setattr(proxy, "download", lambda url: data if url.endswith(".gz") else
                        f"{digest}  CLIProxyAPI_8.1.39_linux_aarch64_no-plugin.tar.gz\n".encode())
    binary = tmp_path / "binary"
    proxy.install("v8.1.39", binary)
    assert binary.read_bytes() == b"CPA"
    data += b"bad"
    with pytest.raises(CommandError, match="checksum"):
        proxy.install("v8.1.39", binary)
    assert binary.read_bytes() == b"CPA"


def test_bad_update_rolls_back_without_printing_config(monkeypatch):
    proxy.BIN.mkdir()
    proxy.STATE.mkdir()
    (proxy.BIN / "v8.1.40").write_bytes(b"fake")
    host.SYSTEMD.mkdir()
    path = host.SYSTEMD / f"{proxy.SERVICE}.service"
    path.write_text("old unit")
    previous = "upstream: {private: account}\n"
    saved, commands = [], []

    def fake(cmd, **kw):
        commands.append(cmd)
        failed = "-check-config" in cmd
        return subprocess.CompletedProcess(cmd, int(failed), previous if "sh" in cmd or failed else "", "")

    monkeypatch.setattr(proxy, "account", lambda *args: None)
    monkeypatch.setattr(proxy, "run", fake)
    monkeypatch.setattr(proxy, "save_config", saved.append)
    with pytest.raises(CommandError, match="rejected config") as error:
        proxy.local(Settings(proxy_ui="off"), "v8.1.40")
    assert "account" not in str(error.value) and "account" not in str(commands)
    assert saved[-1] == previous and path.read_text() == "old unit"
    assert commands[-1] == ["systemctl", "enable", "--now", proxy.SERVICE]
    assert not (proxy.STATE / "release").exists()


def test_successful_update_keeps_one_rollback_binary(monkeypatch):
    import json

    proxy.BIN.mkdir()
    proxy.STATE.mkdir()
    host.SYSTEMD.mkdir()
    host.write_release("v8.1.39", "old", proxy.STATE / "release")
    for tag in ("v8.1.38", "v8.1.39", "v8.1.40"):
        (proxy.BIN / tag).write_bytes(b"CPA")
    summary = {"host": "127.0.0.1", "port": 8317, "api_key_count": 1, "tls_enabled": False,
               "management_enabled": False, "auth_dir": str(proxy.HOME / "auth"), "plugins_enabled": False}
    monkeypatch.setattr(proxy, "account", lambda *a: None)
    monkeypatch.setattr(proxy, "run", lambda cmd, **kw: subprocess.CompletedProcess(
        cmd, 0, json.dumps({"summary": summary}) if "-check-config" in cmd else "", ""))
    monkeypatch.setattr(proxy, "verify_listener", lambda *a: None)
    monkeypatch.setattr(proxy, "models", lambda *a: [])
    proxy.local(Settings(proxy_ui="off"), "v8.1.40")
    assert {p.name for p in proxy.BIN.iterdir()} == {"v8.1.39", "v8.1.40"}


def test_independent_release_age(tmp_path, monkeypatch):
    monkeypatch.setattr(proxy, "STATE", tmp_path)
    host.write_release("v8.1.39", "sha", tmp_path / "release")
    now = dt.datetime.now(dt.UTC)
    monkeypatch.setattr(host, "stable_releases", lambda repo: [("v9.0.0", now), ("v8.1.40", now), ("v8.1.39", now - dt.timedelta(days=3))]
                        if repo == proxy.REPO else [("other", now)])
    calls = []
    monkeypatch.setattr(proxy, "local", lambda s, tag: calls.append(tag))
    monkeypatch.setattr(update, "unfinished", lambda: [])
    monkeypatch.setattr(update, "save_status", lambda *a: None)
    monkeypatch.setattr(update, "POOL_ACTIVE", tmp_path / "pending")
    monkeypatch.setattr(host, "RELEASE_FILE", tmp_path / "hermes")
    s = Settings(proxy_access="opt-in", auto_update=False)
    for kw in ({"now": True}, {"manual": True}, {"dry_run": True, "manual": True, "now": True}):
        assert update.run(s, Registry(), **kw) == 0
    assert not calls
    assert update.run(s, Registry(), manual=True, now=True) == 0
    assert calls == ["v8.1.40"]
