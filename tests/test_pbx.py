import json
import subprocess

import pytest
from test_instances import S, incus  # noqa: F401 - the fake Incus fixture

from thinny import checks, host, instances, pbx, pbx_guest, render, settings, system, update
from thinny.registry import Registry
from thinny.system import CommandError


def test_a_shared_client_needs_no_local_phone_stack_even_after_resume_and_update(incus):
    reg = Registry()
    incus.default_models.clear()
    with pytest.raises(CommandError, match="model"):
        instances.add(S, reg, "alice", "local", shared_pbx=True)
    incus.default_models["openai-codex"] = "m1"
    instances.add(S, reg, "alice", "local")
    update.install(S, reg.get("alice"), "v3", "abc123")
    assert incus.ran("hermes plugins install https://github.com/melounvitek/hermes-3310")
    assert not any("docker" in cmd or "install-asterisk" in cmd for cmd in incus.calls)
    assert not instances.env_values("alice").get("SIP_USER")
    incus.calls.clear()
    instances.add(S, reg, "bob", "local")
    assert incus.ran("docker.io docker-cli")


def test_only_enrolled_gateways_can_open_tls_and_only_the_pbx_can_reply(tmp_path, monkeypatch, incus):
    monkeypatch.setattr(host, "FIREWALL_FILE", tmp_path / "thinny.nft")
    monkeypatch.setattr(host, "run", incus.run)
    reg = Registry()
    reg.pbx_id = "owned"
    for name in ("alice", "bob", "carol", "dave"):
        inst = reg.add(name, "local", S.port_range)
        inst.state = "disabled" if name == "dave" else "active"
        if name != "bob":
            inst.pbx = {"token": name}
    host.firewall(S, reg)
    rules = host.FIREWALL_FILE.read_text()
    assert 'oifname "eth0" ip saddr 10.78.1.1 masquerade' in rules
    forward = checks.table_parts(rules)[0]["forward"]
    allowed = [r for r in forward if r.endswith(" accept")]
    assert len(allowed) == 4
    for port, ip in [(9120, "10.78.0.1"), (9122, "10.78.0.3")]:
        assert (f'iifname "thinny-{port}" oifname "thinny-pbx" ip saddr {ip} ip daddr 10.78.1.1 '
                'tcp dport 9443 accept') in allowed
        assert (f'iifname "thinny-pbx" oifname "thinny-{port}" ip saddr 10.78.1.1 ip daddr {ip} '
                'tcp sport 9443 ct state established accept') in allowed
    assert forward.index(allowed[-1]) < forward.index('iifname "thinny-*" oifname != "eth0" drop')
    assert 'oifname "thinny-pbx" tcp dport 9443 drop' in forward
    assert render.firewall("eth0", [], Registry()) == render.firewall("eth0", [])


def test_private_registry_keeps_routes_and_ownership_not_in_repr(tmp_path):
    reg = Registry()
    reg.pbx_id = "owned"
    inst = reg.add("alice", "local", S.port_range)
    inst.pbx = {"token": "test-secret"}
    path = tmp_path / "instances.json"
    reg.save(path)
    loaded = Registry.load(path)
    assert loaded.pbx_id == "owned" and loaded.get("alice").pbx == inst.pbx
    assert "test-secret" not in repr(loaded.get("alice"))
    assert path.stat().st_mode & 0o777 == 0o600


@pytest.fixture
def server(tmp_path, monkeypatch, incus):
    monkeypatch.setattr(host, "FIREWALL_FILE", tmp_path / "thinny.nft")
    monkeypatch.setattr(host, "run", incus.run)
    settings.SECRETS_ENV.write_text("THINNY_PBX_SIP_USER=123456\nTHINNY_PBX_SIP_PASSWORD=test-secret\n")
    settings.SECRETS_ENV.chmod(0o600)
    original = incus.answer
    deployments = []

    def answer(cmd, input=None):
        if cmd[:2] == ["incus", "init"] and cmd[3] == render.PBX:
            result = original(cmd, input)
            incus.containers[render.PBX]["config"] = dict(arg.split("=", 1) for arg in cmd if "=" in arg)
            return result
        if cmd[:4] == ["incus", "config", "get", render.PBX]:
            return incus.containers[render.PBX].get("config", {}).get(cmd[-1], ""), 0
        if cmd[:3] == ["incus", "exec", render.PBX] and cmd[-2:] == ["-I", pbx.INSTALLER]:
            deployments.append(json.loads(input))
            return "public certificate\n", 0
        if cmd[-3:] == ["asterisk", "-rx", "pjsip show registrations"]:
            return "sip-reg/sip:sip.odorik.cz sip-auth Registered (exp. 290s)\n", 0
        return original(cmd, input)
    monkeypatch.setattr(incus, "answer", answer)
    return Registry(), deployments


def test_setup_owns_one_private_container_and_never_puts_secrets_in_commands(server, incus, capsys):
    reg, deployments = server
    pbx.setup(S, reg)
    pbx.setup(S, reg)
    assert list(incus.containers) == ["thinny-pbx"]
    assert [c.split()[:4] for c in incus.calls if c.startswith("incus init")] == [
        ["incus", "init", instances.IMAGE, "thinny-pbx"]]
    assert incus.index("nft -f ") < incus.index("incus start thinny-pbx")
    init = incus.calls[incus.index("incus init")]
    assert "--no-profiles" in init and "security.idmap.isolated=true" in init and "security.nesting=true" in init
    assert incus.containers[render.PBX]["devices"] == {"eth0": {"type": "nic", "nictype": "routed",
                                                            "host_name": "thinny-pbx", "ipv4.address": "10.78.1.1"}}
    assert incus.ran(dict(render.PLUGINS)["hermes-3310"][-1])
    assert deployments[0] == deployments[1]
    assert deployments[0]["sip"]["SIP_PASSWORD"] == "test-secret"
    assert "test-secret" not in repr(incus.calls) + repr(capsys.readouterr()) + system.LOG_FILE.read_text()
    assert pbx.status(reg) == 0
    assert "idle" in capsys.readouterr().out


def test_no_takeover_even_after_an_interrupted_setup(server, incus):
    reg, deployments = server
    incus.containers[render.PBX] = {"state": "RUNNING"}
    for reg.pbx_id in ("", "earlier"):
        with pytest.raises(CommandError, match="thinny-pbx"):
            pbx.setup(S, reg)
    assert not incus.ran("incus exec") and not deployments


def test_setup_needs_private_credentials_before_changing_anything(server, incus):
    reg, _ = server
    settings.SECRETS_ENV.chmod(0o644)
    with pytest.raises(CommandError, match="600"):
        pbx.setup(S, reg)
    settings.SECRETS_ENV.unlink()
    with pytest.raises(CommandError, match="THINNY_PBX"):
        pbx.setup(S, reg)
    assert not incus.calls


def test_deployment_uses_the_installer_and_starts_only_after_check(tmp_path, monkeypatch):
    home = tmp_path / "pbx"
    home.mkdir()
    monkeypatch.setattr(pbx_guest, "HOME", home)
    monkeypatch.setattr(pbx_guest, "UNIT", tmp_path / "pbx.service")
    calls = []

    def run(*cmd, **kw):
        calls.append(" ".join(map(str, cmd)))
        return subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr(pbx_guest, "run", run)
    monkeypatch.setattr(pbx_guest, "as_pbx", run)
    data = {"sip": {"SIP_USER": "123456", "SIP_PASSWORD": "test-secret"}, "bind": "10.78.1.1",
            "port": 9443, "instances": {"alice": {"allowed_callers": ["420777000111"]}},
            "tokens": {"PBX_TOKEN_alice": "a" * 64}, "pin": "abc"}
    (home / "cert.pem").write_text("certificate")
    (home / "key.pem").write_text("private")
    pbx_guest.configure(data)
    first = calls.copy()
    calls.clear()
    pbx_guest.configure(data)
    assert not any("restart" in c or "install-asterisk" in c for c in calls)
    assert any("install-asterisk.sh --shared --bind-ip 10.78.1.1" in c for c in first)
    assert next(i for i, c in enumerate(first) if "--check" in c) < first.index("systemctl restart hermes-3310-pbx")
    assert "test-secret" not in repr(first)
    assert (home / "tokens.env").read_text() == "PBX_TOKEN_alice=" + "a" * 64 + "\n"
    assert 'SIP_PASSWORD="test-secret"' in (home / ".env").read_text()
    config = json.loads((home / "pbx.json").read_text())
    assert config["bind"] == "10.78.1.1" and config["instances"] == data["instances"]
    assert "token" not in str(config) and "SIP" not in str(config)
    for path in ("tokens.env", "pbx.json", ".env"):
        assert (home / path).stat().st_mode & 0o777 == 0o600
    assert "User=pbx" in pbx_guest.UNIT.read_text() and "UMask=0077" in pbx_guest.UNIT.read_text()
    data["tokens"]["PBX_TOKEN_alice"] = "b" * 64
    pbx_guest.configure(data)
    assert "systemctl restart hermes-3310-pbx" in calls and not any("install-asterisk" in c for c in calls)
