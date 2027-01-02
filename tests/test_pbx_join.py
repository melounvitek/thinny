import json
import os
import socket
import subprocess
from unittest.mock import patch

import pytest

from test_instances import S, incus  # noqa: F401 - fake Incus

from thinny import backup, checks, host, instances, move, pbx, render, system, update
from thinny.registry import Registry, RegistryError
from thinny.system import CommandError

IP = "100.80.1.5"
TOKEN = "ab" * 32
ROUTE = {"allowed_callers": ["420777000111"], "menu_label": "Jana"}


def leaf(addresses="IP:10.78.1.1,IP:127.0.0.1", ca="FALSE"):
    return subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "365",
                           "-subj", "/CN=thinny-pbx", "-addext", f"subjectAltName={addresses}", "-addext",
                           f"basicConstraints=critical,CA:{ca}", "-keyout", os.devnull],
                          capture_output=True, text=True, check=True).stdout


@pytest.fixture(scope="module")
def cert():
    return leaf()


@pytest.fixture
def invite(tmp_path, cert):
    path = tmp_path / "jb.json"
    path.write_text(json.dumps({"version": 1, "id": "jb-hermes", "token": TOKEN, "server_ip": IP,
                                "certificate": cert, "revision": pbx.PIN, "route": ROUTE}))
    path.chmod(0o600)
    return path


def test_read_only_one_private_server_export(invite):
    assert pbx.invitation(invite) == json.loads(invite.read_text())


@pytest.mark.parametrize("problem", ["world", "owner", "link", "fifo", "huge", "duplicate", "syntax", "nested"])
def test_private_file_only(invite, problem, monkeypatch):
    if problem == "world":
        invite.chmod(0o640)
    elif problem == "owner":
        monkeypatch.setattr(os, "geteuid", lambda: -1)
    elif problem == "link":
        invite.symlink_to(invite.rename(invite.with_suffix(".old")))
    elif problem == "fifo":
        invite.unlink()
        os.mkfifo(invite, 0o600)
    elif problem == "huge":
        invite.write_text(invite.read_text() + " " * 100000)
    elif problem == "duplicate":
        invite.write_text('{"token":"bad",' + invite.read_text()[1:])
    elif problem == "syntax":
        invite.write_text(TOKEN)
    else:
        invite.write_text("[" * 2000)
    with pytest.raises(CommandError) as error:
        pbx.invitation(invite)
    assert TOKEN not in str(error.value)


@pytest.mark.parametrize("change", [
    {"version": True}, {"version": 2}, {"revision": pbx.PIN[:12]}, {"id": "thinny-pbx"}, {"id": TOKEN},
    {"token": "ab" * 31}, {"token": "x" * 64}, {"server_ip": "127.0.0.1"}, {"server_ip": "100.128.0.1"},
    {"server_ip": IP + ":123"}, {"server_ip": "100.100.100.100"}, {"server_ip": 1682964741}, {"port": 9443},
    {"route": []}, {"route": ROUTE | {"home_number": "420777000111"}}, {"route": ROUTE | {"menu_label": None}},
    {"route": ROUTE | {"menu_label": "bad\nname"}}, {"route": ROUTE | {"allowed_callers": []}},
    {"route": ROUTE | {"allowed_callers": ["+420777000111"]}}, {"route": ROUTE | {"allowed_callers": [1]}},
    {"route": ROUTE | {"allowed_callers": ["420777000111", "777000111"]}},
    {"route": ROUTE | {"allowed_callers": ["420777000111"] * 2}},
])
def test_accept_only_exact_inbound_contract(invite, change):
    invite.write_text(json.dumps(json.loads(invite.read_text()) | change))
    with pytest.raises(CommandError) as error:
        pbx.invitation(invite)
    assert TOKEN not in str(error.value)


@pytest.mark.parametrize("bad", ["local", "loopback", "ca", "chain", "private", "invalid"])
def test_require_one_dual_san_leaf(invite, cert, bad):
    if bad == "local":
        cert = leaf("IP:10.78.1.1")
    elif bad == "loopback":
        cert = leaf("IP:127.0.0.1")
    elif bad == "ca":
        cert = leaf(ca="TRUE")
    elif bad == "chain":
        cert += cert
    elif bad == "private":
        cert += f"-----BEGIN PRIVATE KEY-----\n{TOKEN}\n"
    else:
        cert = cert[:50] + "!" + cert[51:]
    invite.write_text(json.dumps(json.loads(invite.read_text()) | {"certificate": cert}))
    with pytest.raises(CommandError) as error:
        pbx.invitation(invite)
    assert TOKEN not in str(error.value)


SAVE = Registry.save
VOICE = {"PHONE_PIN": "087643"}
PROXY = {"type": "proxy", "bind": "instance", "listen": "tcp:127.0.0.1:9443", "connect": f"tcp:{IP}:9443"}
DEVICE = "thinny-phone"
CA = "/home/alice/.hermes/pbx.crt"
NEW_IP = "100.80.1.6"


def no_prompt():
    pytest.fail("unexpected prompt")


@pytest.fixture
def gateway(incus, monkeypatch, tmp_path):
    reg = Registry()
    monkeypatch.setattr(host, "firewall", lambda *a: pytest.fail("unexpected firewall change"))
    monkeypatch.setattr(move, "remote", lambda *a, **kw: pytest.fail("unexpected move"))
    incus.registry = tmp_path / "private/registry"
    monkeypatch.setattr(Registry, "save", lambda self: SAVE(self, incus.registry))
    instances.add(S, reg, "alice", "local")  # an existing instance without SIP
    guest = incus.containers["alice"]
    guest["devices"]["root"] = {"type": "disk", "pool": "thinny-alice"}
    incus.calls.clear()
    incus.peers = [IP, NEW_IP]
    monkeypatch.setattr(host, "tailscale_status", lambda: {"Peer": {"server": {"TailscaleIPs": incus.peers}}})
    original = incus.answer

    def answer(cmd, input=None):
        if cmd[:4] == ["ip", "-4", "route", "get"]:
            return f"{cmd[4]} dev {getattr(incus, 'route', 'tailscale0')} table 52", 0
        if cmd[:2] == ["incus", "query"] and cmd[-1] == "/1.0/instances/alice":
            devices = guest["devices"]
            return json.dumps({"devices": devices, "expanded_devices": devices | guest.get("profile", {})}), 0
        if cmd[:4] == ["incus", "config", "device", "remove"]:
            del guest["devices"][cmd[5]]
            return "", 0
        if cmd[:3] == ["incus", "exec", "alice"]:
            if cmd[-1].endswith("/phone/asterisk/pjsip.conf") and "test" in cmd:
                return "", int(cmd[-1] not in guest["files"])
            if cmd[-2:] == ["rev-parse", "HEAD"]:
                return guest.get("revision", pbx.PIN), 0
            if "diff" in cmd:
                return "", int(guest.get("dirty", False))
            if "websockets" in str(cmd):
                return "", int(guest.get("broken", False))
            if cmd[-3:] == ["plugins", "list", "--json"]:
                return json.dumps([{"name": "model-guard", "status": "enabled"},
                                   {"name": "hermes-3310", "status": guest.get("plugin", "enabled")}]), 0
            if "socket" in cmd[-1]:
                return "", int(guest.get("busy", False))
        return original(cmd, input)

    monkeypatch.setattr(incus, "answer", answer)
    return reg, guest


def test_join_only_the_selected_guest_and_refresh_without_resetting_voice(gateway, invite, cert, incus, capsys):
    reg, guest = gateway
    old = instances.env_values("alice")
    before = render.firewall("eth0", [], reg)
    pbx.join(S, reg, "alice", invite, lambda: VOICE)
    env = instances.env_values("alice")
    assert env == old | VOICE | {"PHONE_PBX_INSTANCE": "jb-hermes", "PHONE_PBX_TOKEN": TOKEN,
                                 "PHONE_PBX_URL": "wss://127.0.0.1:9443/phone", "PHONE_PBX_CA_FILE": CA,
                                 "PHONE_ALLOWED_CALLERS": "420777000111", "PHONE_HOME_NUMBER": ""}
    assert guest["files"][CA] == cert and guest["devices"][DEVICE] == PROXY
    assert guest["hermes_config"]["platforms.phone.enabled"] == "true" and incus.ran("gateway restart")
    reg = Registry.load(incus.registry)
    inst = reg.get("alice")
    assert inst.shared_pbx and inst.remote_pbx["id"] == "jb-hermes" and not inst.pbx and not reg.remotes
    assert render.firewall("eth0", [], reg) == before
    assert not any(incus.ran(c) for c in ("docker", "nft", "asterisk.sh", "tailscale serve", "incus exec thinny-pbx"))
    for secret in [TOKEN, *VOICE.values()]:
        assert secret not in repr(incus.calls) + repr(capsys.readouterr()) + system.LOG_FILE.read_text() + incus.registry.read_text()
    guest["hermes_config"]["tts.provider"] = "custom"
    instances.set_env("alice", {"PHONE_PIN": "999999"})
    incus.calls.clear()
    pbx.join(S, reg, "alice", invite, no_prompt)
    assert not any(incus.ran(c) for c in ("device add", "gateway restart", "config set", "cat >"))
    new = leaf()
    invite.write_text(json.dumps(json.loads(invite.read_text()) | {"server_ip": NEW_IP, "certificate": new, "token": "cd" * 32}))
    pbx.join(S, reg, "alice", invite, no_prompt)
    assert guest["devices"][DEVICE] == PROXY | {"connect": f"tcp:{NEW_IP}:9443"}
    assert guest["files"][CA] == new and incus.ran("gateway restart")
    assert guest["hermes_config"]["tts.provider"] == "custom"
    assert instances.env_values("alice") == env | {"PHONE_PIN": "999999", "PHONE_PBX_TOKEN": "cd" * 32}


@pytest.mark.parametrize("problem", ["pending", "stopped", "pool", "eth0", "port", "local", "line", "sip", "asterisk",
                                     "peer", "route", "pin", "dirty", "deps", "disabled", "device", "inherited", "listener",
                                     "alias", "quoted", "other"])
def test_no_changes_or_prompts_for_incompatible_target(gateway, invite, incus, problem):
    reg, guest = gateway
    inst = reg.get("alice")
    if problem == "pending":
        inst.state = "pending"
    elif problem == "stopped":
        guest["state"] = "STOPPED"
    elif problem == "pool":
        guest["devices"]["root"]["pool"] = "foreign"
    elif problem == "eth0":
        del guest["devices"]["eth0"]
    elif problem == "port":
        inst.port = 9443
    elif problem == "local":
        inst.pbx = {"token": "existing"}
    elif problem == "other":
        reg.add("bob", "local", S.port_range).remote_pbx = {"id": "jb-hermes"}
    elif problem in ("sip", "line", "alias", "quoted"):
        key = {"sip": " export SIP_USER ", "line": "PHONE_PBX_TOKEN", "alias": "export PHONE_PIN", "quoted": "'SIP_USER'"}
        instances.set_env("alice", {key[problem]: "x"})
    elif problem == "asterisk":
        guest["files"]["/home/alice/.hermes/phone/asterisk/pjsip.conf"] = "local"
    elif problem == "peer":
        incus.peers.clear()
    elif problem == "route":
        incus.route = "eth0"
    elif problem == "pin":
        guest["revision"] = "f" * 40
    elif problem == "dirty":
        guest["dirty"] = True
    elif problem == "deps":
        guest["broken"] = True
    elif problem == "disabled":
        guest["plugin"] = "disabled"
    elif problem == "device":
        guest["devices"][DEVICE] = PROXY
    elif problem == "inherited":
        guest["profile"] = {DEVICE: PROXY}
    else:
        guest["busy"] = True
    before = json.dumps(guest)
    incus.calls.clear()
    with pytest.raises((CommandError, RegistryError)):
        pbx.join(S, reg, "alice", invite, no_prompt)
    assert not inst.remote_pbx and json.dumps(guest) == before and not instances._pending()


@pytest.mark.parametrize("failure", ["voice", "cert", "env", "proxy", "restart"])
def test_join_can_resume_at_each_boundary_without_leaking_guest_errors(gateway, invite, incus, monkeypatch, failure):
    reg, guest = gateway
    match = {"voice": "hermes config set", "cert": CA, "env": ".env", "proxy": "device add", "restart": "gateway restart"}
    original = incus.answer

    def fail(cmd, input=None):
        if match[failure] in " ".join(cmd) and (failure not in ("cert", "env") or input):
            raise CommandError(TOKEN)
        return original(cmd, input)

    with monkeypatch.context() as patch:
        patch.setattr(incus, "answer", fail)
        with pytest.raises(CommandError) as error:
            pbx.join(S, reg, "alice", invite, lambda: VOICE)
        assert TOKEN not in str(error.value)
    reg = Registry.load(incus.registry)
    assert reg.get("alice").remote_pbx
    pbx.join(S, reg, "alice", invite, no_prompt if "PHONE_PIN" in instances.env_values("alice") else lambda: VOICE)
    assert guest["devices"][DEVICE] == PROXY and not instances._pending()
    assert instances.env_values("alice")["PHONE_PIN"] == VOICE["PHONE_PIN"] and incus.ran("gateway restart")


@pytest.fixture
def joined(gateway, invite, incus):
    pbx.join(S, gateway[0], "alice", invite, lambda: VOICE)
    incus.calls.clear()
    return gateway


def test_local_setup_cannot_claim_a_remote_client(joined, invite, incus, monkeypatch):
    reg, guest = joined
    original = instances.env_values("alice")
    incus.calls.clear()
    for action in (lambda: pbx.connect(S, reg, "alice", VOICE), lambda: pbx.rotate(S, reg, "alice"),
                   lambda: backup.restore(S, reg, "alice"), lambda: move.move(S, reg, [], "elsewhere")):
        with pytest.raises(CommandError):
            action()
    invite.write_text(json.dumps(json.loads(invite.read_text()) | {"id": "another"}))
    with pytest.raises(CommandError):
        pbx.join(S, reg, "alice", invite, no_prompt)
    assert not incus.calls
    deployments = []
    monkeypatch.setattr(pbx, "in_container", lambda *a, **kw: deployments.append(json.loads(kw["input"])) or
                        subprocess.CompletedProcess([], 0, "local"))
    reg.pbx_id = "owned"
    pbx.deploy(reg)
    assert not deployments[0]["instances"] and not deployments[0]["tokens"]
    assert "thinny-9120" not in render.firewall("eth0", [], reg)
    assert instances.env_values("alice") == original


def test_status_and_update_check_the_client_without_a_local_pbx(joined, incus, capsys):
    reg, guest = joined
    capsys.readouterr()
    assert pbx.status(reg) == 0
    out = capsys.readouterr().out
    assert "alice" in out and "jb-hermes" in out and "setup" not in out and TOKEN not in out
    guest["broken"] = True
    with pytest.raises(CommandError, match="websockets"):
        update.install(S, reg.get("alice"), "v3", "abc123")
    assert incus.ran("websockets") and not incus.ran("docker")
    guest["broken"] = False
    guest["plugin"] = "disabled"
    update.install(S, reg.get("alice"), "v3", "abc123")  # an opt-out cannot hold back other gateways
    assert pbx.status(reg) == 1
    guest["plugin"] = "enabled"
    del guest["devices"][DEVICE]
    assert pbx.status(reg) == 1 and "join" in capsys.readouterr().out
    assert any("alice" in message and "join" in fix for _, message, fix in checks.shared_pbx(S, reg))


def test_disconnect_is_local_only_and_preserves_speech_key(joined, incus, capsys):
    reg, guest = joined
    incus.peers.clear()
    instances.set_env("alice", {"VOICE_TOOLS_OPENAI_KEY": "existing-key"})
    pbx.disconnect(S, reg, "alice")
    assert "revoke" in capsys.readouterr().out and not Registry.load(incus.registry).get("alice").remote_pbx
    env = instances.env_values("alice")
    assert not any(key.startswith("PHONE_") for key in env) and env["VOICE_TOOLS_OPENAI_KEY"] == "existing-key"
    assert DEVICE not in guest["devices"] and CA not in guest["files"]
    assert guest["hermes_config"]["platforms.phone.enabled"] == "false" and incus.ran("gateway restart")
    assert not incus.ran("nft") and not incus.ran("thinny-pbx")
    pbx.disconnect(S, reg, "alice")  # an operator retry must not reconfigure a local PBX or firewall


def test_rejoin_can_probe_the_previous_proxy_port_during_time_wait(joined, invite, incus, monkeypatch):
    reg, _ = joined
    pbx.disconnect(S, reg, "alice")
    original = incus.answer

    def answer(cmd, input=None):
        if "socket" in cmd[-1] and "-c" in cmd:
            with patch("socket.socket") as sock:
                exec(cmd[-1], {})
                sock.return_value.setsockopt.assert_called_once_with(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.return_value.bind.assert_called_once_with(("127.0.0.1", 9443))
        return original(cmd, input)

    monkeypatch.setattr(incus, "answer", answer)
    pbx.join(S, reg, "alice", invite, lambda: VOICE)


def test_a_failed_env_reread_does_not_replace_other_credentials(gateway, invite, monkeypatch):
    reg, guest = gateway
    before = instances.env_values("alice")
    original = instances._env_lines
    reads = 0

    def lose_file(name, profile):
        nonlocal reads
        reads += 1
        return original(name, profile) if reads == 1 else []

    with monkeypatch.context() as patch:
        patch.setattr(instances, "_env_lines", lose_file)
        with pytest.raises(CommandError):
            pbx.join(S, reg, "alice", invite, lambda: VOICE)
    assert instances.env_values("alice") == before and DEVICE not in guest["devices"]


def test_changed_device_is_never_replaced_or_removed(joined, invite, incus):
    reg, guest = joined
    guest["devices"][DEVICE]["connect"] = "tcp:127.0.0.1:1234"
    with pytest.raises(CommandError):
        pbx.join(S, reg, "alice", invite, no_prompt)
    with pytest.raises(CommandError):
        pbx.disconnect(S, reg, "alice")
    assert not incus.ran("config device remove") and not incus.ran("config device set")
    assert instances.env_values("alice")["PHONE_PBX_TOKEN"] == TOKEN


@pytest.mark.parametrize("failure", ["device remove", "config set", "gateway restart"])
def test_disconnect_retry_keeps_ownership_until_cleanup_succeeds(joined, invite, incus, monkeypatch, failure):
    reg, guest = joined
    original = incus.answer

    def fail(cmd, input=None):
        if failure in " ".join(cmd):
            raise CommandError(TOKEN)
        return original(cmd, input)

    with monkeypatch.context() as patch:
        patch.setattr(incus, "answer", fail)
        with pytest.raises(CommandError) as error:
            pbx.disconnect(S, reg, "alice")
        assert TOKEN not in str(error.value)
    reg = Registry.load(incus.registry)
    assert reg.get("alice").remote_pbx and pbx.status(reg) == 1
    with pytest.raises(CommandError):
        pbx.join(S, reg, "alice", invite, no_prompt)
    pbx.disconnect(S, reg, "alice")
    assert DEVICE not in guest["devices"] and CA not in guest["files"]
    assert not instances._pending() and not reg.get("alice").remote_pbx


def test_disable_can_finish_local_cleanup_after_stopping_a_broken_guest(joined, monkeypatch):
    reg, guest = joined

    def fail(*a, **kw):
        raise CommandError("broken guest")

    with monkeypatch.context() as m:
        m.setattr(instances, "set_env", fail)
        m.setattr(instances, "settings_for", lambda *a: pytest.fail("disable must not need a valid policy"))
        instances.disable(S, reg, "alice")
    assert guest["state"] == "STOPPED" and DEVICE not in guest["devices"]
    assert reg.get("alice").remote_pbx["pending"] == "disconnect"
    pbx.disconnect(S, reg, "alice")
    assert not reg.get("alice").remote_pbx


@pytest.mark.parametrize("stopped", [True, False])
def test_disable_and_remove_do_not_require_the_server(joined, incus, monkeypatch, stopped):
    reg, guest = joined
    if stopped:
        guest["state"] = "STOPPED"
    instances.disable(S, reg, "alice")
    assert guest["state"] == "STOPPED" and DEVICE not in guest["devices"]
    assert not reg.get("alice").remote_pbx and not incus.ran("gateway restart")
    if not stopped:
        assert TOKEN not in str(guest["files"])
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: "alice")
    instances.remove(S, reg, "alice")
    assert reg.get("alice").state == "removed" and "alice" not in incus.containers
