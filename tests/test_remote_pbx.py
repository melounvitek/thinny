import dataclasses
import json
import os

import pytest
from test_pbx import ALICE, S, clients, incus, server  # noqa: F401 - fake Incus and shared PBX

from thinny import host, instances, pbx, proxy, render, system
from thinny.registry import RegistryError
from thinny.system import CommandError

IP = "100.80.1.5"
CERT = "-----BEGIN CERTIFICATE-----\nY2VydA==\n-----END CERTIFICATE-----\n"
FORWARD = {"TCPForward": "127.0.0.1:9443"}
PROXY = {"type": "proxy", "listen": "tcp:127.0.0.1:9443", "connect": "tcp:10.78.1.1:9443", "bind": "host"}
RECONCILE = host.reconcile_access


@pytest.fixture
def tailnet(clients, incus, monkeypatch, tmp_path):
    status = {"Self": {"TailscaleIPs": [IP, "fd7a:115c:a1e0::1234"]}}
    serve = {"TCP": {"443": {"HTTPS": True}}, "AllowFunnel": {"other:443": True}}
    monkeypatch.setattr(host, "tailscale_status", lambda: status)
    monkeypatch.setattr(host, "CADDYFILE", tmp_path / "caddy")
    original = incus.answer

    def answer(cmd, input=None):
        if cmd[:3] == ["incus", "exec", render.PBX]:
            if "test" in cmd and cmd[-1].endswith("/restart"):
                return "", int(getattr(incus, "pending", False))
            if "openssl" in cmd and "-verify_ip" in cmd:
                return "", int(cmd[-2] == getattr(incus, "missing_san", None))
            if "openssl" in cmd and "-outform" in cmd:
                return getattr(incus, "public_cert", CERT), 0
            if cmd[-2:] == ["rev-parse", "HEAD"]:
                return getattr(incus, "revision", pbx.PIN), 0
            if cmd[-2:] == ["-I", pbx.INSTALLER]:
                original(cmd, input)
                return getattr(incus, "public_cert", CERT), int(getattr(incus, "reject", False))
        if cmd[0] == "ss":
            return getattr(incus, "listeners", ""), 0
        if cmd[:2] == ["tailscale", "serve"]:
            if cmd[2:] == ["status", "--json"]:
                return getattr(incus, "serve_json", json.dumps(serve)), 0
            if cmd[2:] == ["--bg", "--tcp=9443", "tcp://127.0.0.1:9443"]:
                serve["TCP"]["9443"] = FORWARD
            elif cmd[2:] == ["--tcp=9443", "off"]:
                del serve["TCP"]["9443"]
            else:
                pytest.fail(f"unexpected Tailscale change: {cmd}")
            return "", 0
        if cmd[:5] == ["incus", "config", "device", "remove", render.PBX]:
            del incus.containers[render.PBX]["devices"][cmd[5]]
            return "", 0
        return original(cmd, input)

    monkeypatch.setattr(incus, "answer", answer)
    return status, serve, incus.containers[render.PBX]["devices"]


@pytest.mark.parametrize("empty", ["", "null", "{}"])
def test_no_existing_serve_config(clients, tailnet, incus, empty):
    incus.serve_json = empty
    assert pbx.preflight(S, clients[0]) == IP


def test_publish_and_reconcile_only_raw_private_tcp_on_the_owned_pbx(clients, tailnet, incus):
    reg, _ = clients
    _, serve, devices = tailnet
    reg.pbx_ip = pbx.preflight(S, reg)
    assert reg.pbx_ip == IP
    pbx.publish(S, reg)
    assert devices["remote"] == PROXY and serve["TCP"]["9443"] == FORWARD
    assert incus.index("incus config device add thinny-pbx remote") < incus.index("tailscale serve --bg")
    incus.calls.clear()
    pbx.publish(S, reg)
    RECONCILE(S, reg)
    assert not incus.ran("serve --bg") and not incus.ran("device add")
    del serve["TCP"]["9443"]
    pbx.publish(S, reg)
    assert serve["TCP"]["9443"] == FORWARD
    pbx.unpublish(reg)
    assert "remote" not in devices and serve == {"TCP": {"443": {"HTTPS": True}}, "AllowFunnel": {"other:443": True}}


@pytest.mark.parametrize("conflict", ["https", "forward", "funnel", "foreground", "web", "device", "foreign", "range",
                                      "dashboard", "tunnel", "public", "ipv6", "stopped", "listener"])
def test_remote_preflight_never_adopts_an_existing_listener_or_unsafe_endpoint(clients, tailnet, incus, conflict):
    reg, _ = clients
    status, serve, devices = tailnet
    s = S
    if conflict in ("https", "forward"):
        serve["TCP"]["9443"] = FORWARD if conflict == "forward" else {"HTTPS": True}
    elif conflict == "funnel":
        serve["AllowFunnel"]["host.ts.net:9443"] = True
    elif conflict == "foreground":
        serve["Foreground"] = {"123": {"TCP": {"9443": FORWARD}}}
    elif conflict == "web":
        serve["Web"] = {"host:443": {"Handlers": {"/": {"Proxy": "https://127.0.0.1:9443"}}}}
    elif conflict == "device":
        devices["remote"] = PROXY
    elif conflict == "foreign":
        reg.pbx_id = "other"
    elif conflict == "range":
        s = dataclasses.replace(S, port_range=(9120, 9500))
    elif conflict == "dashboard":
        s = dataclasses.replace(S, dashboard_enabled=True, dashboard_port=9443)
    elif conflict == "tunnel":
        s = dataclasses.replace(S, tunnel_port=9443)
    elif conflict == "listener":
        incus.listeners = "LISTEN 0 128 0.0.0.0:9443 0.0.0.0:*\n"
    elif conflict == "stopped":
        status.clear()
    else:
        status["Self"]["TailscaleIPs"] = ["1.1.1.1" if conflict == "public" else "::1"]
    with pytest.raises(CommandError):
        pbx.preflight(s, reg)
    assert not incus.ran("serve --bg") and not incus.ran("device add")


@pytest.mark.parametrize("port", [9442, 9443])
def test_pbx_and_inference_ports_cannot_overlap_in_either_order(clients, tailnet, port):
    reg, _ = clients
    s = dataclasses.replace(S, proxy_access="all", proxy_port=port)
    with pytest.raises(CommandError, match="9443"):
        pbx.preflight(s, reg)
    reg.pbx_ip = IP
    with pytest.raises(CommandError, match="9443"):
        proxy.apply(s, reg)


def test_no_takeover_on_drift_or_cleanup(clients, tailnet, incus):
    reg, _ = clients
    _, serve, devices = tailnet
    reg.pbx_ip = IP
    pbx.publish(S, reg)
    serve["TCP"]["9443"] = {"TCPForward": "localhost:8443"}
    with pytest.raises(CommandError):
        pbx.unpublish(reg)
    assert "remote" not in devices and serve["TCP"]["9443"] == {"TCPForward": "localhost:8443"}
    with pytest.raises(CommandError):
        RECONCILE(dataclasses.replace(S, port_range=(9300, 9500)), reg)
    assert not incus.ran("off")


def invite(reg, path, name="jb-hermes", label="Jana"):
    pbx.invite(S, reg, name, path, callers="+420777000111", menu_label=label)
    return json.loads(path.read_text())


def test_invite_is_a_private_inbound_only_contract_and_export_does_not_rotate(clients, tailnet, tmp_path, incus, capsys):
    reg, deployments = clients
    pbx.connect(S, reg, "alice", ALICE, menu_label="Vítek")
    local = deployments[-1]["tokens"]["PBX_TOKEN_alice"]
    firewall = host.FIREWALL_FILE.read_text()
    path = tmp_path / "invite"
    info = invite(reg, path)
    token = deployments[-1]["tokens"]["PBX_TOKEN_jb_hermes"]
    assert len(bytes.fromhex(token)) == 32 and local != token
    assert path.stat().st_mode & 0o777 == 0o600
    assert info == {"version": 1, "id": "jb-hermes", "token": token, "server_ip": IP, "certificate": CERT,
                    "revision": pbx.PIN, "route": {"allowed_callers": ["420777000111"], "menu_label": "Jana"}}
    assert deployments[-1]["instances"]["jb-hermes"] == info["route"]
    assert deployments[-1]["sip"] is None and deployments[-1]["caller_id"] is None
    assert host.FIREWALL_FILE.read_text() == firewall
    pbx.setup(S, reg)
    assert deployments[-1]["tokens"]["PBX_TOKEN_jb_hermes"] == token
    assert "refresh" not in capsys.readouterr().err
    incus.public_cert = CERT.replace("Y2VydA==", "bmV3")
    pbx.setup(S, reg)
    assert "refresh PBX invitation (thinny pbx export): jb-hermes" in capsys.readouterr().err
    before = len(deployments)
    pbx.invite(S, reg, "jb-hermes", tmp_path / "export")
    assert len(deployments) == before
    assert json.loads((tmp_path / "export").read_text()) == info | {"certificate": incus.public_cert}
    pbx.setup(S, reg)
    assert "refresh" not in capsys.readouterr().err
    assert token not in repr(incus.calls) + system.LOG_FILE.read_text() + repr(capsys.readouterr())


@pytest.mark.parametrize("problem", ["label", "id", "local", "pbx", "exists", "symlink", "rejected", "private",
                                     "checkout", "127.0.0.1", render.PBX_IP])
def test_refuse_unsafe_invites_before_issuing_credentials(clients, tailnet, tmp_path, incus, problem):
    reg, _ = clients
    path = tmp_path / "invite"
    if problem == "exists":
        path.write_text("keep")
    if problem == "symlink":
        path.symlink_to(tmp_path / "missing")
    if problem == "private":
        incus.public_cert = CERT + "-----BEGIN PRIVATE KEY-----\nsecret"
    incus.missing_san = problem
    if problem == "checkout":  # setup checked out a new pin but failed before updating the stamp
        incus.revision = "different"
    incus.reject = problem == "rejected"
    name = {"id": "bob_b", "local": "offline", "pbx": render.PBX}.get(problem, "jb-hermes")
    with pytest.raises((CommandError, RegistryError)):
        invite(reg, path, name, "123" if problem == "label" else "Jana")
    assert not reg.remotes and not reg.pbx_ip and not incus.ran("serve --bg")
    assert path.read_text() == "keep" if problem == "exists" else not path.exists()
    assert not (tmp_path / "missing").exists()


def test_interrupted_deploy_and_output_race_do_not_issue_or_overwrite(clients, tailnet, tmp_path, incus, monkeypatch):
    reg, _ = clients
    incus.pending = True
    with pytest.raises(CommandError, match="setup"):
        invite(reg, tmp_path / "new")
    assert not reg.remotes
    incus.pending = False
    link = os.link

    def race(src, dst):
        dst.write_text("keep")
        link(src, dst)

    monkeypatch.setattr(os, "link", race)
    with pytest.raises(CommandError, match="export"):
        invite(reg, tmp_path / "race")
    assert (tmp_path / "race").read_text() == "keep"
    token = reg.remotes["jb-hermes"]["token"]
    monkeypatch.setattr(os, "link", link)
    pbx.invite(S, reg, "jb-hermes", tmp_path / "recovered")
    assert json.loads((tmp_path / "recovered").read_text())["token"] == token


def test_changed_node_requires_new_acl_confirmation_and_export_but_does_not_block_cleanup(clients, tailnet, tmp_path, capsys):
    reg, _ = clients
    status, serve, devices = tailnet
    invite(reg, tmp_path / "invite")
    status["Self"]["TailscaleIPs"] = ["100.80.1.6"]
    with pytest.raises(CommandError, match="allow-remote"):
        pbx.setup(S, reg)
    capsys.readouterr()
    pbx.setup(S, reg, allow_remote=True)
    assert "export): jb-hermes" in capsys.readouterr().err
    pbx.invite(S, reg, "jb-hermes", tmp_path / "new")
    assert json.loads((tmp_path / "new").read_text())["server_ip"] == "100.80.1.6"
    status["Self"]["TailscaleIPs"] = ["100.80.1.7"]
    pbx.disconnect(S, reg, "jb-hermes")
    assert not reg.pbx_ip and "9443" not in serve["TCP"] and "remote" not in devices


def test_broken_local_gateway_does_not_block_remote_recovery_or_cleanup(clients, tailnet, tmp_path):
    reg, _ = clients
    _, serve, devices = tailnet
    pbx.connect(S, reg, "alice", ALICE, menu_label="Alice")
    invite(reg, tmp_path / "invite")
    instances.set_env("alice", {"SIP_USER": "x"})
    pbx.unpublish(reg)
    with pytest.raises(CommandError, match="alice"):
        pbx.setup(S, reg)
    assert "9443" in serve["TCP"] and "remote" in devices
    reg.remotes.clear()
    with pytest.raises(CommandError, match="alice"):
        pbx.setup(S, reg)
    assert not reg.pbx_ip and "9443" not in serve["TCP"] and "remote" not in devices


def test_interrupted_rotation_cannot_restore_an_old_credential(clients, tailnet, tmp_path, incus, capsys):
    reg, deployments = clients
    _, serve, devices = tailnet
    info = invite(reg, tmp_path / "invite")
    incus.reject = True
    with pytest.raises(CommandError, match="setup"):
        pbx.rotate(S, reg, "jb-hermes")
    assert "remote" not in devices and "9443" not in serve["TCP"]
    with pytest.raises(CommandError, match="setup"):
        pbx.invite(S, reg, "jb-hermes", tmp_path / "stale")
    incus.reject = False
    capsys.readouterr()
    pbx.setup(S, reg)
    assert "export): jb-hermes" in capsys.readouterr().err
    assert info["token"] not in deployments[-1]["tokens"].values()
    assert "remote" in devices and "9443" in serve["TCP"]


def test_duplicate_invite_and_bad_menu_do_not_change_a_working_policy(clients, tailnet, tmp_path):
    reg, deployments = clients
    info = invite(reg, tmp_path / "first")
    before = len(deployments)
    for name in ("jb-hermes", "other"):
        with pytest.raises(CommandError):
            invite(reg, tmp_path / name, name, "JANA")
    assert not (tmp_path / "jb-hermes").exists() and len(deployments) == before
    assert reg.remotes["jb-hermes"]["token"] == info["token"]
    assert pbx.status(reg) == 0


def test_rotation_and_revocation_close_sessions_without_the_remote_client(clients, tailnet, tmp_path, incus):
    reg, deployments = clients
    _, serve, devices = tailnet
    first = invite(reg, tmp_path / "first")
    other = invite(reg, tmp_path / "second", "other", "Bob")
    pbx.rotate(S, reg, "jb-hermes")
    assert first["token"] not in deployments[-1]["tokens"].values()
    assert other["token"] == deployments[-1]["tokens"]["PBX_TOKEN_other"]
    pbx.invite(S, reg, "jb-hermes", tmp_path / "new")
    assert json.loads((tmp_path / "new").read_text())["token"] == deployments[-1]["tokens"]["PBX_TOKEN_jb_hermes"]
    pbx.disconnect(S, reg, "jb-hermes")
    assert deployments[-1]["instances"] == {"other": {"allowed_callers": ["420777000111"]}}
    assert "9443" in serve["TCP"]
    pbx.disconnect(S, reg, "other")
    assert not deployments[-1]["tokens"] and not reg.remotes and not reg.pbx_ip
    assert "9443" not in serve["TCP"] and "remote" not in devices
    assert not incus.ran("incus exec jb-hermes")


@pytest.mark.parametrize("problem", ["stopped", "missing", "failed", "tailscale"])
def test_revoke_closes_remote_path_across_outages_and_retry(clients, tailnet, tmp_path, incus, problem):
    reg, deployments = clients
    status, serve, devices = tailnet
    invite(reg, tmp_path / "invite")
    saved = status.copy()
    if problem == "stopped":
        incus.containers[render.PBX]["state"] = "STOPPED"
    elif problem == "missing":
        del incus.containers[render.PBX]
    elif problem == "failed":
        incus.reject = True
    else:
        status.clear()
    with pytest.raises(CommandError, match="setup"):
        pbx.disconnect(S, reg, "jb-hermes")
    assert not reg.remotes and reg.pbx_ip == IP
    assert problem == "missing" or "remote" not in devices
    assert problem == "tailscale" or "9443" not in serve["TCP"]
    incus.reject = False
    status.update(saved)
    pbx.setup(S, reg)
    assert not reg.pbx_ip and "9443" not in serve["TCP"] and not deployments[-1]["tokens"]
