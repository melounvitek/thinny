"""Provision the shared phone line, never inside a tenant. All changes hold thinny's lock."""

from __future__ import annotations

import json
import secrets
from pathlib import Path

from . import host, instances, pbx_guest, render, settings, system
from .registry import Registry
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


def deploy(reg: Registry, sip: dict | None = None) -> str:
    """The checked server config; only its public certificate comes back."""
    routes, tokens = {}, {}
    for inst in reg.current():
        if inst.state == "active" and inst.pbx:
            routes[inst.name] = {k: v for k, v in inst.pbx.items() if k != "token"}
            tokens["PBX_TOKEN_" + inst.name.replace("-", "_")] = inst.pbx["token"]
    data = {"bind": PBX_IP, "port": PBX_PORT, "instances": routes, "tokens": tokens, "pin": PIN, "sip": sip}
    result = in_container(PBX, ["python3", "-I", INSTALLER], input=json.dumps(data), check=False, timeout=1800)
    if result.returncode or not result.stdout:
        raise CommandError("shared PBX configuration failed; check the routes, TLS, 3310 pin and Docker in thinny-pbx; "
                           "retry thinny pbx setup")
    return result.stdout


def setup(s: Settings, reg: Registry) -> None:
    if settings.SECRETS_ENV.exists() and settings.SECRETS_ENV.stat().st_mode & 0o077:
        raise CommandError(f"chmod 600 {settings.SECRETS_ENV} first")
    sip = {"SIP_SERVER": "sip.odorik.cz"}
    for key in ("SIP_USER", "SIP_PASSWORD"):
        value = settings.secret(f"THINNY_PBX_{key}")
        if not value or not value.isprintable():
            raise CommandError(f"set THINNY_PBX_{key} in {settings.SECRETS_ENV} first")
        sip[key] = value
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
            test -x venv/bin/python || python3 -m venv venv
            venv/bin/python -m pip install 'websockets>=14,<17'
            mv "$5.new" "$5"
        ''', "sh", str(pbx_guest.HOME), str(pbx_guest.ROOT), REPO, PIN, INSTALLER],
                     input=Path(pbx_guest.__file__).read_text(), timeout=1800)
        deploy(reg, sip)
    print("Shared PBX provisioned. Check registration with: thinny pbx status")


def status(reg: Registry) -> int:
    if not reg.pbx_id or owned(reg) != "RUNNING":
        print("Shared PBX not running. Run: thinny pbx setup")
        return 1
    clients = [i.name for i in reg.current() if i.state == "active" and i.pbx]
    result = in_container(PBX, ["docker", "exec", pbx_guest.ASTERISK, "asterisk", "-rx", "pjsip show registrations"],
                          check=False, timeout=30)
    registered = not result.returncode and "Registered" in result.stdout.split()
    active = not in_container(PBX, ["systemctl", "is-active", "--quiet", pbx_guest.SERVICE], check=False).returncode
    print(f"Shared PBX {PBX_IP}:{PBX_PORT}: SIP {'registered' if registered else 'not registered'}; "
          f"gateway service {('active' if active else 'down') if clients else 'idle'}")
    print("Enrolled: " + (", ".join(clients) or "none (thinny pbx connect <name>)"))
    return int(not registered or bool(clients) and not active)
