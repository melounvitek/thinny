"""One optional CLIProxyAPI on the host. Never run its binary or write its mutable files as root."""

from __future__ import annotations

import copy
import hashlib
import http.client
import importlib.util
import io
import ipaddress
import json
import platform
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import tarfile
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from . import host, instances, settings, system
from .registry import Instance, Registry
from .settings import Settings
from .system import CommandError, run, write_file

REPO = "router-for-me/CLIProxyAPI"
FIRST = "v8.1.39"
STABLE = re.compile(r"v8\.\d+\.\d+")
SERVICE = "thinny-cli-proxy-api"
GATE = "thinny-inference"
GATE_FILE = Path("/etc/thinny/inference.json")
REMOTE_KEY = "THINNY_CLI_PROXY_API_KEY"
DEVICE = "cli-proxy-api"
PROVIDER = "custom:cli-proxy-api"
ENV = "THINNY_INFERENCE_KEY"
LOOPBACK = r"http://127\.0\.0\.1:[0-9]+/v1"
PROVIDER_ISSUES = {"conflict": "provider conflict in Hermes config.yaml", "unreadable": "cannot inspect Hermes config.yaml"}
STATE = Path("/var/lib/thinny-proxy")   # root-owned, outside server backups
HOME = Path("/var/lib/thinny-cli-proxy-api")   # writable by the upstream service only
BIN = Path("/usr/local/lib/thinny-cli-proxy-api")
LOGINS = {"openai": "codex-device", "anthropic": "claude", "copilot": "copilot", "antigravity": "antigravity",
          "kimi": "kimi", "xai": "xai"}


class Unreachable(CommandError):
    """A temporary connection failure, not a failed credential or a bad response."""


def token(name: str) -> str:
    path = STATE / name
    if not path.exists():
        write_file(path, secrets.token_hex(32) + "\n", 0o600)
    value = path.read_text().strip()
    if not re.fullmatch("[a-f0-9]{64}", value):
        raise CommandError(f"invalid CLIProxyAPI {name} secret")
    return value


def config(s: Settings, text: str, key: str) -> str:
    import bcrypt
    import yaml

    if not key:
        raise CommandError("missing CLIProxyAPI key")
    try:
        data = yaml.safe_load(text) if text else {}
        original = copy.deepcopy(data)
        data["config-version"] = 8
        data.setdefault("server", {}).update(host="127.0.0.1", port=s.proxy_port, tls={"enable": False},
                                              discovery={"enabled": False}, **{"trusted-proxies": [], "commercial-mode": True})
        data.setdefault("oauth", {})["auth-dir"] = str(HOME / "auth")
        data.setdefault("access", {})["api-keys"] = [key]
        management = data.setdefault("management", {})
        password = ""
        if s.proxy_ui != "off":
            secret = token("management").encode()
            password = management.get("secret-key", "")
            if not re.fullmatch(r"\$2[aby]\$12\$.{53}", password) or not bcrypt.checkpw(secret, password.encode()):
                password = bcrypt.hashpw(secret, bcrypt.gensalt()).decode()
        management.update({"secret-key": password, "disable-control-panel": not password, "allow-remote": False})
        obs = data.setdefault("observability", {})
        obs["pprof"] = {"enable": False}
        obs.setdefault("logs", {}).update({"debug": False, "logging-to-file": False, "request-log": False})
        return text if data == original else yaml.safe_dump(data, sort_keys=False)
    except (yaml.YAMLError, ValueError, TypeError, AttributeError):
        raise CommandError(f"invalid {HOME}/config.yaml") from None


def download(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=90) as response:
        return response.read()


def install(tag: str, binary: Path) -> None:
    arch = {"x86_64": "amd64", "aarch64": "aarch64"}.get(platform.machine())
    if not arch:
        raise CommandError("CLIProxyAPI needs amd64 or arm64")
    url = f"https://github.com/{REPO}/releases/download/{tag}/"
    name = f"CLIProxyAPI_{tag[1:]}_linux_{arch}_no-plugin.tar.gz"
    try:
        checksums = download(url + "checksums.txt").decode().splitlines()
        data = download(url + name)
        if f"{hashlib.sha256(data).hexdigest()}  {name}" not in checksums:
            raise CommandError("CLIProxyAPI checksum mismatch")
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
            entry = archive.getmember("cli-proxy-api")
            if not entry.isfile():
                raise CommandError("invalid CLIProxyAPI binary")
            tmp = binary.with_suffix(".tmp")
            tmp.write_bytes(archive.extractfile(entry).read())
            tmp.chmod(0o755)
            tmp.replace(binary)
    except (OSError, KeyError, tarfile.TarError) as e:
        raise CommandError(f"cannot install CLIProxyAPI {tag}: {e}") from None


def request(origin: str, key: str, path: str = "/v1/models", *, address: str = "") -> tuple[int, bytes]:
    url = urlsplit(origin)
    client = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
    conn = client(url.hostname, url.port, timeout=5)  # no proxy environment or redirects
    if address:  # dial the peer IP directly, retaining the MagicDNS name for TLS and Host
        conn._create_connection = lambda target, *args: socket.create_connection((address, target[1]), *args)
    try:
        conn.request("GET", path, headers={"Authorization": "Bearer " + key} if key else {})
        response = conn.getresponse()
        return response.status, response.read(2_000_000)
    except ssl.SSLError:
        raise CommandError("CLIProxyAPI TLS verification failed") from None
    except (OSError, http.client.HTTPException):
        raise Unreachable("CLIProxyAPI is unreachable") from None
    finally:
        conn.close()


def models(origin: str, key: str, address: str = "") -> list[str]:
    anonymous = request(origin, "", address=address)[0]
    if anonymous in (502, 503, 504):
        raise Unreachable(f"CLIProxyAPI is unavailable (HTTP {anonymous})")
    if not key or anonymous not in (401, 403):
        raise CommandError("CLIProxyAPI must reject anonymous requests")
    status, body = request(origin, key, address=address)
    if status != 200:
        raise CommandError(f"CLIProxyAPI /v1/models failed (HTTP {status})")
    try:
        rows = json.loads(body)["data"]
        if isinstance(rows, list) and all(isinstance(row["id"], str) and row["id"].isprintable() for row in rows):
            return [row["id"] for row in rows]
    except (KeyError, TypeError, ValueError):
        pass
    raise CommandError("invalid CLIProxyAPI model list")


def unit(user: str, command: str, options: str) -> str:
    return f"""[Unit]
After=network-online.target
Wants=network-online.target

[Service]
User={user}
ExecStart={command}
Restart=on-failure
TimeoutStopSec=10
UMask=0077
NoNewPrivileges=yes
CapabilityBoundingSet=
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectControlGroups=yes
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
StandardOutput=null
StandardError=null
{options}

[Install]
WantedBy=multi-user.target
"""


def account(user: str, home: str = "/nonexistent") -> None:
    marker = STATE / f"created-{user}"
    if system.uid_of(user) is None:
        run(["useradd", "--system", "--home-dir", home, "--shell", "/usr/sbin/nologin", user])
        write_file(marker, str(system.uid_of(user)), 0o600)
    elif not marker.exists() or marker.read_text() != str(system.uid_of(user)):
        raise CommandError(f"{user} already exists and is not thinny’s service account")


def service_cmd(*args: str) -> list[str]:
    return ["runuser", "-u", SERVICE, "--", "env", "-i", f"HOME={HOME}", "PATH=/usr/bin:/bin", *args]


def save_config(text: str) -> None:
    run(service_cmd("sh", "-c", "umask 077; cat > .config.new && mv -f .config.new config.yaml"), cwd=HOME, input=text)


def local(s: Settings, tag: str) -> list[str]:
    missing = ["python3-" + package for package in ("yaml", "bcrypt") if not importlib.util.find_spec(package)]
    if missing:
        run(["apt-get", "install", "-y", *missing])
    account(SERVICE, str(HOME))
    run(["install", "-d", "-o", SERVICE, "-m", "700", str(HOME)])
    run(service_cmd("mkdir", "-p", "-m", "700", "auth"), cwd=HOME)
    BIN.mkdir(exist_ok=True)
    if not STABLE.fullmatch(tag):
        raise CommandError("CLIProxyAPI needs a stable v8 release")
    binary = BIN / tag
    if not binary.exists():
        install(tag, binary)
    digest = hashlib.sha256(binary.read_bytes()).hexdigest()
    current = host.release(STATE / "release")
    if current and current[0] == tag and current[1] != digest:
        raise CommandError("CLIProxyAPI binary differs from the verified release")
    key = token("upstream")
    previous = run(service_cmd("sh", "-c", "if test -e config.yaml; then cat config.yaml; fi"), cwd=HOME).stdout
    text = config(s, previous, key)
    path = host.SYSTEMD / f"{SERVICE}.service"
    old_unit = path.read_text() if path.exists() else ""
    command = f"{binary} -config {HOME}/config.yaml"
    desired = unit(SERVICE, command, f"WorkingDirectory={HOME}\nReadWritePaths={HOME}")
    enabled = old_unit and run(["systemctl", "is-enabled", SERVICE], check=False).returncode == 0
    changed = previous != text or desired != old_unit
    try:
        if changed:
            if old_unit:
                run(["systemctl", "stop", SERVICE])
            save_config(text)
        report = run(service_cmd(*command.split(), "-check-config"), cwd=HOME, check=False)
        if report.returncode:
            raise CommandError("CLIProxyAPI rejected config.yaml")
        try:
            summary = json.loads(report.stdout)["summary"]
        except (ValueError, KeyError, TypeError):
            raise CommandError("invalid CLIProxyAPI validation report") from None
        expected = {"host": "127.0.0.1", "port": s.proxy_port, "api_key_count": 1, "tls_enabled": False,
                    "management_enabled": s.proxy_ui != "off", "auth_dir": str(HOME / "auth"), "plugins_enabled": False}
        if not isinstance(summary, dict) or not expected.items() <= summary.items():
            raise CommandError("unsafe CLIProxyAPI config.yaml")
        if write_file(path, desired):
            run(["systemctl", "daemon-reload"])
        run(["systemctl", "enable", "--now", SERVICE])
        for attempt in range(20):
            try:
                verify_listener(SERVICE, s.proxy_port)
                available = models(f"http://127.0.0.1:{s.proxy_port}", key)
                break
            except CommandError:
                if attempt == 19:
                    raise
                time.sleep(0.5)
    except BaseException:
        if changed:
            if path.exists():
                run(["systemctl", "disable", "--now", SERVICE])
            save_config(previous)
            if old_unit:
                write_file(path, old_unit)
                run(["systemctl", "daemon-reload"])
                if enabled:
                    run(["systemctl", "enable", "--now", SERVICE])
            else:
                path.unlink(missing_ok=True)
        raise
    if current != (tag, digest):
        host.write_release(tag, digest, STATE / "release")
        for old in BIN.iterdir():
            if STABLE.fullmatch(old.name) and old.name != tag and (not current or old.name != current[0]):
                old.unlink()
    return available


def login(s: Settings, provider: str) -> None:
    release = host.release(STATE / "release")
    if s.proxy_access == "off" or s.proxy_url or not release:
        raise CommandError("login needs a local CLIProxyAPI; for a remote server sign in there")
    cmd = service_cmd(str(BIN / release[0]), "-config", str(HOME / "config.yaml"), f"-{LOGINS[provider]}-login", "-no-browser")
    if subprocess.run(cmd, cwd=HOME, umask=0o077).returncode:
        raise CommandError("CLIProxyAPI login failed")


def remote(s: Settings) -> tuple[str, str, list[str]]:
    key = settings.secret(REMOTE_KEY)
    if not re.fullmatch(r"[A-Za-z0-9._~+/=-]+", key):
        raise CommandError(f"set a dedicated {REMOTE_KEY} in secrets.env")
    name = urlsplit(s.proxy_url).hostname
    peers = (host.tailscale_status() or {}).get("Peer") or {}
    for peer in peers.values():
        if peer.get("DNSName", "").rstrip(".").lower() == name:
            for address in peer.get("TailscaleIPs", []):
                if ipaddress.ip_address(address) in ipaddress.ip_network("100.64.0.0/10"):
                    return address, key, models(s.proxy_url, key, address)
    raise Unreachable("CLIProxyAPI must be a peer on this host’s Tailscale network")


def gate_config(s: Settings, address: str, count: int) -> str:
    # Caddy 2.6 (Ubuntu/Debian) can disable autosave only in its native JSON config.
    deny = {"handle": [{"handler": "static_response", "status_code": 403}]}
    routes = [deny]
    if count:
        url = urlsplit(s.proxy_url)
        target = f"{address}:{url.port or 443}" if address else f"127.0.0.1:{s.proxy_port}"
        allowed = {
            "header": {"Authorization": [f"Bearer {{env.CLIENT_{i}}}" for i in range(count)]},
            "not": [{"header": {name: ["*"]}} for name in ("Upgrade", "Trailer")],
            "expression": '({http.request.method} == "GET" && {http.request.orig_uri} == "/v1/models") || '
                          '({http.request.method} == "POST" && {http.request.orig_uri} == "/v1/chat/completions")',
        }
        headers = {"Host": [url.netloc or target], "Content-Type": ["application/json"],
                   "Authorization": ["Bearer {env.UPSTREAM}"]}
        reject = {"handle": [{"handler": "static_response", "status_code": 502}]}
        forward = {
            "handler": "reverse_proxy", "upstreams": [{"dial": target}],
            "headers": {"request": {"delete": ["X-*"], "set": headers}},
            "handle_response": [{"match": {"status_code": [3]}, "routes": [reject]}],
        }
        if address:
            forward["transport"] = {"protocol": "http", "tls": {"server_name": url.hostname}}
        # Match every header by substring; a single '*' panics in 2.6.2.
        strip = {"handler": "headers", "request": {"delete": ["**"]}}
        routes.insert(0, {"match": [allowed], "handle": [strip, forward], "terminal": True})
    site = {"listen": [f"127.0.0.1:{s.proxy_port + 1}"], "automatic_https": {"disable": True}, "routes": routes}
    return json.dumps({"admin": {"disabled": True, "config": {"persist": False}},
                       "apps": {"http": {"servers": {"inference": site}}}}, indent=2) + "\n"


def stop(user: str) -> None:
    if (host.SYSTEMD / f"{user}.service").exists():
        run(["systemctl", "disable", "--now", user])


def gate_env(key: str, clients: list[str]) -> str:
    return f"UPSTREAM={key}\n" + "".join(f"CLIENT_{i}={value}\n" for i, value in enumerate(clients))


def gate(s: Settings, address: str, key: str, clients: list[str], *, probe: bool = True) -> None:
    if not key or not all(clients):
        raise CommandError("empty inference credential")
    if not shutil.which("caddy"):
        run(["apt-get", "install", "-y", "caddy"])
    account(GATE)
    env = STATE / "gate.env"
    options = f"EnvironmentFile={env}\nIPAddressDeny=any\nIPAddressAllow=localhost"
    if address:
        options += f" {address}/32"
    command = f"/usr/bin/caddy run --config {GATE_FILE}"
    path = host.SYSTEMD / f"{GATE}.service"
    text = gate_config(s, address, len(clients))
    changed = write_file(env, gate_env(key, clients), 0o600)
    changed = write_file(GATE_FILE, text) or changed
    if write_file(path, unit(GATE, command, options)):
        run(["systemctl", "daemon-reload"])
        changed = True
    if changed:
        run(["systemctl", "restart", GATE])
    run(["systemctl", "enable", "--now", GATE])
    ready(s, clients if probe else [])


def verify_listener(service: str, port: int) -> None:
    # Never send credentials to an unrelated service already using our loopback port.
    pid = run(["systemctl", "show", "-p", "MainPID", "--value", service]).stdout.strip()
    listeners = run(["ss", "-Hltnp", f"sport = :{port}"]).stdout.splitlines()
    if not pid.isdigit() or pid == "0" or not any(line.split()[3] == f"127.0.0.1:{port}" and f"pid={pid}," in line
                                                for line in listeners):
        raise CommandError(f"{service} is not listening on 127.0.0.1:{port}")


def ready(s: Settings, clients: list[str]) -> None:
    origin = f"http://127.0.0.1:{s.proxy_port + 1}"
    for attempt in range(20):
        try:
            verify_listener(GATE, s.proxy_port + 1)
            if request(origin, "")[0] != 403:
                raise CommandError("inference gate permits anonymous access")
            if clients:
                models(origin, clients[0])
            return
        except CommandError:
            if attempt == 19:
                stop(GATE)
                raise
            time.sleep(0.25)


def publish(s: Settings, reg: Registry, desired: tuple[int, str] | None) -> None:
    published = host.proxy_access()
    if desired == published:
        return
    host.unpublish(published, "CLIProxyAPI")
    if desired:
        write_file(host.PROXY_PUBLICATION, f"{desired[0]} {desired[1]}\n")
    else:
        host.PROXY_PUBLICATION.unlink(missing_ok=True)
    host.reconcile_access(s, reg)


def eligible(s: Settings, inst: Instance) -> bool:
    if s.proxy_access == "off" or inst.state not in ("active", "pending"):
        return False
    if inst.frontend != "webui":   # WebUI can't enforce either lock
        locked = s.model_lock if inst.lock is None else inst.lock
        provider = s.model_provider if inst.lock is None else inst.lock_provider
        if locked and provider not in (DEVICE, PROVIDER):
            return False
    return inst.proxy_override if inst.proxy_override is not None else s.proxy_access == "all"


def provider(s: Settings) -> dict[str, str]:
    return {"base_url": f"http://127.0.0.1:{s.proxy_port}/v1", "key_env": ENV, "transport": "chat_completions"}


# WebUI reads the user's file, not Hermes's merged config. Inspect it as the user; never return credentials.
PROVIDER_STATE = r'''
import json, re, sys
from pathlib import Path
home = Path(sys.argv[1])
sys.path.insert(0, str(home / "hermes-agent"))
try:
    import hermes_yaml as yaml
except ImportError:
    import yaml
path = home / "config.yaml"
config = (yaml.safe_load(path.read_text()) or {}) if path.exists() else {}
name, wanted, aliases, loopback = json.load(sys.stdin)
providers = config.get("providers", {})
entry = providers.get(name, {})
if isinstance(entry, dict):
    entry.pop("default_model", None)  # Hermes's picker remembers its choice even under managed policy

def matches(value):
    slug = str(value).strip().lower().removeprefix("custom:")
    return re.sub(r"[^a-z0-9._]+", "-", slug).strip("-") == name

# A legacy record can take precedence even over an exact native key.
if aliases is not None:
    aliases.extend(key for key in providers if key != name)
    others = [entry for key, entry in providers.items() if key != name]
    others.extend(config.get("custom_providers") or [])
    aliases.extend(entry.get("name") for entry in others if isinstance(entry, dict))
if any(matches(key) for key in aliases or []):
    print("conflict")
elif entry == {}:
    print("missing")
elif entry == wanted:
    print("current")
elif isinstance(entry, dict) and entry | {"base_url": wanted["base_url"]} == wanted and \
        re.fullmatch(loopback, str(entry.get("base_url"))):
    print("stale")
else:
    print("conflict")
'''


def provider_state(s: Settings, inst: Instance, *, cleanup: bool = False) -> str:
    # On removal only ownership matters, even if a conflicting alias has since appeared.
    aliases = None
    if not cleanup:
        policy = instances.hermes_settings(s, inst)
        providers = policy.get("providers", {})
        if not isinstance(providers, dict) or not isinstance(policy.get("custom_providers", []), list):
            return "conflict"
        aliases = list(providers)
        others = [*providers.values(), *policy.get("custom_providers", [])]
        aliases.extend(entry.get("name") for entry in others if isinstance(entry, dict))
    data = json.dumps([DEVICE, provider(s), aliases, LOOPBACK])
    result = instances.hermes_python(inst.name, PROVIDER_STATE, input=data, check=False)
    state = result.stdout.strip()
    return state if not result.returncode and state in ("missing", "current", "stale", "conflict") else "unreadable"


def clear_route(s: Settings, name: str) -> None:
    # The Webapp policy may already pin another provider. On a different port, check who owns the route.
    url = instances.own_config(name, "model.base_url")
    if url == provider(s)["base_url"] or (re.fullmatch(LOOPBACK, url) and
                                         instances.own_config(name, "model.provider") in (DEVICE, PROVIDER)):
        instances.hermes(name, ["config", "unset", "model.base_url"])


def sync_provider(s: Settings, inst: Instance) -> None:
    state = provider_state(s, inst, cleanup=not inst.proxy_key)
    wanted = inst.frontend == "webui" and inst.proxy_key and eligible(s, inst)
    if state in PROVIDER_ISSUES:
        if inst.proxy_key:
            raise CommandError(f"{inst.name}: CLIProxyAPI {PROVIDER_ISSUES[state]}")
        if state == "unreadable":
            system.log(f"{inst.name}: CLIProxyAPI {PROVIDER_ISSUES[state]}; check for a leftover provider")
        return
    if state == ("current" if wanted else "missing"):
        return
    if inst.state == "active":
        instances.mark_restart([inst.name])
    if state != "missing":
        clear_route(s, inst.name)
    key = f"providers.{DEVICE}"
    args = ["set", key, json.dumps(provider(s))] if wanted else ["unset", key]
    if instances.hermes(inst.name, ["config", *args], check=False).returncode:
        raise CommandError(f"{inst.name}: cannot update {key} in Hermes config.yaml")


def catalog(s: Settings, inst: Instance) -> list[str]:
    if not inst.proxy_key or not eligible(s, inst):
        raise CommandError(f"not enrolled: thinny cli-proxy-api connect {inst.name}")
    if inst.frontend == "webui" and provider_state(s, inst) != "current":
        raise CommandError(f"{inst.name}: check the CLIProxyAPI provider in Hermes config.yaml; run thinny doctor")
    verify_listener(GATE, s.proxy_port + 1)
    return models(f"http://127.0.0.1:{s.proxy_port + 1}", inst.proxy_key)


def device(s: Settings) -> dict[str, str]:
    return {"type": "proxy", "bind": "instance", "listen": f"tcp:127.0.0.1:{s.proxy_port}",
            "connect": f"tcp:127.0.0.1:{s.proxy_port + 1}"}


def remove_device(name: str) -> None:
    if DEVICE in instances.devices(name):
        instances.run(["incus", "config", "device", "remove", name, DEVICE])


def guest(s: Settings, inst: Instance) -> None:
    name = inst.name
    state = instances.container_state(name)
    if not state:
        return
    if inst.proxy_key:
        props = device(s)
        instances.ensure_device(name, DEVICE, props.pop("type"), *(f"{k}={v}" for k, v in props.items()))
    else:
        remove_device(name)
    if state == "RUNNING":
        current = instances.env_values(name).get(ENV)
        if not inst.proxy_key and (current or inst.moved):
            sync_provider(s, inst)   # keep the revoked env key as a retry marker until cleanup succeeds
        if current != (inst.proxy_key or None):
            if inst.state == "active":
                instances.mark_restart([name])
            instances.set_env(name, {ENV: inst.proxy_key} if inst.proxy_key else {}, remove={ENV})


def previous_target() -> tuple[Settings, str, str] | None:
    # Use only the last applied destination for revocations, even if config.toml has changed.
    try:
        origin = (STATE / "origin").read_text()
        port = int((STATE / "port").read_text())
        address, fingerprint = (STATE / "peer").read_text().split("\n")
        key = (STATE / "gate.env").read_text().partition("\n")[0].removeprefix("UPSTREAM=")
        # Never combine an earlier target with a key from an interrupted switch.
        if fingerprint != hashlib.sha256(f"{origin}\n{key}".encode()).hexdigest():
            return None
    except FileNotFoundError:
        return None
    return Settings(proxy_url=origin if address else "", proxy_port=port), address, key


def rekey(reg: Registry) -> None:
    """Replace gate membership without any dependency on the upstream being awake."""
    try:
        target = previous_target()
        if target:
            gate(*target, [i.proxy_key for i in reg.current() if i.proxy_key], probe=False)
            return
    except BaseException:
        (STATE / "gate.env").unlink(missing_ok=True)
        stop(GATE)
        raise
    (STATE / "gate.env").unlink(missing_ok=True)
    stop(GATE)


def revoke(reg: Registry, revoked: list[Instance]) -> None:
    if revoked:
        for inst in revoked:
            inst.proxy_key = ""
        try:
            rekey(reg)
        finally:
            reg.save()


def detach(s: Settings, reg: Registry, inst: Instance) -> None:
    revoke(reg, [inst])
    try:
        guest(s, inst)
    except CommandError:
        system.log(f"{inst.name}: CLIProxyAPI key revoked; guest cleanup failed, retry thinny config apply")


def check_switch(s: Settings, reg: Registry, available: list[str]) -> None:
    for inst in reg.current():
        if inst.state == "active" and inst.proxy_key:
            if instances.container_state(inst.name) != "RUNNING":
                raise CommandError(f"cannot verify {inst.name}’s model while stopped; not switching")
            provider, model = instances.model_of(s, reg, inst.name)
            policy = instances.settings_for(s, inst)
            required = policy.allowed_models if policy.model_lock else [model]
            if provider in (DEVICE, PROVIDER) and (missing := [m for m in required if m and m not in available]):
                raise CommandError(f'{inst.name}: new CLIProxyAPI lacks {", ".join(missing)}; not switching')


def apply(s: Settings, reg: Registry, *, adding: Instance | None = None, rotate: str = "",
          require_models: bool = False) -> list[str]:
    states = {i.name: provider_state(s, i) for i in reg.current() if i.state == "active" and eligible(s, i)
              and instances.container_state(i.name) == "RUNNING"}
    blocked = {name for name, state in states.items() if state in PROVIDER_ISSUES}
    for name in blocked:
        system.log(f"{name}: CLIProxyAPI {PROVIDER_ISSUES[states[name]]}; not connecting")
    revoked = [i for i in reg.instances.values() if i.proxy_key and (
        not eligible(s, i) or i.name == rotate or i.name in blocked)]
    revoke(reg, revoked)
    if s.proxy_access == "off":
        if (STATE / "port").exists() or host.proxy_access():
            stop(GATE)
            (STATE / "gate.env").unlink(missing_ok=True)
            stop(SERVICE)
            publish(s, reg, None)
            (STATE / "origin").unlink(missing_ok=True)
        if revoked or (STATE / "port").exists():
            for inst in reg.current():
                if inst.state == "active" or inst in revoked:
                    guest(s, inst)
                    policy = instances.settings_for(s, inst)
                    if policy.model_lock and policy.model_provider == PROVIDER:
                        system.log(f"{inst.name}: its lock requires CLIProxyAPI but it is off")
            (STATE / "port").unlink(missing_ok=True)
        return []
    if reg.pbx_ip:
        host.check_pbx_port(s, reg)
    if any(i.port in (s.proxy_port, s.proxy_port + 1) for i in reg.current()):
        raise CommandError("CLIProxyAPI port conflicts with a Webapp")
    STATE.mkdir(mode=0o700, exist_ok=True)
    # In particular, never put management on the port a guest still forwards to.
    port = STATE / "port"
    if port.exists() and port.read_text() != str(s.proxy_port):
        raise CommandError("apply with cli_proxy_api.access off before changing its port")
    write_file(port, str(s.proxy_port), 0o600)
    marker = STATE / "origin"
    origin = s.proxy_url or f"http://127.0.0.1:{s.proxy_port}"
    previous = previous_target()
    switched = marker.exists() and marker.read_text() != origin
    probe = True
    desired = (s.proxy_port, s.proxy_ui) if s.proxy_ui in ("lan", "tailscale") and not s.proxy_url else None
    if s.proxy_url:
        try:
            address, key, available = remote(s)
        except Unreachable as exc:
            if require_models or not previous or switched or previous[2] != settings.secret(REMOTE_KEY):
                raise
            system.log(f"{exc}; keeping the last verified CLIProxyAPI destination")
            _, address, key = previous
            available, probe = [], False
        switched = switched or bool(previous and previous[2] != key)
    else:
        if s.proxy_ui == "tailscale":
            system.tailscale_name()
        if desired != host.proxy_access():
            publish(s, reg, None)
        available = local(s, (host.release(STATE / "release") or (FIRST,))[0])
        address, key = "", token("upstream")
    if switched:
        try:
            check_switch(s, reg, available)
        except CommandError:
            if not s.proxy_url:
                stop(SERVICE)
            raise
    for inst in reg.current():
        if (inst.state == "active" or inst is adding) and eligible(s, inst) and not inst.proxy_key and inst.name not in blocked:
            inst.proxy_key = secrets.token_hex(32)
    reg.save()
    gate(s, address, key, [i.proxy_key for i in reg.current() if i.proxy_key], probe=probe)
    fingerprint = hashlib.sha256(f"{origin}\n{key}".encode()).hexdigest()
    write_file(STATE / "peer", f"{address}\n{fingerprint}", 0o600)
    write_file(marker, origin, 0o600)
    if s.proxy_url and (STATE / "release").exists():
        stop(SERVICE)
    publish(s, reg, desired)
    for inst in reg.current():
        if inst.state == "active" or inst in revoked:
            # A connect or add can also enroll other WebUIs under access=all, outside config apply.
            if inst.frontend == "webui" and states.get(inst.name) in ("missing", "stale"):
                instances.update_policy(s, inst)
            guest(s, inst)
            policy = instances.settings_for(s, inst)
            if not inst.proxy_key and policy.model_lock and policy.model_provider == PROVIDER:
                system.log(f"{inst.name}: its lock requires CLIProxyAPI but it is disconnected")
    return available


def change(s: Settings, reg: Registry, name: str, action: str) -> None:
    inst = reg.get(name)
    if inst.state not in ("active", "pending"):
        raise CommandError(f"{name} is {inst.state}")
    previous = inst.proxy_override
    inst.proxy_override = {"connect": True, "disconnect": False, "reset": None}[action]
    if action == "connect" and not eligible(s, inst):
        inst.proxy_override = previous
        raise CommandError("cannot connect: CLIProxyAPI is off or a lock uses another provider")
    reg.save()
    if not eligible(s, inst):
        if inst.proxy_key:
            detach(s, reg, inst)
        policy = instances.settings_for(s, inst)
        if policy.model_lock and policy.model_provider == PROVIDER:
            system.log(f"{name}: its lock requires CLIProxyAPI but it is disconnected")
    elif inst.state == "pending" and not inst.proxy_key:
        print(f"{name}: access granted; finish with thinny instance add {name}")
        return
    else:
        apply(s, reg, rotate=name if action == "reset" else "")
    if inst.state == "active" and instances.container_state(name) == "RUNNING":
        instances.update_policy(s, inst)
        instances.restart_all(s, [], reg)
    if action == "connect" and not inst.proxy_key:
        raise CommandError(f"{name}: cannot connect to CLIProxyAPI; run thinny doctor")
    print(f'{name}: CLIProxyAPI {"connected" if inst.proxy_key else "disconnected"}')


def status(s: Settings, reg: Registry) -> None:
    print(f"CLIProxyAPI: {s.proxy_access}")
    if s.proxy_access != "off":
        target = previous_target()
        if not target or target[0].proxy_url != s.proxy_url or target[0].proxy_port != s.proxy_port:
            print("Configuration not applied; check thinny doctor before using this address.")
        if s.proxy_url:
            print(f"Remote: {s.proxy_url} (manage accounts there)")
        else:
            release = host.release(STATE / "release")
            print(f'Local: {release[0] if release else "not installed"}')
            if s.proxy_ui != "off":
                domain = {"lan": s.lan_address, "local": "localhost"}.get(s.proxy_ui) or system.tailscale_name()
                scheme = "http" if s.proxy_ui == "local" else "https"
                print(f"Management: {scheme}://{host.render.host_for_url(domain)}:{s.proxy_port}/management.html")
                print(f"Password: sudo cat {STATE}/management")
                if s.proxy_ui == "local":
                    print(f"ssh -L {s.proxy_port}:127.0.0.1:{s.proxy_port} <you>@<server>")
    for inst in reg.current():
        override = {None: "default", True: "opted in", False: "excluded"}[inst.proxy_override]
        state = "connected" if inst.proxy_key else "disconnected"
        print(f"{inst.name}: {state} ({override})")
