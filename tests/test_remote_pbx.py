import dataclasses
import json

import pytest
from test_pbx import ALICE, S, clients, incus, server  # noqa: F401 - fake Incus and shared PBX

from thinny import host, pbx, render, system
from thinny.system import CommandError

IP = "100.80.1.5"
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
        if cmd[0] == "ss":
            return getattr(incus, "listeners", ""), 0
        if cmd[:2] == ["tailscale", "serve"]:
            if cmd[2:] == ["status", "--json"]:
                return json.dumps(serve), 0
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
