"""Provision the shared phone line, never inside a tenant. All changes hold thinny's lock."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import secrets
import stat
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path

from . import host, instances, pbx_guest, pbx_profiles, render, settings, system
from .registry import NAME_RE, Instance, Registry, validate_name
from .render import PBX, PBX_IP, PBX_PORT
from .settings import Settings
from .system import CommandError, in_container

INSTALLER = "/usr/local/sbin/thinny-pbx"
REPO, _, PIN = dict(render.PLUGINS)["hermes-3310"]
PACKAGES = ("git", "ca-certificates", "openssl", "python3-venv", "unattended-upgrades", *render.ASTERISK_PACKAGES)


def owned(reg: Registry) -> str | None:
    state = instances.container_state(PBX)
    if state and (not reg.pbx_id or system.run(["incus", "config", "get", PBX, "user.thinny.pbx"]).stdout.strip()
                  != reg.pbx_id):
        raise CommandError(f"{PBX} is not this server's shared PBX; refusing to use it")
    return state


LOOPBACK = f"127.0.0.1:{PBX_PORT}"
PROXY = {"type": "proxy", "bind": "host", "listen": f"tcp:{LOOPBACK}", "connect": f"tcp:{PBX_IP}:{PBX_PORT}"}


def endpoint(reg: Registry, *, allow_change: bool = False) -> tuple[str, bool]:
    """The local node's tail IPv4 and whether our exact private TCP forward is installed."""
    status = host.tailscale_status() or {}
    addresses = (status.get("Self") or {}).get("TailscaleIPs") or []
    try:
        network = ipaddress.ip_network("100.64.0.0/10")
        ips = [ip for ip in addresses if isinstance(ip, str) and ipaddress.ip_address(ip) in network]
    except ValueError:
        ips = []
    if len(ips) != 1:
        raise CommandError("install and start Tailscale with a tailnet IPv4 to verify private PBX access")
    if reg.pbx_ip and reg.pbx_ip != ips[0] and not allow_change:
        raise CommandError("tailnet IPv4 changed; verify the new ACL, then run thinny pbx setup --allow-remote")
    port = str(PBX_PORT)
    try:
        out = system.run(["tailscale", "serve", "status", "--json"]).stdout.strip()
        config = {} if out in ("", "null") else json.loads(out)
        tcp = config.get("TCP") or {}
        served = port in tcp
        if served and (not reg.pbx_ip or tcp[port] != {"TCPForward": LOOPBACK}):
            raise CommandError(f"Tailscale Serve port {port} is not thinny's private TCP forward")
        # Also refuse another handler targeting the loopback proxy, even on a different public port.
        tcp.pop(port, None)
        for entry in [config, *(config.get("Foreground") or {}).values(), *(config.get("Services") or {}).values()]:
            public = any(k.endswith(":" + port) and v for k, v in (entry.get("AllowFunnel") or {}).items())
            web = any(k.endswith(":" + port) for k in (entry.get("Web") or {}))
            if (port in (entry.get("TCP") or {}) or public or web
                    or re.search(rf'(127\.0\.0\.1|localhost):{port}\b', json.dumps(entry), re.I)):
                raise CommandError(f"conflicting Tailscale Serve or Funnel configuration for port {port}")
    except (ValueError, AttributeError, TypeError):
        raise CommandError("cannot verify Tailscale Serve configuration") from None
    return ips[0], served


def proxy_installed(reg: Registry) -> bool:
    device = instances.devices(PBX).get("remote")
    if device is not None and (not reg.pbx_ip or device != PROXY):
        raise CommandError(f"{PBX} already has a different or unmanaged remote device")
    return device is not None


def preflight(s: Settings, reg: Registry, *, allow_change: bool = False) -> str:
    host.check_pbx_port(s, reg)
    if owned(reg) != "RUNNING":
        raise CommandError("run thinny pbx setup first")
    ip, _ = endpoint(reg, allow_change=allow_change)
    if not proxy_installed(reg):
        listeners = system.run(["ss", "-Hltn", "sport", "=", f":{PBX_PORT}"]).stdout
        if any(line.split()[3] in (LOOPBACK, f"0.0.0.0:{PBX_PORT}", f"*:{PBX_PORT}") for line in listeners.splitlines()):
            raise CommandError(f"{LOOPBACK} is already in use")
    return ip


def publish(s: Settings, reg: Registry) -> None:
    preflight(s, reg)
    if not proxy_installed(reg):
        system.run(["incus", "config", "device", "add", PBX, "remote", "proxy",
                    *(f"{k}={v}" for k, v in PROXY.items() if k != "type")])
    if not endpoint(reg)[1]:
        try:
            system.run(["tailscale", "serve", "--bg", f"--tcp={PBX_PORT}", f"tcp://{LOOPBACK}"])
            if not endpoint(reg)[1]:
                raise CommandError("could not verify the private PBX forward")
        except BaseException:
            unpublish(reg)
            raise


def unpublish(reg: Registry) -> None:
    # Even during a tailscaled outage, remove the persistent proxy before the guest can boot with stale tokens.
    try:
        if endpoint(reg, allow_change=True)[1]:
            system.run(["tailscale", "serve", f"--tcp={PBX_PORT}", "off"])
            if endpoint(reg, allow_change=True)[1]:
                raise CommandError("could not remove the private PBX forward")
    finally:
        if owned(reg) and proxy_installed(reg):
            system.run(["incus", "config", "device", "remove", PBX, "remote"])


def route_id(name: str, profile: str) -> str:
    # 3310 limits IDs to 64 characters and folds '-' to '_' in token keys. Uppercase is
    # outside Thinny's instance/remote namespace. Hash the pair before any normalization.
    if profile == "default":
        return name
    return "P" + hashlib.sha256(f"{name}/{profile}".encode()).hexdigest()[:32]


def routing(reg: Registry) -> tuple[dict, dict]:
    routes, tokens, callers = {}, {}, {}
    policies = reg.remotes.copy()
    for inst in reg.current():
        if inst.state != "active" or not inst.pbx:
            continue
        policies[inst.name] = inst.pbx
        for profile, entry in inst.pbx_profiles.items():
            name = route_id(inst.name, profile)
            if name in policies or name in reg.instances:
                raise CommandError("shared PBX route ID collision")
            # Named entries cache the discovered display name as menu_label, not an explicit override.
            policies[name] = inst.pbx | {"token": entry["token"], "menu_label": entry.get("label_override"),
                                        "bot_title": entry.get("bot_title"), "profile_label": entry["menu_label"]}
    for name, policy in policies.items():
        routes[name] = {k: policy[k] for k in ("allowed_callers", "home_number") if k in policy}
        key = "PBX_TOKEN_" + name.replace("-", "_")
        if key in tokens:
            raise CommandError("shared PBX token key collision")
        tokens[key] = policy["token"]
        for number in policy["allowed_callers"]:
            callers.setdefault(number, []).append(name)
    if any(len(choices) > 9 for choices in callers.values()):
        raise CommandError("a caller can have at most nine choices")
    # Reserve each priority across the whole menu before considering lower-priority names.
    shared = {name for choices in callers.values() if len(choices) > 1 for name in choices}
    used = {number: set() for number in callers}
    for field in ("menu_label", "bot_title", "profile_label", None):
        for name in sorted(shared):
            policy = policies[name]
            label = policy.get(field)
            if field and not label:
                continue
            numbers = policy["allowed_callers"]
            taken = set().union(*(used[n] for n in numbers))
            if not field:
                if "profile_label" not in policy:
                    raise CommandError(f"shared caller: set a public name with thinny pbx connect {name} --menu-label NAME")
                # A route can share several menus. Never speak its private ID as a fallback.
                index = 0
                while not label or label.casefold() in taken:
                    label = "Profil " + chr(65 + index % 26) * (1 + index // 26)
                    index += 1
            key = label.casefold().replace("-", " ")
            if key in taken:
                if field == "menu_label":
                    raise CommandError("instances sharing a caller need distinct --menu-label names")
                continue
            for number in numbers:
                used[number].add(key)
            routes[name]["menu_label"] = label
            shared.remove(name)
    return routes, tokens


def deploy(reg: Registry, sip: dict | None = None, caller_id: str | None = None, *, allow_remote: bool = False,
           automatic: bool = False) -> str:
    """The checked server config; only its public certificate comes back."""
    routes, tokens = routing(reg)
    data = {"bind": PBX_IP, "port": PBX_PORT, "instances": routes, "tokens": tokens, "sip": sip, "caller_id": caller_id}
    if allow_remote or reg.remotes:
        data["remote"] = True
    if automatic:
        data["automatic"] = True
    # Killing incus exec need not stop an old installer. Serialize guest writes even after host interruption.
    result = in_container(PBX, ["flock", "/run/thinny-pbx.lock", "python3", "-I", INSTALLER],
                          input=json.dumps(data), check=False, timeout=1800)
    if result.returncode or not result.stdout:
        raise CommandError("shared PBX configuration failed; check routes, menu voice download, TLS, 3310 pin and "
                           "Docker in thinny-pbx; retry thinny pbx setup")
    return result.stdout


def setup(s: Settings, reg: Registry, *, allow_remote: bool = False) -> None:
    if settings.SECRETS_ENV.exists() and settings.SECRETS_ENV.stat().st_mode & 0o077:
        raise CommandError(f"chmod 600 {settings.SECRETS_ENV} first")
    sip = {"SIP_SERVER": "sip.odorik.cz"}
    for key in ("SIP_USER", "SIP_PASSWORD"):
        value = settings.secret(f"THINNY_PBX_{key}")
        if not value or not value.isprintable():
            raise CommandError(f"set THINNY_PBX_{key} in {settings.SECRETS_ENV} first")
        sip[key] = value
    caller_id = settings.secret("THINNY_PBX_CALLER_ID")
    if not caller_id and not settings.SECRETS_ENV.exists():
        caller_id = None  # Environment-only credentials don't imply removal from secrets.env.
    state = owned(reg)
    if PBX in reg.instances:
        raise CommandError(f"{PBX} is already an instance")
    if not reg.pbx_id:
        reg.pbx_id = secrets.token_hex(16)
        reg.save()
    host.firewall(s, reg)
    with system.step("shared PBX: private container"):
        if not state:
            pool = instances.pool_of(PBX)
            if pool not in instances.pool_sizes():
                instances.create_pool(PBX, 8)
            system.run(["incus", "init", instances.IMAGE, PBX, "--no-profiles", "--storage", pool,
                        "-c", f"user.thinny.pbx={reg.pbx_id}", "-c", "security.idmap.isolated=true",
                        "-c", "security.nesting=true", "-c", "security.privileged=false", "-c", "boot.autostart=true",
                        "-c", "limits.cpu=2", "-c", "limits.memory=2048MiB", "-c", "limits.processes=1000"], timeout=1800)
        instances.ensure_device(PBX, "eth0", "nic", "nictype=routed", f"ipv4.address={PBX_IP}", f"host_name={PBX}")
        if state != "RUNNING":
            system.run(["incus", "start", PBX])
            in_container(PBX, ["systemctl", "is-system-running", "--wait"], check=False, timeout=300)
        in_container(PBX, ["sh", "-ec", 'cat > "$1.new"; if ! cmp -s "$1.new" "$1"; then mv "$1.new" "$1"; '
                      'systemctl restart systemd-networkd; fi', "sh", "/etc/systemd/network/eth0.network"],
                     input=render.network_file(PBX_IP))
    with system.step("shared PBX: pinned 3310 service and Asterisk"):
        instances.ensure_packages(PBX, "thinny pbx setup", PACKAGES)
        in_container(PBX, ["sh", "-ec", '''
            cat > "$5.new"
            id pbx >/dev/null 2>&1 || useradd --system --user-group --home-dir "$1" --create-home --shell /usr/sbin/nologin pbx
            chmod 700 "$1"
            systemctl enable --now docker
            git init -q "$2"
            cd "$2"
            if [ "$(git rev-parse --verify HEAD 2>/dev/null)" != "$4" ]; then
                git fetch -q --depth 1 "$3" "$4"
                git checkout -q --force FETCH_HEAD
            fi
            test -f pbx_server.py || { echo 'This 3310 pin has no shared PBX'; exit 1; }
            python3 -m venv venv
            venv/bin/python -m pip install 'websockets>=14,<17'
            mv "$5.new" "$5"
        ''', "sh", str(pbx_guest.HOME), str(pbx_guest.ROOT), REPO, PIN, INSTALLER],
                     input=Path(pbx_guest.__file__).read_text(), timeout=1800)
        cert = deploy(reg, sip, caller_id, allow_remote=allow_remote)
    failed = []
    for inst in reg.current():
        if inst.state == "active" and inst.pbx:
            try:
                sync_client(s, inst, cert)
            except Exception:  # an untrusted gateway must not block certificate renewal for the others
                failed.append(inst.name)
    if reg.remotes and allow_remote:
        ip = preflight(s, reg, allow_change=True)
        if ip != reg.pbx_ip:
            reg.pbx_ip = ip
            for policy in reg.remotes.values():
                policy.pop("trust", None)
            reg.save()
    trust = hashlib.sha256(cert.encode()).hexdigest()
    stale = [name for name, policy in reg.remotes.items() if policy.get("trust") != trust]
    if stale:
        system.log("Remote admins must refresh PBX invitation (thinny pbx export): " + ", ".join(stale))
    if reg.remotes and not reg.pbx_ip:
        raise CommandError("verify the restored server's tailnet ACL, then run thinny pbx setup --allow-remote")
    if reg.pbx_ip:
        reconcile_remote(s, reg)
    if failed:
        raise CommandError(f"PBX provisioned but could not sync {', '.join(failed)}; check their .env and gateways, "
                           "then retry thinny pbx setup")
    print("Shared PBX provisioned. Check registration with: thinny pbx status")


def route(previous: dict, phone: dict, menu_label: str | None) -> dict:
    """Canonical numbers for both ends. 3310's --check rejects unsafe domestic aliases."""
    callers = []
    for raw in phone["PHONE_ALLOWED_CALLERS"].split(","):
        match = re.fullmatch(r"(?:\+|00)?([1-9][0-9]{1,14})", raw.strip())
        if not match:
            raise CommandError("use international caller numbers with country code, separated by commas")
        if match[1] in callers:
            raise CommandError("list each caller only once per instance")
        callers.append(match[1])
    result = {"allowed_callers": callers, "token": previous.get("token") or secrets.token_hex(32)}
    if menu_label is None:
        menu_label = previous.get("menu_label")
    if menu_label is not None:
        result["menu_label"] = pbx_profiles.checked_label(menu_label)
    if home := phone["PHONE_HOME_NUMBER"]:
        if not re.fullmatch(r"[0-9]+", home) or home.removeprefix("00") not in callers:
            raise CommandError("the outbound destination must be one of this instance's callers, international digits only")
        result["home_number"] = home
    return result


def check_leaf(cert: str) -> None:
    """Only the single public, self-signed server leaf as emitted by setup, never a CA or bundle."""
    with tempfile.NamedTemporaryFile(mode="w") as f:
        f.write(cert)
        f.flush()

        def openssl(*args):
            return subprocess.run(["openssl", *args], check=True, capture_output=True, text=True, timeout=10).stdout

        if openssl("x509", "-in", f.name, "-outform", "PEM") != cert or \
                openssl("x509", "-in", f.name, "-noout", "-ext", "basicConstraints").split()[-2:] != ["critical", "CA:FALSE"]:
            raise ValueError
        for ip in (PBX_IP, "127.0.0.1"):
            openssl("verify", "-trusted", f.name, "-check_ss_sig", "-purpose", "sslserver", "-verify_ip", ip, f.name)


def invitation(path: Path) -> dict:
    def unique(pairs):
        if len(pairs) != len(dict(pairs)):
            raise ValueError
        return dict(pairs)

    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o077:
                raise ValueError
            raw = f.read(65537)
            if len(raw) > 65536:
                raise ValueError
        data = json.loads(raw.decode(), object_pairs_hook=unique)
        if (data.keys() != {"version", "id", "token", "server_ip", "certificate", "revision", "route"}
                or type(data["version"]) is not int or data["version"] != 1 or data["revision"] != PIN
                or not NAME_RE.fullmatch(data["id"]) or data["id"] == PBX or not re.fullmatch("[0-9a-f]{64}", data["token"])
                or not isinstance(data["server_ip"], str) or data["server_ip"] == "100.100.100.100"
                or ipaddress.IPv4Address(data["server_ip"]) not in ipaddress.ip_network("100.64.0.0/10")):
            raise ValueError
        policy = data["route"]
        numbers = policy["allowed_callers"]
        phone = {"PHONE_ALLOWED_CALLERS": ",".join(numbers), "PHONE_HOME_NUMBER": ""}
        if (policy.keys() != {"allowed_callers", "menu_label"} or not isinstance(policy["menu_label"], str)
                or route(data, phone, policy["menu_label"])["allowed_callers"] != numbers
                or any(n.startswith("420") and len(n) == 12 and n[3:] in numbers for n in numbers)):
            raise ValueError
        check_leaf(data["certificate"])
        return data
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError, subprocess.SubprocessError, CommandError):
        raise CommandError("need a private root-owned PBX invitation (0600) from a matching 3310 revision with a valid "
                           "server certificate; check openssl and request a fresh thinny pbx export") from None


def client_env(name: str, profile: str = "default") -> dict:
    root = instances.home(name, profile)
    if profile != "default":
        instances.check_phone_profile(name, profile)
    env = instances.env_values(name, profile=profile)
    empty = not env and profile != "default" and not system.as_user(
        name, ["test", "!", "-s", str(root / ".env")], check=False, timeout=30).returncode
    if not (env or empty) or any(re.match(r"\s*(?:export\s+)?'?SIP_", key) for key in env):
        raise CommandError(f"{name}: need a readable .env without SIP settings")
    if not system.as_user(name, ["test", "-e", str(root / "phone/asterisk/pjsip.conf")],
                          check=False).returncode:
        raise CommandError(f"{name}: already has local Asterisk settings")
    return env


CLIENT_DEVICE = "thinny-phone"
CLIENT_URL = f"wss://{LOOPBACK}/phone"


def client_proxy(ip: str) -> dict:
    return {"type": "proxy", "bind": "instance", "listen": f"tcp:{LOOPBACK}", "connect": f"tcp:{ip}:{PBX_PORT}"}


def client_device(inst: Instance) -> dict | None:
    """Never take over a profile device, another container or even an identical unmanaged proxy."""
    name = inst.name
    info = json.loads(system.run(["incus", "query", f"/1.0/instances/{name}"]).stdout)
    devices = info["devices"]
    nic = devices.get("eth0", {})
    if (name == PBX or inst.port == PBX_PORT or devices.get("root", {}).get("pool") != instances.pool_of(name)
            or nic.get("ipv4.address") != inst.address or nic.get("host_name") != f"thinny-{inst.port}"):
        raise CommandError(f"{name}: need its own Thinny container, with port {PBX_PORT} free")
    device = info["expanded_devices"].get(CLIENT_DEVICE)
    if device is not None and (not inst.remote_pbx or device != devices.get(CLIENT_DEVICE)
                               or device != client_proxy(inst.remote_pbx["server_ip"])):
        raise CommandError(f"{name}: different or unmanaged {CLIENT_DEVICE} device")
    return device


def check_gateway(name: str) -> None:
    instances.ensure_phone_client(name, remote=True)
    try:
        enabled = instances.plugin_states(name).get("hermes-3310") == "enabled"
    except (CommandError, ValueError, TypeError, KeyError):
        enabled = False
    if not enabled:
        raise CommandError(f"{name}: enable the hermes-3310 plugin first")


def join(s: Settings, reg: Registry, name: str, path: Path, ask: Callable[[], dict]) -> None:
    inst = instances._active(reg, name)
    data = invitation(path)
    remote, ip = data["id"], data["server_ip"]
    old = inst.remote_pbx
    if (inst.pbx or old.get("pending") == "disconnect" or old and old["id"] != remote
            or any(i.name != name and i.remote_pbx.get("id") == remote for i in reg.current())):
        raise CommandError("conflicting shared PBX enrollment; disconnect it first")
    peers = (host.tailscale_status() or {}).get("Peer") or {}
    if (not any(ip in (peer.get("TailscaleIPs") or []) for peer in peers.values())
            or not re.search(r"\bdev tailscale0\b", system.run(["ip", "-4", "route", "get", ip]).stdout)):
        raise CommandError("the invitation must point to a Tailscale peer reachable via tailscale0 on this host")
    if instances.container_state(name) != "RUNNING":
        raise CommandError(f"{name}: container not running")
    device = client_device(inst)
    # A previous proxy can leave connections in TIME_WAIT even though its listener is gone.
    probe = ("import socket; s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); "
             f"s.bind(('127.0.0.1', {PBX_PORT}))")
    if not device and system.as_user(name, ["python3", "-I", "-c", probe], check=False).returncode:
        raise CommandError(f"{name}: need {LOOPBACK} free in the container")
    env = client_env(name)
    ca = str(instances.home(name) / "pbx.crt")
    values = {"PHONE_PBX_INSTANCE": remote, "PHONE_PBX_URL": CLIENT_URL, "PHONE_PBX_CA_FILE": ca,
              "PHONE_PBX_TOKEN": data["token"], "PHONE_ALLOWED_CALLERS": ",".join(data["route"]["allowed_callers"]),
              "PHONE_HOME_NUMBER": ""}
    first = "PHONE_PBX_INSTANCE" not in env
    phone = {k for k in env if re.match(r"\s*(?:export\s+)?'?PHONE_", k)}
    allowed = set() if first else values.keys() | {"PHONE_PIN"}
    if phone - allowed or not first and (not old or env["PHONE_PBX_INSTANCE"] != remote or not env.get("PHONE_PIN")
                                         or env.get("PHONE_PBX_URL") != CLIENT_URL or env.get("PHONE_PBX_CA_FILE") != ca):
        raise CommandError(f"{name}: conflicting phone settings in .env")
    check_gateway(name)
    policy = instances.settings_for(s, inst)
    if policy.hermes.get("platforms", {}).get("phone", {}).get("enabled") is False:
        raise CommandError(f"{name}: the policy disables phone calls")
    if first:
        values.update(ask())
    cert = data["certificate"]
    write_env = any(env.get(k) != v for k, v in values.items())
    write_cert = system.read_user_file(name, ca) != cert
    proxy = client_proxy(ip)
    membership = {"id": remote, "server_ip": ip, "revision": PIN, "trust": hashlib.sha256(cert.encode()).hexdigest()}
    if old != membership or device != proxy or write_env or write_cert or name in instances._pending():
        # Detach the old destination while it still matches the registry. Persist ownership before adding a device.
        if device and device != proxy:
            system.run(["incus", "config", "device", "remove", name, CLIENT_DEVICE])
            device = None
        inst.shared_pbx = True
        inst.remote_pbx = membership | {"pending": "join"}
        reg.save()
        instances.mark_restart([name])
        try:
            if first:
                instances.configure_voice(policy, name)
            if write_cert:
                system.write_user_file(name, ca, cert)
            if write_env:
                instances.set_env(name, values, expected=env)
            if not device:
                system.run(["incus", "config", "device", "add", name, CLIENT_DEVICE, "proxy",
                            *(f"{k}={v}" for k, v in proxy.items() if k != "type")])
            instances.start_or_restart_gateway(s, inst)
        except CommandError:
            raise CommandError(f"{name}: remote PBX join unfinished; check the device and gateway, then retry thinny pbx join") from None
        inst.remote_pbx = membership
        reg.save()
    print(f"{name}: configured for inbound calls as {remote}; check the gateway log for the connection")


def write_client(s: Settings, inst: Instance, cert: str, profile: str, env: dict, phone: dict | None = None) -> None:
    name = inst.name
    ca = str(instances.home(name, profile) / "pbx.crt")
    policy = inst.pbx if profile == "default" else inst.pbx_profiles[profile]
    values = {**(phone or {}), "PHONE_ALLOWED_CALLERS": ",".join(inst.pbx["allowed_callers"]),
              "PHONE_HOME_NUMBER": inst.pbx.get("home_number", ""), "PHONE_PBX_INSTANCE": route_id(name, profile),
              "PHONE_PBX_URL": f"wss://{PBX_IP}:{PBX_PORT}/phone", "PHONE_PBX_CA_FILE": ca,
              "PHONE_PBX_TOKEN": policy["token"]}
    if any(env.get(k) != v for k, v in values.items()) or system.read_user_file(name, ca) != cert:
        instances.mark_restart([name])
        if phone and profile == "default":
            instances.configure_voice(instances.settings_for(s, inst), name, profile)
        try:
            system.write_user_file(name, ca, cert)
            instances.set_env(name, values, expected=env, profile=profile)
        except CommandError:
            raise CommandError(f"{name}: could not write private phone settings; retry thinny pbx connect {name}") from None


def sync_client(s: Settings, inst: Instance, cert: str, phone: dict | None = None) -> None:
    name = inst.name
    env = client_env(name)
    write_client(s, inst, cert, "default", env, phone)
    # Don't leave a changed PIN or renewed certificate waiting for the timer.
    sync_named(s, inst, cert, (phone or env).get("PHONE_PIN", ""))


def sync_named(s: Settings, inst: Instance, cert: str, pin: str, prepared: dict | None = None) -> None:
    name = inst.name
    failed = False
    for profile in (inst.pbx_profiles if prepared is None else prepared):
        try:
            if not re.fullmatch("[0-9]{4,32}", pin):
                raise CommandError("check default PIN")
            if prepared is None:
                current = client_env(name, profile)
                if current.get("PHONE_PBX_INSTANCE") != route_id(name, profile):
                    raise CommandError("check profile settings")
            else:
                current = prepared[profile]
            write_client(s, inst, cert, profile, current, {"PHONE_PIN": pin})
        except Exception:
            failed = True
    if name in instances._pending():
        instances.start_or_restart_gateway(s, inst)
    if failed:
        raise CommandError(f"{name}: check named phone profiles; some settings could not be updated")


def line_idle() -> bool:
    result = in_container(PBX, pbx_guest.CHANNELS, timeout=10)
    if not re.search(r"^\d+ active channels?$", result.stdout, re.M):
        raise CommandError("cannot verify active PBX channels")
    return "0 active channels" in result.stdout.splitlines()


def reconcile_profiles(s: Settings, reg: Registry) -> None:
    """One locked timer pass. An unavailable or hostile tenant must not stop another's reconciliation."""
    failed = []
    for inst in reg.current():
        if inst.state != "active" or not inst.pbx:
            continue
        try:
            reconcile_instance(s, reg, inst)
        except Exception:  # no guest output, names, credentials or profile metadata in the host journal
            failed.append(inst.name)
    if failed:
        raise CommandError(f"phone profile sync failed for {', '.join(failed)}; check profiles, plugin and PBX; will retry")


def reconcile_instance(s: Settings, reg: Registry, inst: Instance) -> None:
    name = inst.name
    names = pbx_profiles.discover(name)
    default = names.pop("default")
    proposed = pbx_profiles.candidates(reg, inst, names)
    if not proposed and not inst.pbx_profiles and "profile_label" not in inst.pbx:
        return
    if not reg.pbx_id or owned(reg) != "RUNNING":
        raise CommandError("shared PBX offline")
    if not line_idle():
        return
    env = client_env(name)
    pin = env.get("PHONE_PIN")
    if (env.get("PHONE_PBX_INSTANCE") != name or env.get("PHONE_PBX_TOKEN") != inst.pbx["token"]
            or not isinstance(pin, str) or not re.fullmatch("[0-9]{4,32}", pin)):
        raise CommandError("check the default profile's phone settings")
    old, line = inst.pbx_profiles, inst.pbx
    policy = instances.settings_for(s, inst)
    if policy.hermes.get("platforms", {}).get("phone", {}).get("enabled") is False:
        raise CommandError("phone disabled by policy")
    environments = {}
    failed = False
    for profile in list(proposed):
        try:
            if names[profile] is None:
                raise CommandError("unreadable profile")
            current = client_env(name, profile)
            if (any(re.match(r"\s*(?:export\s+)?'?PHONE_", k) for k in current)
                    and current.get("PHONE_PBX_INSTANCE") != route_id(name, profile)):
                raise CommandError("conflicting profile phone settings")
            first = profile not in old or "PHONE_PBX_INSTANCE" not in current
            if instances.ensure_profile_phone(name, profile, first=first):
                instances.mark_restart([name])
            if first:
                instances.configure_voice(policy, name, profile)
            environments[profile] = current
        except Exception:  # retain its last good route; don't block removals or PIN changes for siblings
            failed = True
            if profile in old:
                proposed[profile] = old[profile]
            else:
                del proposed[profile]
    if not line_idle():   # a plugin installation can take minutes
        return
    inst.pbx_profiles = proposed
    inst.pbx = line.copy()
    # Another instance can still share this default's callers after its last sibling leaves.
    if not line.get("menu_label") and (proposed or "profile_label" in line):
        inst.pbx["bot_title"], inst.pbx["profile_label"] = default
    changed = old != proposed or line != inst.pbx
    try:
        if changed:
            cert = deploy(reg, automatic=True)
        else:
            cert = in_container(PBX, ["cat", str(pbx_guest.HOME / "cert.pem")], timeout=30).stdout
            if not cert:
                raise CommandError("missing PBX certificate")
    except BaseException:
        inst.pbx_profiles, inst.pbx = old, line
        raise
    if changed:
        reg.save()
    sync_named(s, inst, cert, pin, environments)
    if failed:
        raise CommandError("one or more profiles failed to sync")


def set_profile_label(reg: Registry, name: str, profile: str, label: str | None) -> None:
    inst = instances._active(reg, name)
    if profile not in inst.pbx_profiles:
        raise CommandError("menu label changes require an enrolled named profile")
    previous = inst.pbx_profiles[profile]
    updated = previous.copy()
    if label is None:
        updated.pop("label_override", None)
    else:
        updated["label_override"] = pbx_profiles.checked_label(label)
    if updated == previous:
        return
    if not reg.pbx_id or owned(reg) != "RUNNING" or not line_idle():
        raise CommandError("shared PBX offline or busy; retry when idle")
    inst.pbx_profiles[profile] = updated
    try:
        deploy(reg, automatic=True)
    except BaseException:
        inst.pbx_profiles[profile] = previous
        raise
    reg.save()


def profile_access(s: Settings, reg: Registry, name: str, profile: str, *, enable: bool) -> None:
    inst = instances._active(reg, name)
    instances.home(name, profile)   # validate before persisting a guest path component
    if profile == "default" or not inst.pbx:
        raise CommandError("--profile needs a named profile on an enrolled local instance")
    if enable:
        if profile in inst.pbx_excluded:
            inst.pbx_excluded.remove(profile)
            if profile in inst.pbx_cleanup:
                inst.pbx_cleanup.remove(profile)
            reg.save()
        print(f"{name}/{profile}: included on the next phone profile check")
        return
    if profile in inst.pbx_profiles:
        if owned(reg) != "RUNNING":
            raise CommandError("shared PBX offline; retry disconnect when it is back")
        previous = inst.pbx_profiles.pop(profile)
        try:
            deploy(reg)
        except BaseException:
            inst.pbx_profiles[profile] = previous
            raise
        inst.pbx_cleanup.append(profile)
    if profile not in inst.pbx_excluded:
        inst.pbx_excluded.append(profile)
        reg.save()
    finish_cleanup(s, reg, inst)
    print(f"{name}/{profile}: excluded from the shared PBX")


def change(s: Settings, reg: Registry, inst: Instance, new: dict) -> str:
    """Publish the checked server policy before handing out a credential or opening a NIC."""
    if not reg.pbx_id or owned(reg) != "RUNNING":
        raise CommandError("run thinny pbx setup first")
    old, inst.pbx = inst.pbx, new
    try:
        cert = deploy(reg)
    except BaseException:
        inst.pbx = old
        raise
    inst.shared_pbx = True
    reg.save()
    host.firewall(s, reg)
    return cert


def connect(s: Settings, reg: Registry, name: str, phone: dict, *, menu_label: str | None = None) -> None:
    inst = instances._active(reg, name)
    if inst.remote_pbx:
        raise CommandError(f"{name}: disconnect the remote PBX first")
    if inst.pbx_cleanup and not inst.pbx:   # a revoked sibling mustn't block PIN changes on a live line
        finish_cleanup(s, reg, inst)
    policy = route(inst.pbx, phone, menu_label)
    if "profile_label" in inst.pbx and "menu_label" not in policy:
        policy["profile_label"] = inst.pbx["profile_label"]
        policy["bot_title"] = inst.pbx.get("bot_title", "")
    client_env(name)
    instances.ensure_phone_client(name)
    cert = change(s, reg, inst, policy)
    sync_client(s, inst, cert, phone)
    print(f"{name} enrolled in the shared PBX")


def invite(s: Settings, reg: Registry, name: str, output: Path, *, callers: str | None = None,
           menu_label: str | None = None) -> None:
    """Without new callers, export the current credential. Never rotate implicitly."""
    validate_name(name)
    if callers is None:
        if name not in reg.remotes:
            raise CommandError(f"{name} is not a remote PBX gateway")
        policy = reg.remotes[name]
    else:
        if name in reg.instances or name in reg.remotes or name == PBX:
            raise CommandError(f"{name} is already in use; use thinny pbx export for an existing remote")
        policy = route({}, {"PHONE_ALLOWED_CALLERS": callers, "PHONE_HOME_NUMBER": ""}, menu_label)
    if os.path.lexists(output) or not output.parent.is_dir():
        raise CommandError("choose a new invitation file in an existing private directory")
    if issue := maintenance(reg, remote=True):
        raise CommandError(f"{issue}; run thinny pbx setup --allow-remote")
    ip = preflight(s, reg)
    result = in_container(PBX, ["openssl", "x509", "-in", str(pbx_guest.HOME / "cert.pem"), "-outform", "PEM"], check=False)
    cert = result.stdout
    if result.returncode or not re.fullmatch(r"-----BEGIN CERTIFICATE-----\n[A-Za-z0-9+/=\n]+-----END CERTIFICATE-----\n", cert):
        raise CommandError("cannot export the public PBX certificate")
    if callers is not None:
        reg.remotes[name] = policy
        try:
            if deploy(reg) != cert:
                raise CommandError("PBX certificate changed; run thinny pbx setup")
        except BaseException:
            del reg.remotes[name]
            raise
        reg.pbx_ip = ip
        reg.save()
        publish(s, reg)
    data = {"version": 1, "id": name, "token": policy["token"], "server_ip": ip, "certificate": cert,
            "revision": PIN, "route": {k: policy[k] for k in ("allowed_callers", "menu_label")}}
    try:
        # Publish only a complete private file. link, unlike replace, cannot clobber even a dangling symlink.
        with tempfile.NamedTemporaryFile(dir=output.parent, mode="w") as f:
            json.dump(data, f)
            f.write("\n")
            f.flush()
            os.link(f.name, output)
    except OSError:
        raise CommandError(f"cannot write invitation; retry thinny pbx export {name} with a new --output") from None
    policy["trust"] = hashlib.sha256(cert.encode()).hexdigest()
    reg.save()
    print(f"{name}: private invitation written. Transfer securely and delete; the token is reusable.")


def reconcile_remote(s: Settings, reg: Registry) -> None:
    if reg.remotes:
        publish(s, reg)
    else:
        unpublish(reg)
        reg.pbx_ip = ""
        reg.save()


def revoke(s: Settings, reg: Registry, name: str, *, replace: bool) -> None:
    # Cut the shared path before persisting revocation. Never reopen it until the guest accepted the new policy.
    cleanup_error = None
    if reg.pbx_ip:
        try:
            unpublish(reg)
        except CommandError as e:
            cleanup_error = e
    if replace:
        reg.remotes[name]["token"] = secrets.token_hex(32)
        reg.remotes[name].pop("trust", None)
    else:
        del reg.remotes[name]
    reg.save()
    if owned(reg) != "RUNNING":
        raise CommandError("remote policy saved; PBX offline, run thinny pbx setup before using the shared line")
    deploy(reg)
    if cleanup_error:
        raise CommandError(f"remote policy saved; {cleanup_error}; retry thinny pbx setup")
    if reg.pbx_ip:
        reconcile_remote(s, reg)
    print(f"{name}: remote token replaced; use thinny pbx export" if replace else f"{name}: remote route revoked")


def rotate(s: Settings, reg: Registry, name: str) -> None:
    if name in reg.remotes:
        return revoke(s, reg, name, replace=True)
    inst = instances._active(reg, name)
    if inst.remote_pbx:
        raise CommandError(f"rotate {inst.remote_pbx['id']} on the PBX server, then export and join again")
    if not inst.pbx:
        raise CommandError(f"{name} is not enrolled")
    cert = change(s, reg, inst, inst.pbx | {"token": secrets.token_hex(32)})
    sync_client(s, inst, cert)
    print(f"{name}: shared PBX token replaced")


def leave(s: Settings, reg: Registry, inst: Instance, *, disabling: bool) -> None:
    disabling = disabling or inst.state == "disabled"
    name, remote = inst.name, inst.remote_pbx["id"]
    print(f"{name}: local cleanup only. To revoke access run thinny pbx disconnect {remote} on the PBX server.")
    state = instances.container_state(name)
    device = client_device(inst) if state else None
    inst.remote_pbx["pending"] = "disconnect"
    reg.save()
    try:
        if device:
            system.run(["incus", "config", "device", "remove", name, CLIENT_DEVICE])
        if state == "RUNNING":
            env = instances.env_values(name)
            if not env or env.get("PHONE_PBX_INSTANCE", remote) != remote:
                raise CommandError("cannot identify the remote settings")
            if not disabling:
                instances.mark_restart([name])
                instances.set_config(instances.settings_for(s, inst), name, {"platforms.phone.enabled": "false"})
            keys = {k for k in env if k.startswith("PHONE_PBX_")}
            if keys:
                remove = keys | {"PHONE_PIN", "PHONE_ALLOWED_CALLERS", "PHONE_HOME_NUMBER"}
                instances.set_env(name, {}, remove=remove, expected=env)
            system.as_user(name, ["rm", "-f", str(instances.home(name) / "pbx.crt")])
            if not disabling:
                instances.start_or_restart_gateway(s, inst)
        elif not disabling:
            raise CommandError("container not running")
        else:
            system.log(f"{name}: offline, any stored credentials remain in the stopped container")
    except CommandError:
        raise CommandError(f"{name}: incomplete cleanup; check container and .env, then retry thinny pbx disconnect {name}") from None
    inst.remote_pbx = {}
    reg.save()


def finish_cleanup(s: Settings, reg: Registry, inst: Instance) -> None:
    for profile in inst.pbx_cleanup.copy():
        try:
            clear_client(s, inst, profile)
        except CommandError:
            continue
        inst.pbx_cleanup.remove(profile)
        reg.save()
    if inst.name in instances._pending():
        instances.start_or_restart_gateway(s, inst)
    if inst.pbx_cleanup:
        raise CommandError(f"{inst.name}: route revoked but profile cleanup incomplete; retry disconnect")


def clear_client(s: Settings, inst: Instance, profile: str) -> None:
    name = inst.name
    if profile != "default" and system.as_user(name, ["test", "-d", str(instances.home(name, profile))],
                                                check=False, timeout=30).returncode == 1:
        return
    env = client_env(name, profile)
    keys = {key for key in env if key.startswith("PHONE_PBX_")}
    if keys:
        if env.get("PHONE_PBX_INSTANCE") != route_id(name, profile):
            raise CommandError(f"{name}/{profile}: refusing to remove another line's settings")
        instances.mark_restart([name])
        instances.set_config(instances.settings_for(s, inst), name, {"platforms.phone.enabled": "false"}, profile=profile)
        instances.set_env(name, {}, remove=keys | {"PHONE_PIN", "PHONE_ALLOWED_CALLERS", "PHONE_HOME_NUMBER"},
                          expected=env, profile=profile)


def disconnect(s: Settings, reg: Registry, name: str, *, disabling: bool = False) -> None:
    if name in reg.remotes:
        return revoke(s, reg, name, replace=False)
    inst = reg.get(name)
    if inst.remote_pbx:
        return leave(s, reg, inst, disabling=disabling)
    if not inst.shared_pbx:
        raise CommandError(f"{name} is not a shared PBX client")
    if not inst.pbx and not reg.pbx_id:
        print(f"{name}: already disconnected locally")
        return
    # Revocation must also work during an outage. Close the NIC before asking the PBX,
    # and publish even on retry when this instance no longer has a route.
    if not disabling and inst.state == "active":
        inst.pbx_cleanup = sorted(set(inst.pbx_cleanup) | {"default", *inst.pbx_profiles})
    inst.pbx_profiles = {}
    inst.pbx = {}
    reg.save()
    host.firewall(s, reg)
    if reg.pbx_id and owned(reg) == "RUNNING":
        deploy(reg)
    elif reg.pbx_id:
        system.log("PBX offline: run thinny pbx setup before using the shared line again")
    if not disabling and inst.state == "active":
        finish_cleanup(s, reg, inst)
    print(f"{name} disconnected from the shared PBX")


def maintenance(reg: Registry, *, remote: bool = False) -> str:
    if not reg.pbx_id or owned(reg) != "RUNNING":
        return "shared PBX not running"
    for stamp in ("version", "asterisk-version"):
        result = in_container(PBX, ["head", "-n1", str(pbx_guest.HOME / stamp)], check=False)
        if result.returncode or result.stdout.strip() != PIN:
            return "shared PBX version differs from thinny's 3310 pin"
    if in_container(PBX, ["openssl", "x509", "-in", str(pbx_guest.HOME / "cert.pem"), "-checkend", "2592000",
                          "-noout"], check=False).returncode:
        return "shared PBX certificate missing or expires within 30 days"
    if remote or reg.remotes:
        if in_container(PBX, ["test", "!", "-e", str(pbx_guest.HOME / "restart")], check=False).returncode:
            return "shared PBX restart pending"
        cert = str(pbx_guest.HOME / "cert.pem")
        for ip in (PBX_IP, "127.0.0.1"):
            if in_container(PBX, ["openssl", "verify", "-CAfile", cert, "-verify_ip", ip, cert], check=False).returncode:
                return "shared PBX certificate needs both local and remote addresses"
        revision = in_container(PBX, ["git", "-C", str(pbx_guest.ROOT), "rev-parse", "HEAD"], check=False)
        if revision.returncode or revision.stdout.strip() != PIN:
            return "remote PBX checkout differs from thinny's 3310 pin"
    if reg.pbx_ip and not reg.remotes:
        return "remote PBX cleanup pending"
    if reg.remotes:
        try:
            if not reg.pbx_ip or not proxy_installed(reg) or not endpoint(reg)[1]:
                return "remote PBX transport not ready"
        except CommandError as e:
            return str(e)
    return ""


def remote_clients(reg: Registry):
    for inst in reg.instances.values():
        if not (remote := inst.remote_pbx):
            continue
        name = inst.name
        message = f"{name}: inbound remote PBX as {remote['id']} via {remote['server_ip']}"
        fix = f"thinny pbx join {name} <fresh-export>"
        if remote.get("pending") == "disconnect":
            fix = f"thinny pbx disconnect {name}"
        elif not remote.get("pending") and remote["revision"] == PIN and name not in instances._pending():
            try:
                env = client_env(name)
                ca = str(instances.home(name) / "pbx.crt")
                if (client_device(inst) and env.get("PHONE_PBX_INSTANCE") == remote["id"] and env.get("PHONE_PBX_TOKEN")
                        and env.get("PHONE_PBX_URL") == CLIENT_URL and env.get("PHONE_PBX_CA_FILE") == ca
                        and hashlib.sha256(system.read_user_file(name, ca).encode()).hexdigest() == remote["trust"]):
                    check_gateway(name)
                    fix = ""
            except (CommandError, ValueError):
                pass
        yield message, fix


def status(reg: Registry) -> int:
    gateways = list(remote_clients(reg))
    failed = any(fix for _, fix in gateways)
    for message, fix in gateways:
        print(message + (f"; check or retry: {fix}" if fix else "; configured (connection not tested)"))
    if gateways and not reg.pbx_id:
        return int(failed)
    if issue := maintenance(reg):
        print(f"{issue}. Run: thinny pbx setup")
        return 1
    clients = []
    for inst in reg.current():
        if inst.state == "active" and inst.pbx:
            clients.append(inst.name)
            clients.extend(f"{inst.name}/{p}" for p in inst.pbx_profiles)
    clients.extend(f"{name} (remote)" for name in sorted(reg.remotes))
    result = in_container(PBX, ["docker", "exec", pbx_guest.ASTERISK, "asterisk", "-rx", "pjsip show registrations"],
                          check=False, timeout=30)
    registered = not result.returncode and "Registered" in result.stdout.split()
    active = not in_container(PBX, ["systemctl", "is-active", "--quiet", pbx_guest.SERVICE], check=False).returncode
    service = ("active" if active else "down") if clients else "idle"
    print(f"Shared PBX {PBX_IP}:{PBX_PORT}: SIP {'registered' if registered else 'not registered'}; service {service}")
    print("Enrolled: " + (", ".join(clients) or "none (thinny pbx connect <name>)"))
    return int(failed or not registered or bool(clients) and not active)
