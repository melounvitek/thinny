"""thinny uninstall: every instance's container and everything thinny set up, removed. Each step skips
what is already gone, so a rerun after a failure continues."""

from __future__ import annotations

import contextlib
import shutil
import socket
import sys
from pathlib import Path

from . import dashboard, host, instances, pbx, proxy, purelymail, render, settings, system, telegram, update
from .registry import Registry
from .system import CommandError, log

SUDOERS = Path("/etc/sudoers.d/thinny-checks")   # README's rule for status and doctor
COMMAND = Path(host.THINNY)
COMPLETION = Path("/usr/share/bash-completion/completions/thinny")
LIB = Path("/usr/local/lib/thinny")     # where install.sh put thinny; host.LIB is wherever this code runs from
CLONE = Path("/usr/local/src/thinny")   # bin/install's clone


def run() -> None:
    """Once the admin types the hostname on a terminal, remove every instance's container (whatever its
    state), then thinny's host setup, then thinny itself. A failed step stops it with the registry kept.
    Packages stay: other software may use them."""
    reg = Registry.load()
    if not sys.stdin.isatty():
        raise CommandError("no terminal to confirm on; nothing removed")
    print("This deletes every instance, with all its data:")
    mailboxes = {inst.name: f", own mailbox {inst.mailbox}, which stays" if inst.own_mailbox else
                 f", mailbox {inst.mailbox}" for inst in reg.instances.values() if inst.mailbox}
    print("\n".join(f"  {inst.name} ({inst.state}{mailboxes.get(inst.name, '')})"
                    for inst in reg.instances.values()) or "  (none)")
    if proxy.STATE.exists():
        print("  CLIProxyAPI and its local sign-ins (not any remote account)")
    if reg.pbx_id:
        print(f"  {render.PBX} (shared PBX)")
    print("It also removes what thinny set up: the Incus profile and the instances' storage pools, the\n"
          "firewall table and its check, the nightly update, the access trace, the\n"
          f"Webapps' Caddy and Tailscale sites, the dashboard, {settings.CONFIG_TOML.parent}, {host.MANAGED},\n"
          f"{system.STATE_DIR} and thinny itself.")
    hostname = socket.gethostname()
    try:
        answer = input(f"Type this server's hostname ({hostname}) to remove it all: ")
    except (EOFError, KeyboardInterrupt):
        print()
        answer = ""
    if answer.strip() != hostname:
        raise CommandError("nothing removed")

    if reg.pbx_ip:
        pbx.unpublish(reg)
    if (host.SYSTEMD / "thinny-update.timer").exists():
        system.run(["systemctl", "disable", "--now", "thinny-update.timer"])
        system.run(["systemctl", "stop", "thinny-update.service"])
    if (host.SYSTEMD / "thinny-trace.service").exists():
        system.run(["systemctl", "disable", "--now", "thinny-trace.service"])
    if (host.SYSTEMD / "thinny-firewall.timer").exists():   # its check would load the table again once it is deleted
        system.run(["systemctl", "disable", "--now", "thinny-firewall.timer"])
        system.run(["systemctl", "stop", "thinny-firewall.service"])   # a check that is running
    if (host.SYSTEMD / "thinny-pbx-profiles.timer").exists():
        system.run(["systemctl", "disable", "--now", "thinny-pbx-profiles.timer"])
        system.run(["systemctl", "stop", "thinny-pbx-profiles.service"])
    had_dashboard = host.dashboard_access() is not None
    dashboard.turn_off()
    if proxy.STATE.exists():
        proxy.stop(proxy.GATE)
        proxy.stop(proxy.SERVICE)
        host.unpublish(host.proxy_access(), "CLIProxyAPI")
        for user in (proxy.GATE, proxy.SERVICE):
            (host.SYSTEMD / f"{user}.service").unlink(missing_ok=True)
            marker = proxy.STATE / f"created-{user}"
            if marker.exists() and marker.read_text() == str(system.uid_of(user)):
                system.run(["userdel", user])
        proxy.GATE_FILE.unlink(missing_ok=True)
        for path in (proxy.HOME, proxy.BIN, proxy.STATE):
            if path.exists():
                shutil.rmtree(path)
    left = []   # mailboxes Purelymail keeps: their failure must not keep thinny here
    for inst in reg.instances.values():
        if inst.mailbox and not inst.own_mailbox:
            try:
                purelymail.delete(inst.mailbox)
            except (settings.SettingsError, CommandError) as e:
                log(f"{inst.name}: {e}")
                left.append(inst.mailbox)
    for inst in reg.instances.values():
        if instances.container_state(inst.name) is not None:
            log(f"deleting {inst.name}'s container")
            system.run(["incus", "delete", "--force", inst.name])
    if reg.pbx_id and pbx.owned(reg):
        system.run(["incus", "delete", "--force", render.PBX])
    if host.tailscale_status() is not None:
        for port in sorted(host.tailscale_served_ports() & {inst.port for inst in reg.instances.values()}):
            system.run(["tailscale", "serve", f"--https={port}", "off"])
    if host.CADDYFILE.exists() and render.HEADER in host.CADDYFILE.read_text():
        system.run(["systemctl", "disable", "--now", "caddy"])
        host.CADDYFILE.unlink()
    if render.PROFILE in instances.names("profile", "list"):
        system.run(["incus", "profile", "delete", render.PROFILE])
    for pool in instances.pool_sizes():   # also one an add or a move here left without its instance
        system.run(["incus", "storage", "delete", pool])
    for unit in ("thinny-update.service", "thinny-update.timer", "thinny-trace.service", "thinny-firewall.service",
                 "thinny-firewall.timer", "thinny-pbx-profiles.service", "thinny-pbx-profiles.timer",
                 "incus.service.d/thinny.conf"):
        (host.SYSTEMD / unit).unlink(missing_ok=True)
    with contextlib.suppress(OSError):  # gone, or with the admin's own drop-ins
        (host.SYSTEMD / "incus.service.d").rmdir()
    system.run(["systemctl", "daemon-reload"])
    if "table inet thinny" in system.run(["nft", "list", "tables"]).stdout.splitlines():
        system.run(["nft", "delete", "table", "inet", "thinny"])  # incus.service no longer loads it
    host.SYSCTL_FILE.unlink(missing_ok=True)  # the running values stay: Docker or Tailscale may need forwarding
    SUDOERS.unlink(missing_ok=True)
    for path in (host.MANAGED, settings.CONFIG_TOML.parent, system.STATE_DIR):
        if path.exists():
            shutil.rmtree(path)
    system.LOG_FILE.unlink(missing_ok=True)
    source = LIB / "source"
    clone = source.read_text().strip() if source.exists() else ""
    if clone == str(CLONE) and CLONE.exists():
        shutil.rmtree(CLONE)
    # Last: until here a failure leaves a thinny to run again. Python has its modules loaded.
    COMPLETION.unlink(missing_ok=True)
    COMMAND.unlink(missing_ok=True)
    if LIB.exists():
        shutil.rmtree(LIB)
    update.SELF_UPDATE_LOCK.unlink(missing_ok=True)
    system.LOCK_FILE.unlink(missing_ok=True)
    telegram.LOCK.unlink(missing_ok=True)

    print("thinny is removed.\n"
          "  The packages stay (Incus, Caddy, btrfs-progs, nftables, curl, Git, Python 3,\n"
          "  bash-completion); apt purge removes those nothing else uses.\n"
          "  IP forwarding and user namespaces stay on until the next reboot.")
    if had_dashboard:
        print("  The dashboard's Prometheus and Grafana stay installed, masked, with their history.")
    if clone and clone != str(CLONE):
        print(f"  The clone {clone} stays.")
    if left:
        print(f"  Mailboxes it could not delete stay in Purelymail: {', '.join(left)}")
