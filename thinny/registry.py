"""Instance registry (/var/lib/thinny/instances.json), the source of truth for which instances exist.

A disabled or removed instance stays, so its name, its address and its Webapp port are not
handed to another instance, until `instance remove --purge` deletes it.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path

REGISTRY = Path("/var/lib/thinny/instances.json")
STATES = ("pending", "active", "disabled", "removed")
SUBNET = ipaddress.ip_network("10.78.0.0/24")   # container addresses
NAME_RE = re.compile(r"[a-z][a-z0-9-]{0,30}[a-z0-9]")


class RegistryError(Exception):
    pass


@dataclass
class Instance:
    name: str
    port: int
    access: str
    url: str = ""
    address: str = ""
    state: str = "pending"
    built_ins: str = ""   # render.BUILT_INS its container last got in full
    moved: bool = False   # from another server: a resumed add keeps its users' settings
    lock: list[str] | None = None   # its own model lock, the models it allows ([]: unlocked); None: the server's
    lock_provider: str = ""         # the provider of its own lock
    trace_sheet: str = ""           # the Apps Script URL of the Google Sheet that gets its access trace too
    frontend: str = "webapp"        # what its users open: Hermes's Webapp, or webui (hermes-webui)
    group: str = ""                 # the group whose Hermes settings its policy pins
    mailbox: str = ""               # the address of its mailbox, which thinny created and deletes with it,
    own_mailbox: bool = False       # unless the admin did (email.provider custom)
    pbx: dict = field(default_factory=dict, repr=False)   # shared line's route and token; never the PIN
    proxy_override: bool | None = None   # True: enrolled, False: excluded, None: follow cli_proxy_api.access
    proxy_key: str = field(default="", repr=False)   # only for this instance's inference gate
    shared_pbx: bool = False        # skip local telephony packages, even before connecting or after disconnecting
    redesign: bool | None = None    # old registries recorded the last webapp.redesign applied; no longer used
    remote_pbx: dict = field(default_factory=dict)   # client of another server; credentials stay in the guest
    pbx_profiles: dict[str, dict] = field(default_factory=dict, repr=False)   # named Hermes profiles only
    pbx_excluded: list[str] = field(default_factory=list)   # persists across profile recreation and line reconnects
    pbx_cleanup: list[str] = field(default_factory=list)    # revoked profiles still awaiting guest cleanup


def validate_name(name: str) -> None:
    if not NAME_RE.fullmatch(name):
        raise RegistryError(
            f"invalid name {name!r}: 2-32 characters, lowercase letters, digits and '-', "
            "starting with a letter")


class Registry:
    def __init__(self, instances: dict[str, Instance] | None = None, pbx_id: str = ""):
        self.instances = instances or {}
        self.pbx_ip = ""   # the Tailscale node where we manage the private TCP forward, until cleanup succeeds
        self.remotes: dict[str, dict] = {}   # PBX routes, not tenants
        self.pbx_id = pbx_id   # matches user.thinny.pbx on the dedicated Incus container

    @classmethod
    def load(cls, path: Path = REGISTRY) -> Registry:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return cls()
        data = data.get("registry_v2", data)
        reg = cls({name: Instance(name=name, **fields) for name, fields in data["instances"].items()},
                  data.get("pbx_id", ""))
        reg.pbx_ip = data.get("pbx_ip", "")
        reg.remotes = data.get("remotes", {})
        if reg.remotes.keys() & reg.instances.keys():
            raise RegistryError("a remote PBX ID is also a local instance")
        return reg

    def save(self, path: Path = REGISTRY) -> None:
        # Any account may read the update status next to it (extras/nightly-watch), not list the directory.
        path.parent.mkdir(parents=True, exist_ok=True)
        path.parent.chmod(0o711)
        optional = ("remote_pbx", "pbx_profiles", "pbx_excluded", "pbx_cleanup")
        data = {"instances": {inst.name: {k: v for k, v in asdict(inst).items() if k != "name" and (v or k not in optional)}
                              for inst in sorted(self.instances.values(), key=lambda inst: inst.port)}}
        if self.pbx_id:
            data["pbx_id"] = self.pbx_id
        if self.remotes or self.pbx_ip:
            # Older versions require top-level instances. Fail closed instead of silently dropping credentials.
            data = {"registry_v2": {**data, "remotes": self.remotes, "pbx_ip": self.pbx_ip}}
        tmp = path.with_name(path.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1)
            f.write("\n")
        os.replace(tmp, path)

    def get(self, name: str) -> Instance:
        try:
            return self.instances[name]
        except KeyError:
            raise RegistryError(f"no instance named {name!r} (see thinny instance list)") from None

    def add(self, name: str, access: str, port_range: tuple[int, int]) -> Instance:
        validate_name(name)
        if name in self.instances or name in self.remotes:
            raise RegistryError(f"{name!r} already exists")
        instance = Instance(name=name, port=self.next_port(port_range), access=access, address=self.next_address())
        self.instances[name] = instance
        return instance

    def next_port(self, port_range: tuple[int, int]) -> int:
        used = {inst.port for inst in self.instances.values()}
        for port in range(port_range[0], port_range[1] + 1):
            if port not in used:
                return port
        raise RegistryError(f"no free Webapp port left in {port_range[0]}-{port_range[1]}")

    def next_address(self) -> str:
        used = {inst.address for inst in self.instances.values()}
        for address in map(str, SUBNET.hosts()):
            if address not in used:
                return address
        raise RegistryError(f"no free container address left in {SUBNET}")

    def current(self) -> list[Instance]:
        """Instances that are neither disabled nor removed, in port order."""
        return sorted((inst for inst in self.instances.values() if inst.state not in ("disabled", "removed")),
                      key=lambda inst: inst.port)
