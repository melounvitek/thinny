import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from test_instances import S, incus  # noqa: F401 - the fake Incus fixture

from thinny import backup, checks, host, instances, move, pbx, pbx_guest, render, settings, system, update
from thinny.registry import Registry, RegistryError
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
    assert 'oifname "thinny-*" ct state != { established, related } drop' in forward
    assert render.firewall("eth0", [], Registry()) == render.firewall("eth0", [])


def test_private_registry_keeps_routes_and_ownership_not_in_repr(tmp_path):
    reg = Registry()
    reg.pbx_id = "owned"
    inst = reg.add("alice", "local", S.port_range)
    inst.pbx = {"token": "test-secret"}
    inst.pbx_profiles["qwen"] = {"token": "profile-secret"}
    inst.pbx_excluded = ["work"]
    path = tmp_path / "instances.json"
    reg.save(path)
    loaded = Registry.load(path)
    assert loaded.pbx_id == "owned" and loaded.get("alice").pbx == inst.pbx
    assert loaded.get("alice").pbx_profiles == inst.pbx_profiles and loaded.get("alice").pbx_excluded == ["work"]
    assert "secret" not in repr(loaded.get("alice"))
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
        if cmd[-1].endswith("/phone/asterisk/pjsip.conf") and "test" in cmd:
            return "", int(cmd[-1] not in incus.containers[cmd[2]]["files"])
        if cmd[:3] == ["incus", "exec", render.PBX] and "head" in cmd:
            return pbx.PIN + "\n", 0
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


@pytest.mark.parametrize("value", ["", "1", "0" * 18, "１２", "+0012", "00-12", "0012\nTHINNY_PBX_CALLER_ID=34"])
def test_setup_rejects_invalid_caller_id_before_changing_anything(server, incus, capsys, value):
    reg, deployments = server
    with settings.SECRETS_ENV.open("a") as f:
        f.write(f"THINNY_PBX_CALLER_ID={value}\n")
    with pytest.raises(settings.SettingsError, match="THINNY_PBX_CALLER_ID") as error:
        pbx.setup(S, reg)
    assert not incus.calls and not deployments
    if len(value) > 1:
        assert value not in str(error.value) + repr(capsys.readouterr())


def test_deployment_uses_the_installer_and_starts_only_after_check(tmp_path, monkeypatch):
    home = tmp_path / "pbx"
    home.mkdir()
    monkeypatch.setattr(pbx_guest, "HOME", home)
    monkeypatch.setattr(pbx_guest, "UNIT", tmp_path / "pbx.service")
    calls = []

    def run(*cmd, **kw):
        calls.append(" ".join(map(str, cmd)))
        return subprocess.CompletedProcess(cmd, 0, "", "")
    revision = "abc"
    monkeypatch.setattr(pbx_guest.subprocess, "check_output", lambda *a, **kw: revision + "\n")
    monkeypatch.setattr(pbx_guest, "run", run)
    monkeypatch.setattr(pbx_guest, "as_pbx", run)
    data = {"sip": {"SIP_USER": "123456", "SIP_PASSWORD": "test-secret"}, "bind": "10.78.1.1",
            "port": 9443, "instances": {"alice": {"allowed_callers": ["420777000111"]}},
            "tokens": {"PBX_TOKEN_alice": "a" * 64}}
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
    assert "token" not in str(config) and "SIP" not in str(config) and "caller_id" not in config
    for path in ("tokens.env", "pbx.json", ".env"):
        assert (home / path).stat().st_mode & 0o777 == 0o600
    assert "User=pbx" in pbx_guest.UNIT.read_text() and "UMask=0077" in pbx_guest.UNIT.read_text()
    data["tokens"]["PBX_TOKEN_alice"] = "b" * 64
    with monkeypatch.context() as patch:
        patch.setattr(pbx_guest.subprocess, "check_output", lambda cmd, **kw: "2 active channels\n" if cmd[0] == "docker" else revision)
        with pytest.raises(RuntimeError, match="busy"):
            pbx_guest.configure(data | {"automatic": True, "sip": None})
        assert (home / "tokens.env").read_text() == "PBX_TOKEN_alice=" + "a" * 64 + "\n"
    pbx_guest.configure(data)
    assert "systemctl restart hermes-3310-pbx" in calls and not any("install-asterisk" in c for c in calls)
    # Membership changes must never renew the certificate under other gateways.
    data["sip"] = None
    calls.clear()
    pbx_guest.configure(data)
    assert not any("openssl" in c for c in calls)
    # A membership change before setup must not mark the new version as running.
    revision = "def"
    pbx_guest.configure(data)
    assert "systemctl restart hermes-3310-pbx" in calls
    data.update(instances={}, tokens={})
    pbx_guest.configure(data)
    assert "systemctl disable --now hermes-3310-pbx" in calls and not (home / "tokens.env").read_text()


def test_only_setup_migrates_a_valid_local_leaf_and_keeps_both_ips_on_renewal(tmp_path, monkeypatch):
    monkeypatch.setattr(pbx_guest, "HOME", tmp_path)
    monkeypatch.setattr(pbx_guest, "UNIT", tmp_path / "pbx.service")
    monkeypatch.setattr(pbx_guest.subprocess, "check_output", lambda *a, **kw: "abc")
    expiring = False

    def run(*cmd, **kw):
        if "-checkend" in cmd and expiring:
            return subprocess.CompletedProcess(cmd, 1)
        if cmd[0] == "openssl":
            return subprocess.run(cmd, check=kw.get("check", True), capture_output=True)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(pbx_guest, "run", run)
    monkeypatch.setattr(pbx_guest, "as_pbx", run)
    data = {"bind": render.PBX_IP, "port": 9443, "instances": {}, "tokens": {}, "sip": {"SIP_USER": "test"}}
    cert = tmp_path / "cert.pem"
    local = pbx_guest.configure(data)
    verify = ["openssl", "verify", "-CAfile", cert, "-verify_ip"]
    assert run(*verify, "127.0.0.1", cert, check=False).returncode
    assert pbx_guest.configure(data | {"sip": None, "remote": True}) == local
    data["remote"] = True
    dual = pbx_guest.configure(data)
    assert dual != local and pbx_guest.configure(data) == dual
    expiring = True
    assert pbx_guest.configure(data) != dual
    for ip in (render.PBX_IP, "127.0.0.1"):
        run(*verify, ip, cert)
    assert "PRIVATE" not in cert.read_text()


def test_guest_provisions_local_speech_before_check_only_for_a_menu(tmp_path, monkeypatch):
    monkeypatch.setattr(pbx_guest, "HOME", tmp_path)
    monkeypatch.setattr(pbx_guest, "UNIT", tmp_path / "pbx.service")
    monkeypatch.setattr(pbx_guest.subprocess, "check_output", lambda *a, **kw: "abc")
    (tmp_path / "cert.pem").write_text("certificate")
    voice = tmp_path / "voices/cs_CZ-jirka-medium.onnx"
    calls = []

    def run(*cmd, **kw):
        calls.append(" ".join(map(str, cmd)))
        if "piper.download_voices" in cmd:
            assert not kw.get("tokens") and not kw.get("docker")
            folder = Path(cmd[cmd.index("--download-dir") + 1])
            folder.mkdir(parents=True, exist_ok=True)
            (folder / voice.name).write_bytes(next(downloads))
            (folder / (voice.name + ".json")).write_text("{}")
        if "-c" in cmd and Path(cmd[-1]).read_bytes() == b"truncated":
            raise subprocess.CalledProcessError(1, cmd)
        if "--check" in cmd and "menu_voice" in json.loads(Path(cmd[-2]).read_text()):
            assert voice.exists() and voice.with_suffix(".onnx.json").exists()

    monkeypatch.setattr(pbx_guest, "run", run)
    monkeypatch.setattr(pbx_guest, "as_pbx", run)
    data = {"bind": render.PBX_IP, "port": 9443, "instances": {"alice": {"allowed_callers": ["420777000111"]}},
            "tokens": {"PBX_TOKEN_alice": "a" * 64}}
    pbx_guest.configure(data)
    assert not any("piper" in cmd for cmd in calls)
    calls.clear()
    data["instances"]["alice"]["menu_label"] = "Vítek"
    data["instances"]["bob"] = {"allowed_callers": ["420777000111"], "menu_label": "Ivet"}
    data["tokens"]["PBX_TOKEN_bob"] = "b" * 64
    downloads = iter((b"truncated", b"model"))
    with pytest.raises(subprocess.CalledProcessError):
        pbx_guest.configure(data)
    assert not voice.exists() and "menu_voice" not in json.loads((tmp_path / "pbx.json").read_text())
    pbx_guest.configure(data)
    assert json.loads((tmp_path / "pbx.json").read_text())["menu_voice"] == str(voice)
    assert any("pip install" in cmd and "piper-tts>=1.3,<2" in cmd and "numpy" in cmd for cmd in calls)
    assert "systemctl restart hermes-3310-pbx" in calls
    calls.clear()
    pbx_guest.configure(data)
    assert not any("download_voices" in cmd or "restart" in cmd for cmd in calls)


ALICE = {"PHONE_PIN": "432100", "PHONE_ALLOWED_CALLERS": "+420777000111,00420777000222",
         "PHONE_HOME_NUMBER": "00420777000111", "VOICE_TOOLS_OPENAI_KEY": "voice-test-key"}
BOB = {"PHONE_PIN": "123400", "PHONE_ALLOWED_CALLERS": "420777000333", "PHONE_HOME_NUMBER": "",
       "VOICE_TOOLS_OPENAI_KEY": "voice-bob"}
SHARING = BOB | {"PHONE_ALLOWED_CALLERS": "00420777000111,420777000333", "PHONE_HOME_NUMBER": "420777000111"}


@pytest.fixture
def clients(server, incus):
    reg, deployments = server
    pbx.setup(S, reg)
    for name in ("alice", "bob-b", "offline"):
        instances.add(S, reg, name, "local", shared_pbx=name != "offline")
    incus.calls.clear()
    return reg, deployments


def test_only_setup_changes_the_private_line_identity(clients, incus, tmp_path, monkeypatch, capsys):
    reg, deployments = clients
    monkeypatch.setattr(pbx_guest, "HOME", tmp_path)
    monkeypatch.setattr(pbx_guest, "UNIT", tmp_path / "pbx.service")
    monkeypatch.setattr(pbx_guest.subprocess, "check_output", lambda *a, **kw: "abc")
    monkeypatch.setattr(pbx_guest, "run", lambda *a, **kw: subprocess.CompletedProcess(a, 0))
    monkeypatch.setattr(pbx_guest, "as_pbx", pbx_guest.run)
    (tmp_path / "cert.pem").write_text("certificate")
    (tmp_path / "key.pem").write_text("private")
    policy = tmp_path / "pbx.json"
    credentials = settings.SECRETS_ENV.read_text()
    caller_id = "00" + "7" * 15
    settings.SECRETS_ENV.write_text(credentials + f"THINNY_PBX_CALLER_ID = {caller_id} \n")
    pbx.setup(S, reg)
    settings.SECRETS_ENV.unlink()
    pbx.connect(S, reg, "alice", ALICE)
    assert caller_id not in str(incus.containers["alice"])
    pbx.rotate(S, reg, "alice")
    pbx.disconnect(S, reg, "alice")
    for data in deployments[1:]:
        pbx_guest.configure(data)
        assert json.loads(policy.read_text())["caller_id"] == caller_id
    assert caller_id not in (tmp_path / ".env").read_text() + (tmp_path / "tokens.env").read_text()
    assert caller_id not in repr(incus.calls) + repr(capsys.readouterr()) + system.LOG_FILE.read_text()

    # An environment-only setup without access to the file is not a request to clear the identity.
    monkeypatch.setenv("THINNY_PBX_SIP_USER", "test-user")
    monkeypatch.setenv("THINNY_PBX_SIP_PASSWORD", "test-password")
    pbx.setup(S, reg)
    pbx_guest.configure(deployments[-1])
    assert json.loads(policy.read_text())["caller_id"] == caller_id
    settings.SECRETS_ENV.write_text(credentials)
    settings.SECRETS_ENV.chmod(0o600)
    pbx.setup(S, reg)
    pbx_guest.configure(deployments[-1])
    assert "caller_id" not in json.loads(policy.read_text())


def test_two_gateways_only_receive_their_own_token_pin_and_public_cert(clients, incus, capsys):
    reg, deployments = clients
    pbx.connect(S, reg, "alice", ALICE)
    pbx.connect(S, reg, "bob-b", BOB)
    server = deployments[-1]
    assert server["instances"] == {
        "alice": {"allowed_callers": ["420777000111", "420777000222"], "home_number": "00420777000111"},
        "bob-b": {"allowed_callers": ["420777000333"]}}
    assert set(server["tokens"]) == {"PBX_TOKEN_alice", "PBX_TOKEN_bob_b"}
    assert "voice-test-key" not in repr(server) and "432100" not in repr(server)
    assert len(set(server["tokens"].values())) == 2
    for name, local in (("alice", ALICE), ("bob-b", BOB)):
        env = instances.env_values(name)
        token = server["tokens"]["PBX_TOKEN_" + name.replace("-", "_")]
        assert len(bytes.fromhex(token)) == 32 and env["PHONE_PBX_TOKEN"] == token
        assert env["PHONE_PIN"] == local["PHONE_PIN"] and env["PHONE_PBX_INSTANCE"] == name
        assert env["PHONE_PBX_URL"] == "wss://10.78.1.1:9443/phone"
        assert incus.containers[name]["files"][env["PHONE_PBX_CA_FILE"]] == "public certificate\n"
        assert incus.containers[name]["hermes_config"]["platforms.phone.enabled"] == "true"
        assert not any(key.startswith("SIP_") for key in env)
        assert all(token not in str(c) for n, c in incus.containers.items() if n != name)
    assert not incus.ran("docker") and not incus.ran("install-asterisk")
    assert not incus.ran("incus exec offline") and incus.ran("websockets")
    assert pbx.status(reg) == 0
    report = repr(capsys.readouterr()) + system.LOG_FILE.read_text() + repr(incus.calls)
    assert not any(secret in report for secret in [*server["tokens"].values(), "voice-test-key", "432100"])


def test_sharing_a_caller_keeps_outbound_numbers_and_credentials_independent(clients):
    reg, deployments = clients
    pbx.connect(S, reg, "bob-b", SHARING, menu_label="Vítek")
    bob = instances.env_values("bob-b")
    pbx.connect(S, reg, "alice", ALICE, menu_label="Ivet")
    pbx.connect(S, reg, "bob-b", SHARING)  # changing other settings keeps the public label
    pbx.setup(S, reg)
    server = deployments[-1]
    assert {name: route["menu_label"] for name, route in server["instances"].items()} == {
        "alice": "Ivet", "bob-b": "Vítek"}
    assert not any(label in str(instances.env_values(name)) for name in ("alice", "bob-b")
                   for label in ("Ivet", "Vítek"))
    for name, local in (("alice", ALICE), ("bob-b", SHARING)):
        route = server["instances"][name]
        env = instances.env_values(name)
        assert route["allowed_callers"][0] == "420777000111"
        assert route["home_number"] == env["PHONE_HOME_NUMBER"] == local["PHONE_HOME_NUMBER"]
        assert env["PHONE_PIN"] == local["PHONE_PIN"]
    assert len(set(server["tokens"].values())) == 2
    pbx.disconnect(S, reg, "alice")
    assert deployments[-1]["instances"] == {"bob-b": {"allowed_callers": ["420777000111", "420777000333"],
                                                      "home_number": "420777000111"}}
    assert instances.env_values("bob-b") == bob


@pytest.mark.parametrize("label", [None, "", " Vítek", "Víte-k1", "Víte  k", "Vít\nek", "a" * 41, "VÍTEK A"])
def test_only_distinct_public_names_can_be_spoken_before_the_pin(clients, label):
    reg, deployments = clients
    pbx.connect(S, reg, "alice", ALICE, menu_label="Vítek-A")
    pbx.connect(S, reg, "bob-b", BOB)  # disjoint routes need no labels
    original = reg.get("bob-b").pbx.copy()
    with pytest.raises(CommandError, match="menu.label"):
        pbx.connect(S, reg, "bob-b", SHARING, menu_label=label)
    assert reg.get("bob-b").pbx == original and len(deployments) == 3
    assert instances.env_values("bob-b")["PHONE_ALLOWED_CALLERS"] == BOB["PHONE_ALLOWED_CALLERS"]


def test_a_menu_needs_an_explicit_label_on_the_previous_gateway_too(clients):
    reg, _ = clients
    pbx.connect(S, reg, "alice", ALICE)
    with pytest.raises(CommandError, match="alice.*--menu-label"):
        pbx.connect(S, reg, "bob-b", SHARING, menu_label="Bob")
    assert not reg.get("bob-b").pbx


def test_remote_routes_survive_registry_writes_without_becoming_tenants(tmp_path):
    path = tmp_path / "instances.json"
    reg = Registry()
    reg.pbx_id = "owned"
    reg.add("alice", "local", S.port_range)
    reg.save(path)
    original = path.read_text()
    reg = Registry.load(path)
    reg.remotes["jb-hermes"] = {"token": "test-secret"}
    reg.save(path)
    assert "instances" not in json.loads(path.read_text())  # old writers must fail closed
    loaded = Registry.load(path)
    assert loaded.remotes == reg.remotes and list(loaded.instances) == ["alice"]
    with pytest.raises(RegistryError, match="jb-hermes"):
        loaded.add("jb-hermes", "local", S.port_range)
    loaded.remotes.clear()
    loaded.save(path)
    assert path.read_text() == original


def test_remote_policy_and_menu_survive_local_changes_without_firewall_access(clients, capsys):
    reg, deployments = clients
    reg.remotes["jb-hermes"] = {"allowed_callers": ["420777000111"], "menu_label": "Jana", "token": "a" * 64}
    before = render.firewall("eth0", [], reg)
    with pytest.raises(CommandError, match="menu.label"):
        pbx.connect(S, reg, "alice", ALICE, menu_label="JANA")
    pbx.connect(S, reg, "alice", ALICE, menu_label="Vítek")
    pbx.rotate(S, reg, "alice")
    assert deployments[-1]["instances"]["jb-hermes"] == {"allowed_callers": ["420777000111"], "menu_label": "Jana"}
    assert deployments[-1]["tokens"]["PBX_TOKEN_jb_hermes"] == "a" * 64
    pbx.disconnect(S, reg, "alice")
    assert deployments[-1]["instances"] == {"jb-hermes": {"allowed_callers": ["420777000111"]}}
    assert render.firewall("eth0", [], reg) == before == render.firewall("eth0", [], Registry(pbx_id="owned"))
    assert pbx.status(reg) == 1  # restored without the server's private forward
    assert "remote" in capsys.readouterr().out


def test_the_limit_is_nine_choices_per_number_not_per_pbx(server):
    reg, deployments = server
    for letter in "abcdefghij":
        inst = reg.add(f"client-{letter}", "local", S.port_range)
        inst.state = "active"
        inst.pbx = {"allowed_callers": ["420777000111"], "menu_label": f"Test {letter}", "token": letter * 64}
    with pytest.raises(CommandError, match="nine"):
        pbx.deploy(reg)
    inst.pbx["allowed_callers"] = ["420777000222"]
    pbx.deploy(reg)
    assert len(deployments[-1]["instances"]) == 10


def test_reapply_repairs_drift_without_rotating_or_restarting_healthy_gateways(clients, incus):
    reg, deployments = clients
    pbx.connect(S, reg, "alice", ALICE)
    before = instances.env_values("alice")
    incus.calls.clear()
    pbx.connect(S, reg, "alice", ALICE)
    pbx.setup(S, reg)
    assert not incus.ran("hermes gateway restart")
    instances.set_env("alice", {"PHONE_PBX_TOKEN": "wrong", "PHONE_PIN": "099909"})
    pbx.setup(S, reg)
    assert instances.env_values("alice") == before | {"PHONE_PIN": "099909"}
    assert incus.ran("hermes gateway restart")
    assert deployments[-1]["tokens"] == deployments[-2]["tokens"]


@pytest.mark.parametrize("caller,home", [("+123;+456", ""), ("", ""), ("420777000555", "00420777000222"),
                                        ("+420777000111,00420777000111", "")])
def test_malformed_routes_never_reach_a_gateway_or_the_pbx(clients, caller, home):
    reg, deployments = clients
    pbx.connect(S, reg, "alice", ALICE)
    with pytest.raises(CommandError):
        pbx.connect(S, reg, "bob-b", BOB | {"PHONE_ALLOWED_CALLERS": caller, "PHONE_HOME_NUMBER": home})
    assert len(deployments) == 2 and not reg.get("bob-b").pbx
    assert "PHONE_PIN" not in instances.env_values("bob-b")


def test_refuses_a_local_line_and_leaves_it_alone(clients):
    reg, deployments = clients
    instances.set_env("offline", {"SIP_PASSWORD": "private"})
    with pytest.raises(CommandError, match="SIP"):
        pbx.connect(S, reg, "offline", ALICE)
    assert len(deployments) == 1 and not reg.get("offline").shared_pbx
    assert instances.env_values("offline")["SIP_PASSWORD"] == "private"


def test_rotation_disconnect_and_disable_revoke_even_with_mixed_clients(clients, incus, monkeypatch):
    monkeypatch.setattr(move, "remote", lambda *a, **k: pytest.fail("must refuse before contacting another server"))
    reg, deployments = clients
    pbx.connect(S, reg, "alice", ALICE)
    pbx.connect(S, reg, "bob-b", BOB)
    before = deployments[-1]["tokens"]
    pbx.rotate(S, reg, "alice")
    after = deployments[-1]["tokens"]
    assert before["PBX_TOKEN_bob_b"] == after["PBX_TOKEN_bob_b"]
    assert before["PBX_TOKEN_alice"] != after["PBX_TOKEN_alice"] == instances.env_values("alice")["PHONE_PBX_TOKEN"]
    with pytest.raises(CommandError, match="disconnect"):
        move.move(S, reg, ["alice"], "elsewhere")
    monkeypatch.setattr(backup, "target", lambda s: None)
    monkeypatch.setattr(backup, "unfinished", lambda *a: None)
    monkeypatch.setattr(backup, "cleanup_snapshot", lambda: None)
    monkeypatch.setattr(backup, "archives", lambda s: pytest.fail("must refuse before contacting backup machine"))
    with pytest.raises(CommandError, match="disconnect"):
        backup.restore(S, reg, "alice")
    pbx.disconnect(S, reg, "alice")
    assert "alice" not in deployments[-1]["instances"] and not reg.get("alice").pbx
    assert "thinny-9120" not in host.FIREWALL_FILE.read_text()
    assert not any(key.startswith("PHONE_") for key in instances.env_values("alice"))
    assert instances.env_values("alice")["VOICE_TOOLS_OPENAI_KEY"] == "voice-test-key"
    incus.calls.clear()
    pbx.disconnect(S, reg, "alice")
    assert not incus.ran("hermes gateway restart")
    instances.disable(S, reg, "bob-b")
    assert not deployments[-1]["tokens"] and not deployments[-1]["instances"]
    assert "tcp dport 9443 accept" not in host.FIREWALL_FILE.read_text()
    assert not reg.get("bob-b").pbx


def test_setup_migrates_all_local_gateways_and_names_remote_trust_refreshes(clients, incus, monkeypatch, capsys):
    reg, deployments = clients
    pbx.connect(S, reg, "alice", ALICE)
    pbx.connect(S, reg, "bob-b", BOB)
    assert not deployments[-1].get("remote")
    original = incus.answer

    def renewed(cmd, input=None):
        result = original(cmd, input)
        return ("new certificate\n", 0) if cmd[-1] == pbx.INSTALLER and "-I" in cmd else result

    monkeypatch.setattr(incus, "answer", renewed)
    pbx.setup(S, reg, allow_remote=True)
    assert deployments[-1]["remote"]
    for name in ("alice", "bob-b"):
        assert incus.containers[name]["files"][instances.env_values(name)["PHONE_PBX_CA_FILE"]] == "new certificate\n"
    reg.remotes["jb-hermes"] = {"allowed_callers": ["123"], "token": "a" * 64, "trust": "previous"}
    with pytest.raises(CommandError, match="allow-remote"):
        pbx.setup(S, reg)
    assert deployments[-1]["remote"]
    assert "refresh PBX invitation (thinny pbx export): jb-hermes" in capsys.readouterr().err


def test_one_broken_client_cannot_block_certificate_renewal_for_another(clients, incus):
    reg, _ = clients
    pbx.connect(S, reg, "alice", ALICE)
    pbx.connect(S, reg, "bob-b", BOB)
    instances.set_env("alice", {"SIP_USER": "x"})
    ca = instances.env_values("bob-b")["PHONE_PBX_CA_FILE"]
    incus.containers["bob-b"]["files"][ca] = "old"
    with pytest.raises(CommandError, match="alice"):
        pbx.setup(S, reg)
    assert incus.containers["bob-b"]["files"][ca] == "public certificate\n"


@pytest.mark.parametrize("problem", ["stopped", "missing", "failed"])
def test_revocation_and_disabling_do_not_require_a_healthy_pbx(clients, incus, monkeypatch, problem):
    reg, deployments = clients
    pbx.connect(S, reg, "alice", ALICE)
    if problem == "stopped":
        incus.containers[render.PBX]["state"] = "STOPPED"
    elif problem == "missing":
        del incus.containers[render.PBX]
    else:
        monkeypatch.setattr(pbx, "in_container", lambda *a, **kw: subprocess.CompletedProcess([], 1, "", ""))
    instances.disable(S, reg, "alice")
    assert not reg.get("alice").pbx and reg.get("alice").state == "disabled"
    assert incus.containers["alice"]["state"] == "STOPPED"
    assert "thinny-9120" not in host.FIREWALL_FILE.read_text()
    assert len(deployments) == 2


def test_a_failed_revoke_blocks_the_nic_and_retries_the_server_policy(clients, incus, monkeypatch):
    reg, deployments = clients
    pbx.connect(S, reg, "alice", ALICE)
    with monkeypatch.context() as patch:
        patch.setattr(pbx, "in_container", lambda *a, **kw: subprocess.CompletedProcess([], 1, "", ""))
        with pytest.raises(CommandError):
            pbx.disconnect(S, reg, "alice")
        assert not reg.get("alice").pbx and "thinny-9120" not in host.FIREWALL_FILE.read_text()
    pbx.disconnect(S, reg, "alice")
    assert not deployments[-1]["tokens"] and "PHONE_PBX_TOKEN" not in instances.env_values("alice")


@pytest.mark.parametrize("problem", ["version", "certificate"])
def test_status_and_doctor_warn_before_an_outdated_runtime_or_expiring_certificate_breaks_calls(
        server, incus, monkeypatch, capsys, problem):
    reg, _ = server
    pbx.setup(S, reg)
    original = incus.answer

    def answer(cmd, input=None):
        if "head" in cmd and problem == "version":
            return "older\n", 0
        if "-checkend" in cmd and problem == "certificate":
            return "", 1
        return original(cmd, input)
    monkeypatch.setattr(incus, "answer", answer)
    capsys.readouterr()
    assert pbx.status(reg) == 1
    assert problem in capsys.readouterr().out
    assert any(problem in message and fix == "thinny pbx setup" for _, message, fix in checks.shared_pbx(S, reg))


def test_a_failed_voice_setup_can_be_retried_without_reissuing_a_secret(clients, monkeypatch, incus):
    reg, deployments = clients
    with monkeypatch.context() as patch:
        def fail(*a):
            raise CommandError("voice failed")
        patch.setattr(instances, "configure_voice", fail)
        with pytest.raises(CommandError, match="voice failed"):
            pbx.connect(S, reg, "alice", ALICE)
    pbx.connect(S, reg, "alice", ALICE)
    assert deployments[-2]["tokens"] == deployments[-1]["tokens"]
    assert incus.containers["alice"]["hermes_config"]["platforms.phone.enabled"] == "true"
    assert incus.ran("hermes gateway restart")


def test_a_previous_local_asterisk_is_not_silently_adopted(clients, incus):
    reg, deployments = clients
    incus.containers["offline"]["files"]["/home/offline/.hermes/phone/asterisk/pjsip.conf"] = "local"
    with pytest.raises(CommandError, match="Asterisk"):
        pbx.connect(S, reg, "offline", ALICE)
    assert len(deployments) == 1


def test_server_failure_never_enrolls_or_discloses_a_token(clients, incus, monkeypatch):
    reg, _ = clients
    monkeypatch.setattr(pbx, "in_container", lambda *a, **k: subprocess.CompletedProcess([], 1, k.get("input"), ""))
    with pytest.raises(CommandError, match="menu voice") as failure:
        pbx.connect(S, reg, "alice", ALICE)
    assert not reg.get("alice").pbx and "PBX_TOKEN" not in str(failure.value)
    assert "PHONE_PBX_TOKEN" not in instances.env_values("alice")
    assert "thinny-9120" not in host.FIREWALL_FILE.read_text()


@pytest.mark.skipif(not os.getenv("THINNY_3310_CHECKOUT"), reason="needs a local shared-PBX 3310 checkout")
@pytest.mark.parametrize("menu", [False, True])
def test_real_3310_config_tls_and_asterisk_render_only(clients, tmp_path, monkeypatch, menu):
    """Use a trusted checkout, openssl, envsubst and websockets. No Incus, daemon, provider or phone."""
    if menu and not os.getenv("THINNY_PBX_VOICES"):
        pytest.skip("needs local Czech Piper model and dependencies")
    reg, deployments = clients
    pbx.connect(S, reg, "alice", ALICE, menu_label="Vítek")
    pbx.connect(S, reg, "bob-b", SHARING if menu else BOB, menu_label="Ivet")
    if not menu:
        monkeypatch.setenv("THINNY_PBX_CALLER_ID", "00")
    pbx.setup(S, reg)
    reg.remotes["jb-hermes"] = {"allowed_callers": ["420777000444"], "menu_label": "Jana", "token": "d" * 64}
    if menu:
        reg.get("alice").pbx_profiles["qwen"] = {"token": "f" * 64, "menu_label": "Work"}
    pbx.deploy(reg, deployments[-1]["sip"], deployments[-1]["caller_id"])
    root = Path(os.environ["THINNY_3310_CHECKOUT"]).resolve()
    home = tmp_path / "private"
    home.mkdir(mode=0o700)
    monkeypatch.setattr(pbx_guest, "HOME", home)
    monkeypatch.setattr(pbx_guest, "ROOT", root)
    monkeypatch.setattr(pbx_guest, "SERVER", (sys.executable, root / "pbx_server.py", "--config"))
    monkeypatch.setattr(pbx_guest, "UNIT", tmp_path / "pbx.service")
    env = {"PATH": os.environ["PATH"], "HOME": str(home), "HERMES_HOME": str(home), "PYTHONDONTWRITEBYTECODE": "1",
           "PYTHONPATH": os.getenv("PYTHONPATH", "")}

    if menu:
        (home / "voices").symlink_to(Path(os.environ["THINNY_PBX_VOICES"]).resolve())

    def as_user(*cmd, tokens=None, docker=False):
        assert "piper.download_voices" not in cmd  # offline only
        if docker:
            assert cmd[0] == root / "install-asterisk.sh"
            cmd = (*cmd, "--render-only")
        subprocess.run(cmd, check=True, env=env | (tokens or {}), cwd=home, stdout=subprocess.DEVNULL)
    monkeypatch.setattr(pbx_guest, "as_pbx", as_user)
    monkeypatch.setattr(pbx_guest, "run", lambda *cmd: None)  # chown/systemctl
    cert = pbx_guest.configure(deployments[-1])
    assert cert == (home / "cert.pem").read_text()
    for ip in (render.PBX_IP, "127.0.0.1"):
        subprocess.run(["openssl", "verify", "-CAfile", home / "cert.pem", "-verify_ip", ip, home / "cert.pem"], check=True)
    tokens = dict(line.split("=", 1) for line in (home / "tokens.env").read_text().splitlines())
    as_user(*pbx_guest.SERVER, home / "pbx.json", "--check", tokens=tokens)
    # Render a request away from any outgoing spool, using the broker's checked policy.
    as_user(sys.executable, "-c", """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from asterisk_io import write_call_file
from pbx_config import load_config
config = load_config(Path('pbx.json'))
write_call_file(Path('preview.call'), 'preview', config.homes['alice'], config.caller_id)
""", root, tokens=tokens)
    preview = (home / "preview.call").read_text().splitlines()
    assert f"Channel: Local/{ALICE['PHONE_HOME_NUMBER']}@hermes-callout/n" in preview
    assert [line for line in preview if "__CALLER_ID=" in line] == ([] if menu else ["Setvar: __CALLER_ID=00"])
    asterisk = home / "phone/asterisk"
    assert "bind=10.78.1.1:5071" in (asterisk / "pjsip.conf").read_text()
    assert "127.0.0.1:9094" in (asterisk / "extensions.conf").read_text()
    original = (home / "pbx.json").read_text()
    # Check the real keypad policy even on machines without a local Piper model. No speech or call.
    reg.remotes["jb-hermes"]["allowed_callers"] = ["420777000111"]
    reg.get("alice").pbx_profiles["qwen"] = {"token": "f" * 64, "menu_label": "Work"}
    pbx.deploy(reg)
    shared = json.loads(original) | {"instances": deployments[-1]["instances"], "menu_voice": str(home / "voice.onnx")}
    (home / "shared.json").write_text(json.dumps(shared))
    as_user(sys.executable, "-c", """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from pbx_config import load_config
config = load_config(Path('shared.json'))
choices = ('alice', 'bob-b', 'jb-hermes') if 'bob-b' in config.labels else ('alice', 'jb-hermes')
assert config.matches('777000111') == (sys.argv[2], *choices)
assert config.labels[sys.argv[2]] == 'Work'
assert 'jb-hermes' not in config.homes and config.labels['jb-hermes'] == 'Jana'
""", root, pbx.route_id("alice", "qwen"), tokens=deployments[-1]["tokens"])
    reg.get("alice").pbx_profiles.clear()
    reg.remotes["jb-hermes"]["allowed_callers"] = ["420777000444"]
    pbx.deploy(reg)  # route change, not setup
    # The same international number on two instances is valid; a second meaning for its
    # domestic alias, or two spellings in one allow-list, must not replace the live policy.
    for invalid in (["777000111"], ["420777000111", "+420777000111"]):
        route = deployments[-1]["instances"]["bob-b"]
        route.pop("home_number", None)
        route["allowed_callers"] = invalid
        with pytest.raises(subprocess.CalledProcessError):
            pbx_guest.configure(deployments[-1])
        assert (home / "pbx.json").read_text() == original
