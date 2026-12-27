import http.client
import http.server
import json
import shutil
import socket
import subprocess
import threading
import time

import pytest

from thinny import host, proxy, settings
from thinny.registry import Registry
from thinny.settings import Settings, SettingsError
from thinny.system import CommandError

REMOTE = "https://proxy.work.ts.net:9443"


def parse(url, extra=""):
    return settings.parse(f'[access]\ndefault="local"\n[cli_proxy_api]\naccess="all"\nurl="{url}"\n{extra}')


@pytest.mark.parametrize("bad", ["http://proxy.work.ts.net", REMOTE + "/", REMOTE + "?q", REMOTE + "#x",
                                 "https://proxy.work.ts.net.example.org", "https://user@proxy.work.ts.net",
                                 "https://proxy.work.ts.net:65536"])
def test_origin_only(bad):
    with pytest.raises(SettingsError):
        parse(bad)


def test_peer_verified_before_switch(monkeypatch):
    with pytest.raises(SettingsError):
        parse(REMOTE, 'web_ui="local"')
    s = parse(REMOTE)
    assert s.proxy_ui == "off"
    monkeypatch.setenv("THINNY_CLI_PROXY_API_KEY", "dedicated-key")
    peer = {"DNSName": "proxy.work.ts.net.", "TailscaleIPs": ["192.0.2.1"]}
    monkeypatch.setattr(host, "tailscale_status", lambda: {"Peer": {"peer": peer}})
    monkeypatch.setattr(proxy, "run", lambda *a, **k: pytest.fail("must not stop local before validation"))
    with pytest.raises(CommandError, match="Tailscale"):
        proxy.apply(s, Registry())
    peer["TailscaleIPs"] = ["100.65.0.1"]
    calls = []
    monkeypatch.setattr(proxy, "request", lambda origin, key, **kw: calls.append((origin, key, kw)) or (302, b""))
    with pytest.raises(CommandError):
        proxy.apply(s, Registry())
    assert calls == [(REMOTE, "", {"address": "100.65.0.1"})]
    monkeypatch.setattr(proxy, "request", lambda origin, key, **kw: (200, b'{"data":[]}') if key else (401, b""))
    assert proxy.remote(s) == ("100.65.0.1", "dedicated-key", [])
    with pytest.raises(CommandError, match="remote"):
        proxy.login(s, "openai")


def test_gate_has_no_secrets_in_config():
    s = parse(REMOTE)
    text = proxy.gate_config(s, "100.65.0.1", 2)
    assert "100.65.0.1:9443" in text and '"server_name": "proxy.work.ts.net"' in text
    assert json.loads(text)["admin"] == {"disabled": True, "config": {"persist": False}}
    assert "{env.UPSTREAM}" in text
    assert "127.0.0.1:8318" in text and "tls_insecure" not in text
    assert "reverse_proxy" not in proxy.gate_config(s, "100.65.0.1", 0)


def test_local_publication_and_cleanup(monkeypatch, tmp_path):
    s = settings.parse('[access]\nlan_address="192.168.10.3"\n[cli_proxy_api]\naccess="all"\nweb_ui="lan"')
    monkeypatch.setattr(host, "CADDYFILE", tmp_path / "Caddyfile")
    monkeypatch.setattr(host, "caddy_root_ca", lambda: tmp_path / "absent")
    monkeypatch.setattr(host, "tailscale_status", lambda: None)
    monkeypatch.setattr(host.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(host, "run", lambda *args, **kw: None)
    proxy.publish(s, Registry(), (8317, "lan"))
    text = host.CADDYFILE.read_text()
    assert "bind 192.168.10.3" in text and "not remote_ip 10.0.0.0/8" in text
    assert "reverse_proxy 127.0.0.1:8317" in text
    proxy.publish(s, Registry(), None)
    assert "8317" not in host.CADDYFILE.read_text()
    with pytest.raises(SettingsError):
        settings.parse('[access]\nlan_address="1.1.1.1"\n[cli_proxy_api]\naccess="all"\nweb_ui="lan"')
    with pytest.raises(CommandError, match="Tailscale"):
        proxy.publish(s, Registry(), (8317, "tailscale"))
        proxy.publish(s, Registry(), None)
    assert host.proxy_access() == (8317, "tailscale")


def test_isolated_service_no_keys_in_commands(monkeypatch):
    s = parse(REMOTE)
    calls = []
    monkeypatch.setattr(proxy, "account", lambda *args: None)
    monkeypatch.setattr(proxy, "run", lambda cmd, **kw: calls.append(cmd))
    monkeypatch.setattr(proxy, "ready", lambda *args: None)
    for _ in range(2):
        proxy.gate(s, "100.65.0.1", "upstream-key", ["client-key"])
    unit = (host.SYSTEMD / f"{proxy.GATE}.service").read_text()
    assert "User=thinny-inference" in unit and "IPAddressAllow=localhost 100.65.0.1/32" in unit
    assert "--environ" not in unit and "secrets.env" not in unit
    assert calls.count(["systemctl", "restart", proxy.GATE]) == 1
    env = proxy.STATE / "gate.env"
    assert env.stat().st_mode & 0o777 == 0o600
    for key in ("upstream-key", "client-key"):
        assert key in env.read_text() and key not in str(calls) + unit + proxy.GATE_FILE.read_text()


@pytest.mark.skipif(not shutil.which("caddy"), reason="real Caddy integration")
@pytest.mark.parametrize("keys", [0, 2])
def test_real_caddy_gate(tmp_path, keys, monkeypatch):
    requests = []
    redirect = threading.Event()
    more = threading.Event()

    class Backend(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            requests.append((self.path, dict(self.headers)))
            self.send_response(302 if redirect.is_set() else 200)
            if redirect.is_set():
                self.send_header("Location", "/management.html")
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(b"data: one\n\n")
            if self.command == "POST":
                more.wait(3)
                self.wfile.write(b"data: two\n\n")

        do_POST = do_GET

    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Backend) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        s = Settings(proxy_port=port - 1)
        text = proxy.gate_config(s, "", keys).replace(f"127.0.0.1:{port - 1}", f"127.0.0.1:{server.server_port}")
        file = tmp_path / "inference.json"
        file.write_text(text)
        env = {"HOME": str(tmp_path), "UPSTREAM": "host-only", "CLIENT_0": "instance-a", "CLIENT_1": "instance-b"}
        with subprocess.Popen([shutil.which("caddy"), "run", "--config", file], env=env, cwd=tmp_path) as caddy:
            def call(path, method="GET", key="instance-b", **extra):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
                headers = {"Authorization": f"Bearer {key}"} if key is not None else {}
                conn.request(method, path, headers=headers | extra)
                return conn.getresponse()

            try:
                for _ in range(100):
                    if caddy.poll() is not None:
                        pytest.fail("Caddy did not start")
                    try:
                        with socket.create_connection(("127.0.0.1", port), 1):
                            break
                    except OSError:
                        time.sleep(.03)
                for bad in (None, "", "not-a-key", "host-only"):
                    assert call("/v1/models", key=bad).status in (401, 403)
                if not keys:
                    assert call("/v1/models").status in (401, 403)
                    return
                for path in ("/management.html", "/v0/management/config", "/v8/management/config", "/v1/models?x",
                             "/v1/models?", "//v1/models", "/v1/%6dodels", "/v1/chat/completions", "/v1/models/"):
                    assert call(path).status >= 400
                for method in ("PUT", "POST", "HEAD", "DELETE"):
                    assert call("/v1/models", method).status >= 400
                assert call("/v1/models", Upgrade="websocket", Connection="upgrade").status >= 400
                assert not requests
                headers = {"Host": "bad.example", "Cookie": "bad", "Forwarded": "bad", "X-Api-Key": "bad",
                           "X-Other": "bad", "X-Forwarded-Host": "bad", "Something-Else": "bad"}
                assert call("/v1/models", key="instance-a", **headers).status == 200
                assert requests[-1][1]["Authorization"] == "Bearer host-only"
                assert requests[-1][1]["Host"] == f"127.0.0.1:{server.server_port}"
                assert "bad" not in str(requests)
                response = call("/v1/chat/completions", "POST")
                assert response.status == 200 and response.readline() == b"data: one\n"
                more.set()
                assert b"data: two" in response.read()
                redirect.set()
                response = call("/v1/models")
                assert response.status == 502 and not response.getheader("Location")
                assert not list(tmp_path.rglob("autosave.json"))
            finally:
                caddy.terminate()
                server.shutdown()
