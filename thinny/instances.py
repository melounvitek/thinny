"""Adding, changing and removing instances. Each instance has its own Incus container; everything in
its home runs as the instance's account, inside it."""

from __future__ import annotations

import base64
import contextlib
import dataclasses
import datetime as dt
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import sys
import tempfile
import textwrap
import time
import tomllib
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

from . import host, pbx, proxy, purelymail, render, trace
from .registry import Instance, Registry, RegistryError, validate_name
from .settings import ACCESS_METHODS, Settings, check_terminal, group_file, instance_file, secret
from .system import (INSTANCE_UID, STATE_DIR, CommandError, as_user, as_user_cmd, as_user_interactive, gateway_active,
                     http_status, in_container, log, printable, read_user_file, run, step, tailscale_name, uid_of,
                     write_file, write_user_file)

AUTH_PREFIX = "HERMES_DASHBOARD_BASIC_AUTH_"
RESTART_TIMEOUT = 45 * 60  # a restart waits for a running reply (up to 30 min by default)
RESTART_PENDING = STATE_DIR / "restart-pending"
IMAGE = "images:debian/13"
SERVER_DISK = "/var/lib/incus"   # where Incus keeps the instances' pools, each a file
POOL_PREFIX = "thinny-"
POOL_KEY = STATE_DIR / "pool-key"   # root's only; without it, thinny would not find the pools
URL_RE = re.compile(r"https?://[a-z0-9.-]+(:\d+)?/?")
CLAUDE_INSTALLER = "https://claude.ai/install.sh"
# The email client of Hermes's himalaya skill, for a mailbox. v2 dropped the commands the skill uses (template,
# MML, --output). Its releases publish no checksums; these are GitHub's for the release's files.
HIMALAYA = "v1.2.0"
HIMALAYA_SHA256 = {"x86_64": "e04e6382e3e664ef34b01afa1a2216113194a2975d2859727647b22d9b36d4e4",
                   "aarch64": "643020b220991fac67726f3be11310fcf806e757feadbbab3efbddd713597872"}
HIMALAYA_BIN = "/usr/local/bin/himalaya"
TINYASR_FILES = host.FILES / "tinyasr"
TINYASR_DIR = "/usr/local/lib/tinyasr"
MINIMAL_FILES = host.FILES / "thinny-minimal"
WEBUI_GIT = f"https://github.com/{host.WEBUI_REPO}"
FRONTEND_NAMES = {"webapp": "Webapp", "webui": "WebUI"}
CGROUPS = Path("/sys/fs/cgroup")   # each container's as lxc.payload.<name>
MEMORY_PENDING = Path("/run/thinny-memory")   # live limits last at most until reboot
# The Claude subscription plugin's provider; it signs in through Claude Code.
CLAUDE_PROVIDER = "claude-subscription-directsdk-experimental"
PROVIDER_NAMES = {"openai-codex": "ChatGPT", CLAUDE_PROVIDER: "Claude"}
# The labels of the windows in `hermes usage --json`: Codex's, then the Claude subscription plugin's.
FIVE_HOURS, WEEK = ("Session", "Current session"), ("Weekly", "Current week")
USAGE_TIMEOUT = 20   # per command; the plugin asks Claude Code, which may take 10 s
# Host folders in a container. Incus does not lock a disk added to a running container read-only, and with
# shift its root could remount it and write into the folder as the host's root. Without shift, it is just
# another account there. "shift=false", not left out, so older disks lose their shift too.
READ_ONLY = ("readonly=true", "shift=false")
# The phone's voice and what it says itself on a server in Czech (else the phone plugin's English and Hermes's
# English voice), from the plugin's README.
PHONE_CZECH = {"tts.piper.voice": "cs_CZ-jirka-medium"} | {
    f"plugins.entries.hermes-3310.settings.{key}": value for key, value in {
        "language": "cs",
        "instructions": "Odpovídej česky, mluveným stylem.",
        "phrase_pin": "Zadej kód a mřížku.",
        "phrase_pin_spoken": "Zadej kód a mřížku, nebo ho řekni.",
        "phrase_wrong_pin": "Špatný kód.",
        "phrase_hello": "Ahoj, tady Hermes. Co potřebuješ?",
        "phrase_bye": "Na shledanou.",
        "phrase_not_understood": "Nerozuměl jsem, zopakuj to prosím.",
        "phrase_stopped": "Zastaveno.",
        "phrase_denied": "Tohle potřebuje schválení, to po telefonu nejde.",
        "phrase_approval": "Potřebuju tvoje schválení.",
        "phrase_approval_addresses": "Adresy v tom:",
        "phrase_approval_dangerous": "Bezpečnostní kontrola to považuje za nebezpečné.",
        "phrase_approval_keys": "Jedničkou to jednou povolíš, dvojkou odmítneš.",
        "phrase_approved": "Povoleno.",
        "phrase_refused": "Odmítnuto.",
        "phrase_missed": "Zkoušel jsem ti volat.",
    }.items()}


def hermes(name: str, args: list[str], *, profile: str | None = None, **kw):
    if profile not in (None, "default"):
        kw.setdefault("timeout", 60)
    return as_user(name, ["hermes", *(["-p", profile] if profile is not None else []), *args], **kw)


def password_hash(password: str) -> str:
    """The hash format of Hermes's basic sign-in (plugins/dashboard_auth/basic)."""
    salt = secrets.token_bytes(16)
    key = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32, maxmem=0)
    return f"scrypt$16384$8$1${base64.b64encode(salt).decode()}${base64.b64encode(key).decode()}"


def home(name: str, profile: str = "default") -> PurePosixPath:
    """The instance's Hermes home inside its container (its path names the Webapp cookies)."""
    root = PurePosixPath(f"/home/{name}/.hermes")
    if profile == "default":
        return root
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", profile):
        raise CommandError("invalid Hermes profile name")
    return root / "profiles" / profile


def webui_files(name: str) -> dict[str, PurePosixPath]:
    """Where hermes-webui lives in the instance's container: its checkout, unit, password and state."""
    user = PurePosixPath(f"/home/{name}")
    return {"checkout": user / "hermes-webui", "unit": user / ".config/systemd/user/hermes-webui.service",
            "password": user / ".config/hermes-webui.env", "state": home(name) / "webui"}


def url_for(s: Settings, inst: Instance) -> str:
    ts = tailscale_name() if inst.access == "tailscale" else ""
    return render.instance_url(s, inst.name, inst.access, inst.port, url=inst.url, tailscale_name=ts)


# ---------- pieces ----------

def names(*args: str) -> set[str]:
    """Incus 6.0.0 lacks --columns on several lists. Validate the whole list before any cleanup;
    don't include JSON in errors as it can contain private configuration."""
    cmd = ["incus", *args, "--format", "json"]
    result = run(cmd, check=False)
    if result.returncode:
        raise CommandError(f"{' '.join(cmd)} -> exit {result.returncode}")
    try:
        rows = json.loads(result.stdout)
    except ValueError:
        rows = None
    if not isinstance(rows, list) or not all(isinstance(row, dict) and isinstance(row.get("name"), str)
                                             and row["name"] and "/" not in row["name"] for row in rows):
        raise CommandError(f"{' '.join(cmd)}: expected a list of named objects")
    return {row["name"] for row in rows}


def container_state(name: str) -> str | None:
    """RUNNING, STOPPED, ... or None when there is no such container."""
    out = run(["incus", "list", "--format", "csv", "--columns", "s", f"^{name}$"]).stdout.strip()
    return out or None


def container_states() -> dict[str, str]:
    """Every container's state (RUNNING, STOPPED, ...) by its name, in one incus list."""
    out = run(["incus", "list", "--format", "csv", "--columns", "ns"]).stdout
    return dict(line.split(",", 1) for line in out.splitlines() if line)


def pool_of(name: str) -> str:
    """The instance's own Incus storage pool, sized to its disk: df in its container shows that, not the
    server's disk. Every container sees each pool's name (its btrfs label and loop file), so it comes from the
    instance's name and a key of this server's."""
    if not POOL_KEY.exists():
        POOL_KEY.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=POOL_KEY.parent)   # root's only
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_hex(32))
        with contextlib.suppress(FileExistsError):
            os.link(tmp, POOL_KEY)   # never in place of the one another thinny made meanwhile
        os.unlink(tmp)
    return POOL_PREFIX + hmac.new(POOL_KEY.read_bytes(), name.encode(), hashlib.sha256).hexdigest()[:12]


def pool_sizes() -> dict[str, int]:
    """The size in bytes of each instance's pool by the pool's name, also of one whose instance is gone."""
    pools = json.loads(run(["incus", "storage", "list", "--format", "json"]).stdout)
    return {p["name"]: int(p["config"]["size"].removesuffix("GiB")) * 2**30
            for p in pools if p["name"].startswith(POOL_PREFIX)}


def check_room(name: str, disk_gb: int) -> None:
    """Refuse `disk_gb` GiB of disk for the instance when the instances' disks would take more than 80% of the
    server's together: each is a file on it, which grows as its instance writes, and full they would leave the
    server no room for itself."""
    total = sum((pool_sizes() | {pool_of(name): disk_gb * 2**30}).values())
    most = shutil.disk_usage(SERVER_DISK).total * 0.8
    if total > most:
        raise CommandError(f"{name} cannot have {disk_gb} GiB of disk: the instances' disks would take "
                           f"{total / 2**30:.0f} GiB together, more than 80% of the server's disk "
                           f"({most / 2**30:.0f} GiB)")


def create_pool(name: str, disk_gb: int) -> None:
    """The instance's pool: a btrfs file on the server's disk that grows as the instance writes, up to its size."""
    check_room(name, disk_gb)
    # Compressed, which about halves an instance's disk use (its size counts the compressed size). Forced: btrfs's
    # own guess left most of Chromium and Claude Code uncompressed. Incus's default option first.
    run(["incus", "storage", "create", pool_of(name), "btrfs", f"size={disk_gb}GiB",
         "btrfs.mount_options=user_subvol_rm_allowed,compress-force=zstd:1"], timeout=600)


def delete_pool(name: str) -> None:
    """The instance's pool, if it has one, once its container is gone (Incus deletes the image it unpacked there)."""
    if pool_of(name) in pool_sizes():
        run(["incus", "storage", "delete", pool_of(name)])


def devices(name: str) -> dict[str, dict[str, str]]:
    """The container's own devices (not its profile's): name -> properties."""
    return json.loads(run(["incus", "query", f"/1.0/instances/{name}"]).stdout)["devices"]


def hermes_settings(s: Settings, inst: Instance) -> dict:
    """The admin's settings for this instance, before thinny's own policy."""
    if inst.group and inst.group not in s.groups:
        raise CommandError(f"{inst.name} is in the group {inst.group}, but {group_file(inst.group)} is missing")
    group = s.groups.get(inst.group, {})
    override = s.overrides.get(inst.name)
    if not override:
        return group
    # A model written as a string sets just model.default, not the whole table.
    if "model" in override:
        override = override | {"model": model_table(override)}
        if "model" in group:
            group = group | {"model": model_table(group)}
    merged = render.merged(group, override)
    check_terminal(merged, inst.name)   # e.g. one file enables the worker and the other disables it
    return merged


def settings_for(s: Settings, inst: Instance) -> Settings:
    """Apply the mailbox and model lock after the admin's group and instance settings. WebUI reads only the
    instance's own config, where Hermes keeps nothing the policy pins, so never pin its model or lock it."""
    s = dataclasses.replace(s, hermes=hermes_settings(s, inst), email_gateway=bool(inst.mailbox))
    if inst.mailbox and s.terminal_backend == "local":   # himalaya and its account live in the container
        groups = s.hermes.get("agent", {}).get("environment_hint")
        hint = "\n\n".join(filter(None, [groups, render.mail_hint(inst.mailbox, HIMALAYA_BIN)]))
        s = dataclasses.replace(s, hermes=render.merged(s.hermes, {"agent": {"environment_hint": hint}}))
    if inst.frontend == "webui":
        model = {key: value for key, value in model_table(s.hermes).items() if key not in ("provider", "default")}
        hermes = {key: value for key, value in s.hermes.items() if key != "model"} | ({"model": model} if model else {})
        return dataclasses.replace(s, model_lock=False, hermes=hermes)
    if inst.lock:
        s = dataclasses.replace(s, model_lock=True, model_provider=inst.lock_provider, model=inst.lock[0],
                                allowed_models=tuple(inst.lock))
    elif inst.lock is not None:
        s = dataclasses.replace(s, model_lock=False)
    if s.model_provider == proxy.DEVICE:
        s = dataclasses.replace(s, model_provider=proxy.PROVIDER)
    if inst.proxy_key and proxy.eligible(s, inst):
        s = dataclasses.replace(s, hermes=render.merged(s.hermes, {"providers": {proxy.DEVICE: proxy.provider(s)}}))
    return s


def model_table(hermes: dict) -> dict:
    """The `model` table of Hermes settings, such as a group's: Hermes reads `model = "..."` as its default."""
    model = hermes.get("model", {})
    return model if isinstance(model, dict) else {"default": model}


def update_policy(s: Settings, inst: Instance) -> None:
    """The instance's policy as the settings and its own lock say; a change restarts its gateway. One that unlocks
    it leaves it on the model it was locked to (WebUI also on its group's), in its own config (unless it has one),
    for its users to change, and keeps on the plugins the lock turned on."""
    s = settings_for(s, inst)
    kept = host.POLICIES / inst.name / "starting-model.json"   # that model, until its own config has it
    if not host.policy_current(s, inst.name):
        if inst.state == "active":
            log(f"{inst.name}: its policy changes: its gateway restarts")
            mark_restart([inst.name])  # before the change, so a failure keeps the intent
            if not s.model_lock and (model := locked_model(inst.name, webui=inst.frontend == "webui")):
                write_file(kept, json.dumps(model))   # before the policy, its only record, changes
        # Before the policy pins them: Hermes drops pinned keys from an instance's config whenever it saves it,
        # writes a `model:` section left empty as invalid YAML (v0.23.1), and refuses to unset them once pinned.
        # Pending instances too: a resumed add would start its gateway under the policy.
        for key in pinned_keys(s):
            if inst.proxy_key and key.startswith(f"providers.{proxy.DEVICE}."):
                continue   # sync_provider removes only a complete entry of ours, not individual user settings
            hermes(inst.name, ["config", "unset", key], check=False)  # 1 when not set
    ensure_policy(s, inst)
    if inst.state == "active" and (inst.proxy_key or inst.frontend == "webui") and container_state(inst.name) == "RUNNING":
        if inst.proxy_key:
            proxy.sync_provider(s, inst)
        elif proxy.ENV in env_values(inst.name):   # disconnected while stopped
            proxy.guest(s, inst)
    if kept.exists() and s.model_lock:   # locked again before the handover: the lock pins all of it
        kept.unlink()
    elif kept.exists():   # also after a failure here: apply finishes it
        values = json.loads(kept.read_text(encoding="utf-8"))
        # The backend may change with the unlock, or before a failed handover finishes.
        if "plugins.enabled" in values and s.terminal_backend == "worker_ssh":
            values["plugins.enabled"] = json.dumps([*json.loads(values["plugins.enabled"]), "worker-ssh"])
        # A model of its own stays with its own provider and effort, but a provider pinned without a model is the one
        # it went with, unless it has one of its own too (WebUI's settings set both). Hermes shows a group's model
        # too, which leaves it the lock's provider and effort.
        if "model.default" not in pinned_keys(s) and own_config(inst.name, "model.default"):
            provider = "model.default" not in values and not own_config(inst.name, "model.provider")
            values = {key: value for key, value in values.items()
                      if key == "plugins.enabled" or key == "model.provider" and provider}
        set_config(s, inst.name, values)
        kept.unlink()


def own_config(name: str, key: str, *, profile: str | None = None) -> str:
    """The value of `key` in the instance's config, or its policy's when that pins it; "" when neither has it."""
    return hermes(name, ["config", "get", key], profile=profile, check=False).stdout.strip()


def locked_model(name: str, webui: bool = False) -> dict[str, str]:
    """The model the instance's policy locks it to, and the plugins the lock turns on but its guard (`webui`: or the
    model it pins as its group's), as set_config takes them ({}: none), read back from the lines render.to_yaml
    wrote. model.default last: until it is set, a repeat sets the others again."""
    path = host.POLICIES / name / "config.yaml"
    values, section = {}, ""
    decode = json.JSONDecoder().raw_decode
    for line in path.read_text(encoding="utf-8").splitlines() if path.is_file() else []:
        if line.startswith('"'):
            section, end = decode(line)
            values[section] = line[end + 1:]   # a table's values come on its own lines
        elif line.startswith('  "'):
            key, end = decode(line, 2)
            values[f"{section}.{key}"] = line[end + 1:]   # its value as JSON, if any
    plugins = json.loads(values.get("plugins.enabled", "[]"))
    if "model-guard" in plugins:   # the lock's own plugin
        keys = ("model.provider", "agent.reasoning_effort", "model.default")
        # The new policy decides whether the instance still needs the worker.
        kept = {"plugins.enabled": json.dumps([p for p in plugins if p not in ("model-guard", "worker-ssh")])}
    elif webui:   # its group's model
        keys, kept = ("model.provider", "model.default"), {}
        model = json.loads(values.get("model") or "null")
        if isinstance(model, str) and model:   # Hermes's plain `model: "..."`, not an empty table
            values["model.default"] = json.dumps(model)
    else:
        return {}
    return kept | {key: json.loads(values[key]) for key in keys if key in values}


def pinned_keys(s: Settings) -> list[str]:
    """The keys of the instance's own config its policy pins: the model lock's, and its group's (each a
    dotted key, as Hermes counts them)."""
    keys = list(starting_model(s)) if s.model_lock else []

    def walk(config: dict, prefix: str) -> None:
        for key, value in config.items():
            if isinstance(value, dict) and value:
                walk(value, f"{prefix}{key}.")
            else:
                keys.append(prefix + key)
    walk(s.hermes, "")
    return keys


def set_config(s: Settings, name: str, values: dict[str, str], *, profile: str | None = None) -> None:
    """These values in the instance's own config, but those its policy pins: Hermes refuses them."""
    pinned = pinned_keys(s)
    for key, value in values.items():
        if key not in pinned:
            hermes(name, ["config", "set", key, value], profile=profile)


def ensure_policy(s: Settings, inst: Instance) -> None:
    """The instance's own policy, read-only as Hermes's managed scope in its container."""
    host.write_policy(s, inst.name)
    ensure_device(inst.name, "policy", "disk", f"source={host.POLICIES / inst.name}", f"path={host.MANAGED}",
                  *READ_ONLY)


def ensure_device(name: str, device: str, kind: str, *props: str) -> None:
    """The container's own `device` with these "key=value" properties, added or updated (an imported
    container comes with its old server's)."""
    current = devices(name).get(device)
    if current is None:
        run(["incus", "config", "device", "add", name, device, kind, *props])
    elif changed := [p for p in props if current.get(p.partition("=")[0]) != p.partition("=")[2]]:
        run(["incus", "config", "device", "set", name, device, *changed])


def disk_use(name: str) -> tuple[int, int]:
    """Bytes the instance's disk uses (compressed) and its size: its pool's, as df in its container shows them."""
    space = json.loads(run(["incus", "query", f"/1.0/storage-pools/{pool_of(name)}/resources"]).stdout)["space"]
    return space["used"], space["total"]


def set_limits(name: str, cpu: int | None, memory_mb: int | None, disk_gb: int | None) -> None:
    """The instance's own CPU and memory limits instead of the profile's (config.toml's [container]), and a larger
    disk; None keeps the current one. A running container gets them at once."""
    grow = False
    if disk_gb:
        size = pool_sizes()[pool_of(name)] // 2**30
        if disk_gb < size:   # Incus cannot shrink a pool
            raise CommandError(f"{name} has {size} GiB of disk; a disk can grow but not shrink")
        grow = disk_gb > size
        if grow:
            check_room(name, disk_gb)
    config = ([f"limits.cpu={cpu}"] if cpu else []) + ([f"limits.memory={memory_mb}MiB"] if memory_mb else [])
    if config:
        run(["incus", "config", "set", name, *config])
    if grow:
        run(["incus", "storage", "set", pool_of(name), f"size={disk_gb}GiB"])


def ensure_container(s: Settings, inst: Instance, disk_gb: int | None = None) -> None:
    """The instance's container from the plain Debian image (or moved here) in its own pool, of `disk_gb` GiB (or
    config.toml's) when new, running, with its network, the read-only policy and the Webapp published on the host's
    loopback (each step repeatable)."""
    if container_state(inst.name) is None:
        if pool_of(inst.name) not in pool_sizes():   # an add that stopped after it keeps it
            create_pool(inst.name, disk_gb or s.container_disk_gb)
        run(["incus", "init", IMAGE, inst.name, "--profile", render.PROFILE, "--storage", pool_of(inst.name)],
            timeout=1800)
    elif "size" in devices(inst.name).get("root", {}):   # moved from a server with one pool, where it was a quota
        run(["incus", "config", "device", "unset", inst.name, "root", "size"])
    if inst.moved:
        proxy.remove_device(inst.name)   # before starting: its old gate port might serve something else here
    ensure_device(inst.name, "eth0", "nic", "nictype=routed", f"ipv4.address={inst.address}",
                  f"host_name=thinny-{inst.port}")
    ensure_policy(s, inst)
    ensure_device(inst.name, "webapp", "proxy", f"listen=tcp:127.0.0.1:{inst.port}",
                  f"connect=tcp:127.0.0.1:{inst.port}")
    ensure_trace(inst.name)
    trace.start_sign_ins(inst.name, dt.datetime.now(dt.UTC))   # not sign-ins from the old server or backup
    # Moves and restores (including a pending add) arrive with autostart off. Return to the profile's setting.
    if run(["incus", "config", "get", inst.name, "boot.autostart"]).stdout.strip():
        run(["incus", "config", "unset", inst.name, "boot.autostart"])
    if container_state(inst.name) != "RUNNING":
        run(["incus", "start", inst.name])
    if inst.moved and s.model_lock:
        # At once: its gateway starts under the lock with the container, and Hermes would leave the model it
        # had on its old server as invalid YAML (see apply). The lock refuses the unset, so without the
        # managed scope.
        for key in starting_model(s):
            as_user(inst.name, ["sh", "-c", 'd=$(mktemp -d) && HERMES_MANAGED_DIR="$d" hermes config unset "$1"; '
                                'rmdir "$d"', "sh", key], check=False)  # 1 when not set
    in_container(inst.name, ["systemctl", "is-system-running", "--wait"], check=False, timeout=300)
    in_container(inst.name, ["sh", "-c", "cat > /etc/systemd/network/eth0.network && systemctl restart systemd-networkd"],
                 input=render.network_file(inst.address))


def ensure_trace(name: str) -> None:
    """The instance's trace of admins' access (trace.py), read-only in its container. Not required: without
    its directory the container still starts, and an import of it still works."""
    path = trace.DIR / name
    path.mkdir(parents=True, exist_ok=True)
    path.chmod(0o755)   # for its account too, whatever the umask
    ensure_device(name, "trace", "disk", f"source={path}", f"path={trace.IN_CONTAINER}", *READ_ONLY, "required=false")


def ensure_system(inst: Instance, resume: str) -> None:
    ensure_packages(inst.name, resume, render.BASE_PACKAGES if inst.shared_pbx else render.PACKAGES)
    ensure_account(inst.name, docker=not inst.shared_pbx)


def ensure_packages(name: str, resume: str, packages: tuple[str, ...] = render.PACKAGES) -> None:
    """`resume`: the thinny command that goes on where this one stopped."""
    # Without a network apt does not fail, it retries for a very long time: find out first.
    for _ in range(3):
        if in_container(name, ["timeout", "10", "getent", "hosts", "deb.debian.org"], check=False).returncode == 0:
            break
        time.sleep(3)
    else:
        if host.ufw_lacks_forward():
            sudo = "sudo " if os.environ.get("SUDO_USER") else ""
            raise CommandError(f"ufw blocks the containers' traffic, so {name}'s container cannot reach the internet "
                               f"(see README, Prerequisites). Run: {sudo}{host.UFW_FORWARD}\n"
                               f"Then run {resume} again to resume.")
        raise CommandError(f"{name}'s container cannot reach the internet. Does your firewall's forward chain "
                           "let it through? See README, Prerequisites.")
    in_container(name, ["sh", "-c", 'export DEBIAN_FRONTEND=noninteractive && apt-get update -q --error-on=any && '
                        'apt-get install -y -q --no-install-recommends "$@" && apt-get clean',
                        "sh", *packages], timeout=3600)


def ensure_account(name: str, *, docker: bool) -> None:
    """The instance's account in its container: passwordless sudo, user manager kept running."""
    if in_container(name, ["id", "-u", name], check=False).returncode != 0:
        in_container(name, ["useradd", "--create-home", "--shell", "/bin/bash", "--uid", str(INSTANCE_UID),
                            "--groups", "sudo", name])
    # Docker's group means root in the container, which sudo gives them anyway. Added before their user
    # manager starts: it keeps the groups it started with.
    if docker:
        in_container(name, ["usermod", "--append", "--groups", "docker", name])
    in_container(name, ["sh", "-c", "cat > /etc/sudoers.d/thinny && chmod 440 /etc/sudoers.d/thinny"],
                 input=f"{name} ALL=(ALL) NOPASSWD:ALL\n")
    in_container(name, ["loginctl", "enable-linger", name])
    bus = f"/run/user/{INSTANCE_UID}/bus"
    for _ in range(60):
        if in_container(name, ["test", "-S", bus], check=False).returncode == 0:
            return
        time.sleep(1)
    raise CommandError(f"the user manager of {name} did not start")


def ensure_mail_client(inst: Instance) -> None:
    """For an instance with a mailbox: the pinned himalaya, which its agent uses through Hermes's himalaya skill, with
    the mailbox as an account named after its address. A user's own himalaya accounts stay."""
    if not inst.mailbox:
        return
    name = inst.name
    if not in_container(name, [HIMALAYA_BIN, "--version"], check=False).stdout.startswith(f"himalaya {HIMALAYA} "):
        arch = in_container(name, ["uname", "-m"]).stdout.strip()
        if arch not in HIMALAYA_SHA256:
            raise CommandError(f"{name}: himalaya has no release for {arch}")
        url = f"https://github.com/pimalaya/himalaya/releases/download/{HIMALAYA}/himalaya.{arch}-linux.tgz"
        in_container(name, ["sh", "-c", 'set -e; d=$(mktemp -d); curl -fsSL --max-time 300 -o "$d/h.tgz" "$1"; '
                            'echo "$2  $d/h.tgz" | sha256sum -c --quiet; tar -xzf "$d/h.tgz" -C "$d" himalaya; '
                            'install -m 755 "$d/himalaya" "$3"; rm -r "$d"', "sh", url, HIMALAYA_SHA256[arch],
                            HIMALAYA_BIN], timeout=600)
    path = f"/home/{name}/.config/himalaya/config.toml"
    config = read_user_file(name, path)
    env = env_values(name)
    account = render.himalaya_account(inst.mailbox, env.get("EMAIL_IMAP_HOST", ""), env.get("EMAIL_SMTP_HOST", ""),
                                      str(home(name) / ".env"), default=not config.strip())
    try:
        if inst.mailbox not in tomllib.loads(config).get("accounts", {}):
            tomllib.loads(config + account)   # fails e.g. after `accounts = {...}`
            as_user(name, ["mkdir", "-p", str(PurePosixPath(path).parent)])
            write_user_file(name, path, config + account)
    except tomllib.TOMLDecodeError as e:
        log(f"{name}: {path} gets no account for {inst.mailbox}, which its agent sends mail with: {e}")


def hide_update_offer(name: str) -> None:
    """The Webapp offers updates on git installs even when image-provenance.json blocks them.
    'unknown' makes its update check report can_apply: false without pointing users at another installer."""
    write_user_file(name, str(home(name) / "hermes-agent/.install_method"), "unknown\n")


def _configured_memory(name: str) -> str:
    return run(["incus", "config", "get", name, "limits.memory", "--expanded"]).stdout.strip()


def _boost_memory(name: str, mb: int) -> None:
    """Raise only the live limit. Incus keeps the override or inherited limit, also across restarts."""
    limit = CGROUPS / f"lxc.payload.{name}/memory.max"
    pending = MEMORY_PENDING / name
    try:
        live = limit.read_text().strip()
        floor = mb * 2**20
        if live == "max" or int(live) >= floor:
            return
        inode, configured = limit.stat().st_ino, _configured_memory(name)
        original, raised = live, [str(floor)]
        if pending.exists():   # a higher floor before the previous boost could be undone
            old_inode, normal, previous, old_config = json.loads(pending.read_text())
            if inode == old_inode and configured == old_config and live in previous:
                original = normal
                raised.append(live)   # a hard stop can leave either temporary limit in effect
        saved = [inode, original, raised, configured]
        write_file(pending, json.dumps(saved), 0o600)   # before the change, in case thinny is killed
        log(f"{name}: raising the memory limit to {mb} MiB while installing Hermes")
        limit.write_text(str(floor))
    except (OSError, ValueError) as e:
        raise CommandError(f"{name}: cannot set the memory limit for installing Hermes: {e}") from e


def restore_memory(name: str) -> None:
    """Retry after an interruption, but never undo a restart or a resize (even one to the temporary limit)."""
    pending = MEMORY_PENDING / name
    group = CGROUPS / f"lxc.payload.{name}"
    limit = group / "memory.max"
    if not pending.exists():
        return
    try:
        inode, original, raised, configured = json.loads(pending.read_text())
        if (limit.exists() and limit.stat().st_ino == inode and limit.read_text().strip() in raised
                and _configured_memory(name) == configured):
            # Lowering memory.max below current use can kill processes. Try to release file cache first.
            current = group / "memory.current"
            excess = int(current.read_text()) - int(original)
            if excess > 0:
                with contextlib.suppress(OSError):   # may reclaim only part of the request
                    (group / "memory.reclaim").write_text(str(excess))
                if int(current.read_text()) > int(original):
                    raise CommandError("the container still uses more than its normal limit")
            limit.write_text(original)
        pending.unlink()
    except (OSError, CommandError, ValueError) as e:
        log(f"{name}: cannot restore its memory limit: {e}; will retry at the next update")


def install_hermes(s: Settings, name: str, commit: str, enable: bool) -> None:
    """Hermes at exactly `commit` with the official installer (a first install or an update),
    the Webapp, the Claude Code CLI, the language pack and the built-in plugins. `enable` turns the
    plugins on in the instance's own list."""
    try:
        _boost_memory(name, s.container_update_memory_mb)
        _install_hermes(s, name, commit, enable)
    finally:
        restore_memory(name)


def _install_hermes(s: Settings, name: str, commit: str, enable: bool) -> None:
    with step(f"{name}: official installer"):
        write_user_file(name, "/tmp/hermes-install.sh", host.installer())
        as_user(name, ["bash", "/tmp/hermes-install.sh", "--channel", "stable", "--commit", commit,
                       "--non-interactive"], timeout=3600)
        hide_update_offer(name)   # the installer can replace the checkout
    with step(f"{name}: building the Webapp"):
        hermes(name, ["webapp", "--build-only"], timeout=3600)  # the installer does not build it
    with step(f"{name}: Claude Code"):
        as_user(name, ["bash", "-c", f"set -o pipefail; command -v claude >/dev/null || curl -fsSL {CLAUDE_INSTALLER} | bash"],
                timeout=900)
        as_user(name, ["claude", "--version"], timeout=60)
    # The phone plugin's Python packages, as an extra Hermes keeps through every rebuild of its
    # environment. A plugin's own packages follow the instance's own list of plugins that are on, from
    # which Hermes drops the plugins the model lock turns on whenever it saves its config.
    with step(f"{name}: phone plugin packages"):
        hermes(name, ["pm", "install", "--extra", "piper"], timeout=1800)
    plugins = ([(s.language_pack,)] if s.language_pack else []) + [args for _, args in render.DEFAULT_PLUGINS]
    with step(f"{name}: plugins"):
        for args in plugins:
            if "--ref" not in args:   # a catalog plugin: at the commit this release pins, not the live catalog's latest
                catalog = str(home(name) / "hermes-agent/plugin-catalog" / f"{args[0]}.yaml")
                pin = re.search(r"^sha: *([0-9a-f]{40}) *$", read_user_file(name, catalog), re.MULTILINE)
                if not pin:
                    raise CommandError(f"{name}: its Hermes pins no commit of {args[0]} in {catalog}")
                args = (*args, "--ref", pin[1])
            hermes(name, ["plugins", "install", *args, "--force", "--yes-deps", "--enable" if enable else "--no-enable"],
                   timeout=1800)
        ensure_mailthreads(s, name)
        hermes(name, ["pm", "gc"], check=False, timeout=600)
    with step(f"{name}: local Czech speech recognition"):
        install_tinyasr(name)


def ensure_mailthreads(s: Settings, name: str) -> None:
    """Install before switching hooks. A local unthread and its private index stay where they are."""
    plugins = home(name) / "plugins"
    args = render.MAILTHREADS_INSTALL
    metadata = json.loads(read_user_file(name, str(plugins / ".install-metadata.json")) or "{}")
    prior = metadata.get(render.MAILTHREADS, {})
    # Only same-source reinstalls preserve local files. Don't replace or opt into somebody else's code.
    ours = prior.get("source") == args[0]
    installed = bool(read_user_file(name, str(plugins / render.MAILTHREADS / "plugin.yaml")))
    local = installed and not ours
    if local:
        log(f"{name}: keeping its local {render.MAILTHREADS} instead of installing thinny's pin")
    elif not installed or not prior.get("pinned") or prior.get("revision") != args[-1]:
        hermes(name, ["plugins", "install", *args, *(["--force"] if ours else []), "--yes-deps", "--no-enable"],
               timeout=1800)
    if s.model_lock or "plugins.enabled" in pinned_keys(s):
        return   # the managed list replaces the instance's
    selection = json.loads(hermes(name, ["config", "get", "plugins", "--json"]).stdout)
    enabled, disabled = selection.get("enabled") or [], selection.get("disabled") or []
    if not isinstance(enabled, list) or not isinstance(disabled, list):
        raise CommandError(f"{name}: expected lists for plugins.enabled and plugins.disabled")
    if render.MAILTHREADS in disabled or "unthread" in disabled:
        return
    updated = [p for p in enabled if p != "unthread"]
    if render.MAILTHREADS not in updated:
        if local or not (s.email_gateway or "unthread" in enabled or env_values(name).get("EMAIL_ADDRESS")):
            return
        updated.append(render.MAILTHREADS)
    # One write, not a live `plugins enable` while the old adapter is still running. Restart follows.
    if updated != enabled:
        hermes(name, ["config", "set", "plugins.enabled", json.dumps(updated)])


def install_tinyasr(name: str) -> None:
    in_container(name, ["sh", "-c", (TINYASR_FILES / "install.sh").read_text(), "sh", TINYASR_DIR],
                 input=(TINYASR_FILES / "transcribe.mjs").read_text(), timeout=1800)
    # Effective settings include the managed policy. Hermes leaves provider unset for auto-detection.
    stt = json.loads(hermes(name, ["config", "get", "stt", "--json"]).stdout)
    if "tinyasr" not in (stt.get("providers") or {}):
        provider = {"type": "command", "command": f"/usr/bin/node {TINYASR_DIR}/transcribe.mjs {{input_path}}"}
        # The command registry is supported but not in `config set`'s schema.
        hermes(name, ["config", "set", "--force", "stt.providers.tinyasr", json.dumps(provider)])
    if not stt.get("provider") and stt.get("enabled", True) is True:
        hermes(name, ["config", "set", "stt.provider", "tinyasr"])


def install_webui(name: str, commit: str = "") -> None:
    """hermes-webui at exactly `commit`, by default at the release the instances that use it run (the first one
    to: the latest stable). A first install or an update, also back from where its own updater took it."""
    if not commit:
        _, commit = host.release(host.WEBUI_RELEASE_FILE) or host.first_release(host.WEBUI_REPO,
                                                                                 host.WEBUI_RELEASE_FILE)
    as_user(name, ["sh", "-c", 'git init -q "$1" && cd "$1" && git fetch -q --depth 1 "$2" "$3" && '
                   'git checkout -q --force FETCH_HEAD', "sh", str(webui_files(name)["checkout"]), WEBUI_GIT, commit],
            timeout=900)


def installed_commit(name: str, webui: bool = False) -> str:
    """The commit of the instance's Hermes (or WebUI), as its container reports it."""
    checkout = webui_files(name)["checkout"] if webui else home(name) / "hermes-agent"
    return as_user(name, ["git", "-C", str(checkout), "rev-parse", "HEAD"], check=False).stdout.strip()


def ensure_model_guard(name: str) -> None:
    """The server's model guard as a bundled plugin, read-only. Hidden from the checkout's git first:
    the installer stashes untracked files, which it cannot do with a read-only mount."""
    as_user(name, ["sh", "-c", 'grep -qx /plugins/model-guard/ "$1" || echo /plugins/model-guard/ >> "$1"', "sh",
                   str(home(name) / "hermes-agent/.git/info/exclude")])
    ensure_device(name, "model-guard", "disk", f"source={host.FILES / 'model-guard'}",
                  f"path={home(name) / 'hermes-agent/plugins/model-guard'}", *READ_ONLY)


def webapp_settings(name: str) -> dict[str, str]:
    """The instance's `webapp:` settings as text (`hermes config get webapp`)."""
    out = hermes(name, ["config", "get", "webapp"], timeout=600).stdout
    current = {}
    for line in out.splitlines():
        key, sep, value = line.partition(":")
        if sep and not line.startswith(" "):
            current[key.strip()] = value.strip().strip("'\"")
    current["enabled"] = current.get("enabled", "").lower()
    return current


def configure_webapp(s: Settings, inst: Instance) -> bool:
    """The instance's frontend: the Webapp's settings in its config, on, or off for WebUI on its port with
    WebUI's unit; True when something changed. WebUI starts in the server's look."""
    webui = inst.frontend == "webui"
    wanted = {"enabled": str(not webui).lower(), "host": "127.0.0.1", "port": str(inst.port), "public_url": inst.url}
    current = webapp_settings(inst.name)
    changes = {key: value for key, value in wanted.items() if current.get(key) != value}
    files = webui_files(inst.name)
    unit = render.webui_unit(inst.name, inst.port, inst.url.startswith("https://")) if webui else ""
    unit_changed = read_user_file(inst.name, str(files["unit"])) != unit
    if changes or unit_changed:
        mark_restart([inst.name])
    for key, value in changes.items():
        hermes(inst.name, ["config", "set", f"webapp.{key}", value])
    if unit_changed and webui:
        as_user(inst.name, ["mkdir", "-p", str(files["unit"].parent)])
        write_user_file(inst.name, str(files["unit"]), unit)
    elif unit_changed:   # back to the Webapp: WebUI leaves its port, and does not start with the container
        as_user(inst.name, ["systemctl", "--user", "disable", "--now", "hermes-webui"], timeout=RESTART_TIMEOUT)
        as_user(inst.name, ["rm", "-f", str(files["unit"])])
    if unit_changed:
        as_user(inst.name, ["systemctl", "--user", "daemon-reload"])
    if webui:
        as_user(inst.name, ["systemctl", "--user", "enable", "hermes-webui"])
        settings = files["state"] / "settings.json"
        if not read_user_file(inst.name, str(settings)):
            as_user(inst.name, ["mkdir", "-p", str(files["state"])])
            write_user_file(inst.name, str(settings), json.dumps(render.webui_settings(s), indent=1) + "\n")
    return bool(changes) or unit_changed


def _env_lines(name: str, profile: str = "default") -> list[str]:
    return read_user_file(name, str(home(name, profile) / ".env")).splitlines()


def env_values(name: str, *, profile: str = "default") -> dict[str, str]:
    """The instance's .env, the values set_env wrote unquoted, others as they are."""
    return _parse_env(_env_lines(name, profile))


def _parse_env(lines: list[str]) -> dict[str, str]:
    values = {}
    for key, _, value in (line.partition("=") for line in lines):
        try:
            values[key] = json.loads(value) if value.startswith('"') else value
        except ValueError:
            values[key] = value
    return values


def set_env(name: str, values: dict[str, str], *, remove: set[str] | None = None, expected: dict | None = None,
            profile: str = "default") -> None:
    """`values` in the instance's .env, in place of what it had for their keys."""
    lines = _env_lines(name, profile)
    if expected is not None and _parse_env(lines) != expected:
        raise CommandError(f"{name}: .env changed or unreadable; retry")
    replaced = values.keys() | (remove or set())
    lines = [line for line in lines if line.partition("=")[0] not in replaced]
    # Double-quoted with \ and " escaped: Hermes (python-dotenv) and the phone plugin's install script both read
    # a password with $, #, quotes or backslashes so. In single quotes, a closing backslash breaks dotenv.
    write_user_file(name, str(home(name, profile) / ".env"), "\n".join(
        lines + [f"{key}={json.dumps(value, ensure_ascii=False)}" for key, value in values.items()]) + "\n")


def ensure_sign_in(inst: Instance) -> str | None:
    """The sign-in of the instance's frontend; returns a new password, or None when it already has one. An
    instance from before WebUI has none for WebUI: its Webapp's is kept as a hash only."""
    has = any(line.startswith(AUTH_PREFIX + "USERNAME=") for line in _env_lines(inst.name)) and (
        inst.frontend == "webapp" or read_user_file(inst.name, str(webui_files(inst.name)["password"])))
    return None if has else reset_password(inst.name)


def reset_password(name: str, password: str | None = None) -> str:
    """A new password for both frontends (default: a random one): the Webapp's username and password in the
    instance's .env, and WebUI's. WebUI must not run: it would keep the sessions it signs everyone out of."""
    password = password or secrets.token_urlsafe(12)
    lines = [line for line in _env_lines(name) if not line.startswith(AUTH_PREFIX)] + [
        f"{AUTH_PREFIX}USERNAME={name}",
        f"{AUTH_PREFIX}PASSWORD_HASH='{password_hash(password)}'",  # quoted: '$' in the hash
        f"{AUTH_PREFIX}SECRET={secrets.token_urlsafe(32)}"]
    write_user_file(name, str(home(name) / ".env"), "\n".join(lines) + "\n")
    # In plain text: WebUI takes no hash from its environment. Its unit reads the file, the gateway does not.
    files = webui_files(name)
    as_user(name, ["mkdir", "-p", str(files["password"].parent)])
    # In double quotes with \ and " escaped: systemd then takes a typed one's quotes, $ and # as they are.
    quoted = password.replace("\\", "\\\\").replace('"', '\\"')
    write_user_file(name, str(files["password"]), f'HERMES_WEBUI_PASSWORD="{quoted}"\n')
    as_user(name, ["rm", "-f", str(files["state"] / ".sessions.json")])
    return password


def install_minimal(s: Settings, inst: Instance) -> None:
    """Install or upgrade Thinny Minimal independently of the Webapp's current look."""
    if s.minimal and inst.frontend == "webapp":
        script = (MINIMAL_FILES / "install.sh").read_text()
        try:
            as_user(inst.name, ["sh", "-c", script, "thinny-minimal", str(home(inst.name))],
                    input=(MINIMAL_FILES / "plugin.js").read_text(), timeout=30)
        except CommandError as e:   # a cosmetic plugin must not block other instances' updates
            log(f"{inst.name}: Thinny Minimal not installed: {e}")


WRITE_UI = r'''
import json, sys
from pathlib import Path
home = Path(sys.argv[1])
sys.path.insert(0, str(home / "hermes-agent"))
from hermes_cli.ui_preferences import store_path, write_preferences
path = store_path(home)
if not path.exists():   # a resumed add must not fill in a mode key the user deleted by choosing Advanced
    write_preferences(json.load(sys.stdin), seed=True, path=path)
'''


def write_ui(name: str, values: dict[str, str]) -> None:
    """Start a new Webapp's preferences through Hermes's own store."""
    hermes_python(name, WRITE_UI, input=json.dumps(values))


def hermes_python(name: str, script: str, **kw):
    return run(hermes_python_cmd(name, script), **kw)


def hermes_python_cmd(name: str, script: str) -> list[str]:
    """`script` run by the newest Python environment of the instance's Hermes, as its account, with its Hermes home as
    argv[1]."""
    return as_user_cmd(name, ["sh", "-c", 'py=$(ls -t "$2"/installs/*/environments/*/venv/bin/python3 | head -n 1) && '
                              'exec "$py" -I -c "$1" "$2"', "sh", script, str(home(name))])


# Hermes's default model for the provider on stdin (what its Telegram chats fall back on; its Webapp's need one set),
# or, as it has none for the Claude plugin, the plugin's first model.
DEFAULT_MODEL = r'''
import sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[1]) / "hermes-agent"))
from hermes_cli.models import get_default_model_for_provider
from providers import get_provider_profile
provider = sys.stdin.read()
profile = get_provider_profile(provider)
model = get_default_model_for_provider(provider)
print(model or (profile.fallback_models[0] if profile and profile.fallback_models else ""))
'''


def hermes_default_model(name: str, provider: str) -> str:
    res = hermes_python(name, DEFAULT_MODEL, input=provider, check=False, timeout=120)
    model = printable((res.stdout.splitlines() or [""])[-1].strip())   # after anything Hermes says on the way
    if res.returncode or not model:
        error = (res.stderr.strip().splitlines() or [f"exit {res.returncode}"])[-1]
        raise CommandError(f"{name}'s Hermes gave no default model for {provider} ({printable(error)}). "
                           f"Fix the cause, then run thinny instance add {name} again to resume.")
    return model


# The models the instance can use, by provider, as the Webapp's model picker offers them (hermes_cli/inventory.py):
# Hermes's cache or built-in lists, without asking the providers. Only signed-in providers: Hermes also lists the
# one in use after its sign-in is gone, and a provider run by another program (the Claude plugin's) whenever the
# program is there, so that program's own sign-in check decides, as in `hermes model`.
MODELS = r'''
import json, sys
from pathlib import Path
home = Path(sys.argv[1])
sys.path.insert(0, str(home / "hermes-agent"))
from hermes_cli.env_loader import load_hermes_dotenv
from hermes_cli.inventory import build_models_payload, load_picker_context
from providers import get_provider_profile


def signed_in(row):
    profile = get_provider_profile(row["slug"])
    status = profile.setup_status() if profile else None
    return row.get("authenticated") is not False and (status is None or status["logged_in"])


load_hermes_dotenv()   # its keys and settings in .env, as `hermes` starts
rows = build_models_payload(load_picker_context(), explicit_only=True, for_picker=True, non_blocking_catalogs=True,
                            probe_custom_providers=False)["providers"]
json.dump({row["slug"]: row["models"] for row in rows if signed_in(row)}, sys.stdout)
'''


def available_models(name: str) -> dict[str, list[str]]:
    """Provider -> the models the instance can use (MODELS), without control characters."""
    res = hermes_python(name, MODELS, check=False, timeout=120)
    try:
        models = json.loads(res.stdout) if res.returncode == 0 else None
    except ValueError:
        models = None
    if isinstance(models, dict) and all(isinstance(ids, list) and all(isinstance(m, str) for m in ids)
                                        for ids in models.values()):
        return {printable(provider): [printable(m) for m in ids] for provider, ids in models.items()}
    # It failed, or its users made Hermes say something else.
    error = (res.stderr.strip().splitlines() or [f"exit {res.returncode}"])[-1]
    raise CommandError(f"could not get the models {name} can use from Hermes ({printable(error)})")


# The query behind `hermes webapp --status`: the gateway checks for a missing or stale build even
# behind sign-in. Skip the CLI launcher, which can install dependencies after an interrupted update.
WEBAPP_STATUS = r'''
import sys
from pathlib import Path
home = Path(sys.argv[1])
sys.path.insert(0, str(home / "hermes-agent"))
from hermes_cli.webapp_launcher import _control

reply = _control(home, "webapp-status")
if reply.get("ok"):
    print(reply["result"]["state"])
'''


def webapp_problem(name: str) -> str:
    res = hermes_python(name, WEBAPP_STATUS, check=False, timeout=30)
    state = res.stdout.strip() if not res.returncode else ""
    if state == "serving":
        return ""
    if state == "unavailable":
        return "Webapp unavailable (check for a missing or stale build)"
    return "Hermes did not confirm the Webapp is serving"


def check_gateway(s: Settings, inst: Instance, timeout: float = 180) -> None:
    """Gateway active, frontend ready, model-guard enabled with the model lock; raise otherwise."""
    deadline = time.time() + timeout
    while True:
        active = gateway_active(inst.name)
        code = http_status(f"http://127.0.0.1:{inst.port}/")
        answers = active and code[0] in "23"
        problem = webapp_problem(inst.name) if answers and inst.frontend == "webapp" else ""
        if answers and not problem:
            break
        if time.time() > deadline:
            raise CommandError(f"{inst.name}: gateway {'active' if active else 'not active'}, Webapp HTTP {code}"
                               + (f", {problem}" if problem else ""))
        time.sleep(1)
    if not settings_for(s, inst).model_lock:
        return
    if plugin_states(inst.name).get("model-guard") != "enabled":
        raise CommandError(f"{inst.name}: model-guard is not enabled")


def plugin_states(name: str, *, profile: str | None = None) -> dict[str, str]:
    """The instance's plugins: name -> enabled, not enabled or disabled."""
    rows = json.loads(hermes(name, ["plugins", "list", "--json"], profile=profile).stdout)
    return {row["name"]: row["status"] for row in rows}


def start_or_restart_gateway(s: Settings, inst: Instance) -> None:
    _gateway_up(s, inst)
    _set_pending([n for n in _pending() if n != inst.name])


def _gateway_up(s: Settings, inst: Instance) -> bool:
    """Check this gateway without touching shared restart state. False only for a failed prompt refresh."""
    unit = home(inst.name).parent / ".config/systemd/user/hermes-gateway.service"
    if as_user(inst.name, ["test", "-e", str(unit)], check=False).returncode == 0:
        hermes(inst.name, ["gateway", "restart", "--yes"], timeout=RESTART_TIMEOUT)
    else:
        hermes(inst.name, ["gateway", "install"], timeout=600)
    if inst.frontend == "webui":   # after the gateway: also after a Hermes update, which WebUI needs
        as_user(inst.name, ["systemctl", "--user", "restart", "hermes-webui"], timeout=RESTART_TIMEOUT)
    check_gateway(s, inst)
    # Chats going on keep the prompt they started with: each rebuilds it once, on its next turn, with what changed
    # (e.g. the policy). Not worth a restart that counts as failed.
    try:
        hermes(inst.name, ["sessions", "refresh-prompts"], timeout=120)
    except CommandError as e:
        log(f"{inst.name}: chats going on keep their prompts: {e}")
        return False
    return True


def _pending() -> list[str]:
    return RESTART_PENDING.read_text().split() if RESTART_PENDING.exists() else []


def _set_pending(names: list[str]) -> None:
    if names:
        write_file(RESTART_PENDING, "".join(f"{n}\n" for n in names), 0o600)
    else:
        RESTART_PENDING.unlink(missing_ok=True)


def mark_restart(names: list[str]) -> None:
    """Remember gateways that must restart, before changing what they read: a failure on the
    way leaves them for the next restart_all (apply, update or restart)."""
    _set_pending(list(dict.fromkeys([*_pending(), *names])))


def restart_all(s: Settings, instances: list[Instance], reg: Registry) -> None:
    """Restart these gateways and every remembered one, one at a time (each waits for a
    running reply); stop at the first failure, leaving the rest remembered."""
    mark_restart([inst.name for inst in instances])
    for name in _pending():
        inst = reg.instances.get(name)
        if inst is None or inst.state != "active":
            _set_pending([n for n in _pending() if n != name])
            continue
        log(f"restarting {inst.name} (port {inst.port})")
        start_or_restart_gateway(s, inst)
        log(f"  ok {inst.name}")


# ---------- commands ----------

def add(s: Settings, reg: Registry, name: str, access: str | None, url: str = "", *, frontend: str | None = None,
        cpu: int | None = None, memory_mb: int | None = None, disk_gb: int | None = None,
        phone: dict[str, str] | None = None, group: str | None = None, just_imported: bool = False,
        shared_pbx: bool = False) -> None:
    """Add an instance, or finish one whose add stopped. `frontend`: None keeps the one it has (a new instance:
    the server's). `phone`: the settings of a phone line to connect. `group`: None keeps the one it has (a new
    instance: none). `just_imported`: it was moved here a moment ago, with the Hermes release this server runs."""
    access = access or s.access_default
    check_access(s, reg, name, access, url)
    check_name(reg, name)
    if name in reg.instances:
        inst = reg.get(name)
        log(f"resuming the unfinished setup of {name}")
    else:
        inst = reg.add(name, access, s.port_range)
        inst.frontend = s.frontend
    inst.shared_pbx = inst.shared_pbx or shared_pbx
    if inst.shared_pbx and phone:
        raise CommandError("a shared PBX client cannot have a local SIP line")
    inst.access, inst.url = access, url if access == "url" else ""
    inst.frontend = frontend or inst.frontend
    inst.group = inst.group if group is None else group
    unlocked_webui = s.model_lock and inst.frontend == "webui"   # starts on the server's lock's model, unlocked
    managed_model = model_table(hermes_settings(s, inst))   # before WebUI drops the pin
    reg.save()
    provider = s.model_provider if s.model_lock else managed_model.get("provider", s.model_provider)
    sharing = provider in (proxy.DEVICE, proxy.PROVIDER) and not inst.moved
    if sharing and not proxy.eligible(s, inst):
        raise CommandError(f"CLIProxyAPI needs enrollment: thinny cli-proxy-api connect {name}; "
                           f"then repeat thinny instance add {name}")
    if proxy.eligible(s, inst) or inst.proxy_key:
        available = proxy.apply(s, reg, adding=inst, require_models=sharing)
        if sharing:
            model = s.model if s.model_lock else managed_model.get("default") or s.model
            if not model and not s.model_lock and available:
                model = available[0]
            if not model or model not in available:
                raise CommandError(f"CLIProxyAPI does not offer {model or 'any models'}; sign in on the host first")
            s = dataclasses.replace(s, model_provider=proxy.PROVIDER, model=model)
    s = settings_for(s, inst)

    with step(f"{name}: container {inst.address}"):
        ensure_container(s, inst, disk_gb)
        set_limits(name, cpu, memory_mb, disk_gb)
    with step(f"{name}: system packages"):
        ensure_system(inst, f"thinny instance add {name}")
    tag, commit = host.release() or host.first_release()
    # A resumed add repeats it: it may have stopped halfway, or an update here changed the release. A moved
    # instance gets it like an update: only new built-ins are turned on.
    new_built_ins = inst.built_ins != render.BUILT_INS
    if not just_imported or new_built_ins:
        log(f"{name}: Hermes {tag}")
        install_hermes(s, name, commit, enable=not inst.moved or new_built_ins)
    else:
        hide_update_offer(name)   # the old server may not have done it
    if inst.frontend == "webui":   # a moved instance too: this server's release
        with step(f"{name}: WebUI"):
            install_webui(name)
    with step(f"{name}: settings"):
        ensure_model_guard(name)
        ensure_mail_client(inst)   # a moved instance's mailbox
        inst.url = url_for(s, inst)
        reg.save()
        configure_webapp(s, inst)
        if inst.proxy_key:
            try:
                proxy.sync_provider(s, inst)
            except CommandError:
                proxy.detach(s, reg, inst)
                raise
        if inst.proxy_key or inst.moved:
            proxy.guest(s, inst)
        if not inst.moved:  # a moved instance keeps its users' choices
            if not (s.model_lock or unlocked_webui or sharing):   # else the lock's: its group's, or its Hermes's default
                s = dataclasses.replace(s, model_provider=str(managed_model.get("provider", s.model_provider)))
                s = dataclasses.replace(s, model=str(managed_model["default"]) if managed_model.get("default")
                                        else hermes_default_model(name, s.model_provider))
            # Piper (the phone's voice) speaks slowly at its own speed; lower is faster. In the Webapp's
            # chats, the Claude plugin (0.4) uses Claude Code's login only from a directory its setting names.
            set_config(s, name, {"display.language": s.language, "tts.piper.length_scale": "0.65",
                                 f"plugins.entries.{CLAUDE_PROVIDER}.settings.claude_config_dir": f"/home/{name}/.claude",
                                 **starting_model(s)})
            if inst.frontend == "webapp":
                install_minimal(s, inst)
                write_ui(name, render.ui_preferences(s))
        password = ensure_sign_in(inst)
    if phone:
        with step(f"{name}: phone line"):
            registered = connect_phone(s, name, phone)
        if not registered:
            log(f"{name}: the phone line did not register with {phone['SIP_SERVER']}. Check the SIP user name and "
                "password, and that the server's firewall (and its provider's) lets UDP from it in (see README).")
    host.reconcile_access(s, reg)  # outside a step: it logs when it installs Caddy
    with step(f"{name}: gateway"):
        start_or_restart_gateway(s, inst)
    inst.state, inst.built_ins = "active", render.BUILT_INS
    reg.save()

    print(f"\n{name} is ready.\n  {FRONTEND_NAMES[inst.frontend] + ':':<9} {inst.url}")
    if inst.frontend == "webapp":   # WebUI asks for the password only
        print(f"  Username: {name}")
    print(f"  Password: {password}   (shown once; reset with: thinny instance reset-password {name})" if password
          else "  Password: unchanged (reset with: thinny instance reset-password " + name + ")")
    _print_access_hint(s, inst)
    if inst.remote_pbx:
        print(f"Remote phone proxy detached. Rotate the token on the PBX server, then: thinny pbx join {name} <fresh-export>")
    elif inst.shared_pbx:
        print(f"Connect the shared phone line with: thinny pbx connect {name}")
    if inst.moved and s.model_provider == proxy.PROVIDER:
        print(f"Check {name}'s CLIProxyAPI enrollment and host sign-ins: thinny cli-proxy-api status")
    elif inst.moved:
        print(f"Next: if {name} did not use {s.model_provider} before, sign it in: "
              f"thinny instance login {name}")
    else:
        if not sharing:
            print(f"Next: sign {name} in to {s.model_provider} before handing over: thinny instance login {name}")
        if unlocked_webui:
            print(f"{name} is not locked: WebUI can't keep a model lock. New chats start on {s.model}, but its users "
                  "can choose any model.")
        elif not s.model_lock and inst.frontend == "webui" and managed_model.get("default"):
            print(webui_model_note(name, s.model))
        elif not s.model_lock:
            if "model.default" in pinned_keys(s):
                print(f"{name} starts on {s.model}, set by {model_edit(s, inst)}")
            else:
                print(f"{name} starts on {s.model}. To pick another once it is signed in: "
                      f"thinny instance model {name} <model>")
        if secret("THINNY_TELEGRAM_MANAGER_TOKEN"):
            print(f"Then send its user a Telegram bot: thinny instance telegram {name}")
        if s.email_provider == "purelymail":
            print(f"Then give it a mailbox, {name}@{s.email_domain}: thinny instance email {name} "
                  "<its user's address>")
        elif s.email_provider == "custom":
            print(f"Then give it a mailbox you created: thinny instance email {name} --address <its address> "
                  "<its user's address>")


def check_phone_profile(name: str, profile: str) -> None:
    # Never bootstrap a typo, follow a link to the default profile, or install into its plugins directory.
    root = home(name, profile)
    check = '''
        test -d "$1" || exit 1
        if test -e "$1/.env"; then test -f "$1/.env" && test -r "$1/.env" || exit 1; fi
        for path in .env config.yaml pbx.crt plugins/hermes-3310 plugins/.install-metadata.json; do
            test "$(realpath -m "$1/$path")" = "$1/$path" || exit 1
        done
        for path in .env.tmp pbx.crt.tmp; do
            test ! -L "$1/$path" || exit 1
            if test -e "$1/$path"; then
                test -f "$1/$path" && test "$(stat -c '%h:%a' "$1/$path")" = 1:600 || exit 1
            fi
        done
    '''
    if as_user(name, ["sh", "-c", check, "sh", str(root)], check=False, timeout=30).returncode:
        raise CommandError(f"{name}: need an existing Hermes profile {profile} with its own .env and config")


def ensure_profile_phone(name: str, profile: str, *, first: bool) -> bool:
    plugins = home(name, profile) / "plugins"
    metadata = json.loads(read_user_file(name, str(plugins / ".install-metadata.json")) or "{}")
    prior = metadata.get("hermes-3310", {})
    installed = bool(read_user_file(name, str(plugins / "hermes-3310/plugin.yaml")))
    if installed and prior.get("source") != pbx.REPO:
        raise CommandError(f"{name}/{profile}: refusing to replace an unmanaged hermes-3310 plugin")
    refresh = not installed or not prior.get("pinned") or prior.get("revision") != pbx.PIN
    if refresh:
        hermes(name, ["plugins", "install", pbx.REPO, "--ref", pbx.PIN, *(["--force"] if installed else []),
                      "--yes-deps", "--enable" if first else "--no-enable"], profile=profile, timeout=300)
    if first or refresh:
        if plugin_states(name, profile=profile).get("hermes-3310") != "enabled":
            raise CommandError(f"{name}/{profile}: enable the hermes-3310 plugin first")
        ensure_phone_client(name, profile=profile)
    return refresh


def ensure_phone_client(name: str, *, remote: bool = False, profile: str = "default") -> None:
    """Hermes currently includes websockets in core. Check the actual environment after every rebuild."""
    client = home(name, profile) / "plugins/hermes-3310/pbx_client.py"
    if as_user(name, ["test", "-f", str(client)], check=False).returncode:
        raise CommandError(f"{name}: update the 3310 plugin first with thinny update --all")
    check = "import websockets; raise SystemExit(not 14 <= int(websockets.__version__.split('.')[0]) < 17)"
    if remote:
        git = ["git", "-C", str(client.parent)]
        head = as_user(name, [*git, "rev-parse", "HEAD"], check=False)
        if (head.returncode or head.stdout.strip() != pbx.PIN
                or as_user(name, [*git, "diff", "--quiet", "HEAD"], check=False).returncode):
            raise CommandError(f"{name}: need the clean pinned 3310 checkout; run thinny update --all")
        check = "from websockets.asyncio.client import connect; import numpy, onnxruntime; from piper import PiperVoice; " + check
    if hermes_python(name, check, check=False).returncode:
        raise CommandError(f"{name}: shared PBX needs voice packages and websockets>=14,<17 in Hermes; run thinny update --all")


def configure_voice(s: Settings, name: str, profile: str | None = None) -> None:
    config = {"platforms.phone.enabled": "true", "tts.provider": "piper", "tts.streaming.provider": "piper_stream"}
    # A full 45-second utterance can take longer locally than the phone's five-second default.
    timeout = "plugins.entries.hermes-3310.settings.stt_timeout"
    if own_config(name, "stt.provider", profile=profile) == "tinyasr" and not own_config(name, timeout, profile=profile):
        config[timeout] = "60"
    set_config(s, name, config | (PHONE_CZECH if s.language == "cs" else {}), profile=profile)


def connect_phone(s: Settings, name: str, phone: dict[str, str]) -> bool:
    """The phone line in the instance's .env and config, and its Asterisk, as hermes-3310's README sets them
    up; the gateway gets them when it restarts. True when the line registered with its SIP server."""
    set_env(name, phone)
    configure_voice(s, name)
    as_user(name, [str(home(name) / "plugins/hermes-3310/install-asterisk.sh")], timeout=1800)
    for _ in range(20):
        if "Registered" in as_user(name, ["docker", "exec", "hermes-3310-asterisk", "asterisk", "-rx",
                                          "pjsip show registrations"], check=False).stdout.split():
            return True
        time.sleep(3)
    return False


def check_access(s: Settings, reg: Registry, name: str, access: str, url: str) -> None:
    """Refuse an access method this server cannot give the instance."""
    if reg.pbx_ip:
        host.check_pbx_port(s, reg)
    if access not in ACCESS_METHODS:
        raise CommandError(f"access must be one of {', '.join(ACCESS_METHODS)}")
    if access == "url":
        check_url(reg, name, url)
    if access == "lan" and not s.lan_address:
        raise CommandError("set access.lan_address in config.toml first")
    if access == "tailscale" and host.tailscale_status() is None:
        raise CommandError("Tailscale is not running on this server")


def check_name(reg: Registry, name: str) -> None:
    """Refuse a name `add` cannot take. The name of an unfinished add passes: the add resumes."""
    if name in reg.remotes:
        raise CommandError(f"{name} already exists as a remote PBX gateway")
    inst = reg.instances.get(name)
    if inst is None:
        validate_name(name)
        check_free_name(name)
    elif inst.state == "active":
        raise CommandError(f"{name} already exists (use: thinny instance access {name} ...)")
    elif inst.state in ("disabled", "removed"):
        raise CommandError(f"{name} was {inst.state}; to reuse its name: thinny instance remove {name} --purge")


def check_free_name(name: str) -> None:
    """Refuse a name the host or Incus already uses."""
    if uid_of(name) is not None:  # Debian's system accounts, which the container has too
        raise CommandError(f"{name!r} is a system account name; choose another name")
    if container_state(name) is not None:
        raise CommandError(f"an Incus container {name!r} already exists; choose another name")
    if pool_of(name) in pool_sizes():
        raise CommandError(f"an Incus storage pool {pool_of(name)!r} already exists; choose another name")


def starting_model(s: Settings) -> dict[str, str]:
    """Where an instance starts, in its own config: its lock's model, or when added, Hermes's default."""
    return {"model.provider": s.model_provider, "model.default": s.model, "agent.reasoning_effort": s.reasoning_effort}


def check_url(reg: Registry, name: str, url: str) -> None:
    """A host no other instance uses: instances on one host would share the browser's origin, so one's
    users could act as another's signed-in users."""
    if not URL_RE.fullmatch(url):
        raise CommandError("url access needs an address with a host of its own and no path, like "
                           "https://alice.example.org/")
    for other in reg.current():
        if other.name != name and other.access == "url" and urlsplit(other.url).hostname == urlsplit(url).hostname:
            raise CommandError(f"{other.name} already uses {other.url}; a host has one instance")


def _print_access_hint(s: Settings, inst: Instance) -> None:
    if inst.access == "url" and s.tunnel_port:
        print(f"  Caddy serves it to your tunnel at http://127.0.0.1:{s.tunnel_port} (see README, Access).")
    elif inst.access == "url":
        print(f"  Point your proxy or tunnel at http://127.0.0.1:{inst.port} (see README, Access).")
    elif inst.access == "local":
        print(f"  Open with: ssh -L {inst.port}:127.0.0.1:{inst.port} <you>@<server>, then browse to {inst.url}")
    elif inst.access == "lan":
        print("  Office PCs should trust Caddy's certificate: "
              f"http://{render.host_for_url(s.lan_address)}/office-root.crt (see README).")


def change_access(s: Settings, reg: Registry, name: str, access: str, url: str = "") -> None:
    inst = _active(reg, name)
    check_access(s, reg, name, access, url)
    inst.access, inst.url = access, url if access == "url" else ""
    inst.url = url_for(s, inst)
    reg.save()
    configure_webapp(s, inst)
    host.reconcile_access(s, reg)
    start_or_restart_gateway(s, inst)
    print(f"{name}: {inst.url}")
    _print_access_hint(s, inst)


def change_frontend(s: Settings, reg: Registry, name: str, frontend: str) -> None:
    """Switch the instance to `frontend`. Either way it loses a lock of its own: WebUI cannot keep one (see
    settings_for), and back on the Webapp, it is under the server's lock, if any."""
    inst = _active(reg, name)
    before = settings_for(s, inst)
    if frontend == "webui":   # first: until the switch is saved, config apply keeps the Webapp
        install_webui(name)
    if "webui" in (inst.frontend, frontend):
        inst.lock, inst.lock_provider = None, ""
    inst.frontend = frontend
    if password := ensure_sign_in(inst):
        print(f"{name}: new password: {password}   (for both frontends; shown once)")
    reg.save()   # then config apply and a repeat finish the switch
    if inst.proxy_key:
        if not proxy.eligible(s, inst):
            proxy.detach(s, reg, inst)
        elif issue := proxy.PROVIDER_ISSUES.get(proxy.provider_state(s, inst)):
            log(f"{name}: CLIProxyAPI {issue}; disconnecting")
            proxy.detach(s, reg, inst)
    elif proxy.eligible(s, inst):
        proxy.apply(s, reg)
    update_policy(s, inst)   # unlocked, it keeps the lock's model as its own
    configure_webapp(s, inst)
    start_or_restart_gateway(s, inst)
    print(f"{name}: {FRONTEND_NAMES[frontend]} at {inst.url}")
    policy = settings_for(s, inst)
    if policy.model_lock:
        print(f"{name} is locked to {policy.model_provider}: {', '.join(policy.allowed_models)}")
    elif frontend == "webapp":
        print(f"{name} is not locked. To lock it: thinny instance lock {name}")
    elif before.model_lock:
        print(f"{name} is no longer locked: WebUI can't keep a model lock. New chats start on "
              f"{model_of(s, reg, name)[1]}, but its users can now choose any model.")
    elif model_table(before.hermes).get("default"):
        print(webui_model_note(name, model_of(s, reg, name)[1]))


def webui_model_note(name: str, model: str) -> str:
    return f"{name} starts on {model}. WebUI can't pin a model: its users can change it."


def model_edit(s: Settings, inst: Instance) -> str:
    if {"provider", "default"} & model_table(s.overrides.get(inst.name, {})).keys():
        return f"thinny config edit --instance {inst.name}"
    return f"thinny config edit --group {inst.group}"


def limits(reg: Registry, name: str, cpu: int | None, memory_mb: int | None, disk_gb: int | None) -> None:
    _active(reg, name)
    if not (cpu or memory_mb or disk_gb):
        raise CommandError("give --cpu, --memory-mb or --disk-gb")
    set_limits(name, cpu, memory_mb, disk_gb)


def provider_of(s: Settings, reg: Registry, name: str, timeout: float = 600) -> str:
    """The provider the instance uses: its lock's, or the one in its own config, printable, as its users set it."""
    s = settings_for(s, _active(reg, name))
    if s.model_lock:
        return s.model_provider
    return printable(hermes(name, ["config", "get", "model.provider"], check=False, timeout=timeout).stdout.strip()) \
        or s.model_provider


def model_of(s: Settings, reg: Registry, name: str) -> tuple[str, str]:
    """The provider and model the instance uses: its lock's, or those in its own config (model: "" without one),
    printable, as its users set its config."""
    policy = settings_for(s, _active(reg, name))
    if policy.model_lock:
        return policy.model_provider, policy.model
    provider = provider_of(s, reg, name)
    return provider, printable(hermes(name, ["config", "get", "model.default"], check=False).stdout.strip())


def lock(s: Settings, reg: Registry, name: str, models: list[str]) -> None:
    """Lock the instance to these models (or the one it uses) of the provider it uses, whatever the server's lock."""
    inst = _active(reg, name)
    if inst.frontend == "webui":
        raise CommandError(f"{name} uses WebUI, which can't keep a model lock. To lock it, switch it to the Webapp "
                           f"first: thinny instance frontend {name} webapp")
    provider, model = model_of(s, reg, name)
    if not (models or model):
        raise CommandError(f"{name} has no model of its own: name the models: thinny instance lock {name} <model> ...")
    if provider in (proxy.DEVICE, proxy.PROVIDER):
        provider = proxy.PROVIDER
        available = proxy.catalog(s, inst)
        if missing := [m for m in models or [model] if m not in available]:
            raise CommandError(f"CLIProxyAPI does not offer {', '.join(missing)}")
    inst.lock, inst.lock_provider = models or [model], provider
    reg.save()  # first: its config loses its model on the way, so a failure leaves the lock for apply to finish
    if inst.proxy_key and not proxy.eligible(s, inst):
        proxy.detach(s, reg, inst)
    update_policy(s, inst)
    restart_all(s, [], reg)
    print(f"{name} is locked to {provider}: {', '.join(inst.lock)}")


def unlock(s: Settings, reg: Registry, name: str) -> None:
    """Let the instance's users choose their models, whatever the server's lock. It starts with the model it was
    locked to (see update_policy)."""
    inst = _active(reg, name)
    inst.lock, inst.lock_provider = [], ""
    reg.save()  # first: a failure on the way leaves the unlock for apply to finish
    if proxy.eligible(s, inst) and not inst.proxy_key:
        proxy.apply(s, reg)
    update_policy(s, inst)
    restart_all(s, [], reg)
    print(f"{name} is unlocked: its users choose their models")


def default_model(s: Settings, reg: Registry, name: str, model: str | None = None, provider: str | None = None) -> None:
    """Show the model the instance's new chats start on and the models it can use, or make it `model` of `provider`
    (default: the one it uses), one Hermes offers it, in its own config. Its users can still choose others; with a
    lock, the lock decides. No restart: Hermes reads it for each new chat."""
    inst = _active(reg, name)
    policy = settings_for(s, inst)
    if policy.model_lock:
        if model:
            raise CommandError(f"{name} is locked, and its lock decides its default: "
                               f"thinny instance lock {name} {model} ...")
        print(f"{name}: new chats start on {policy.model} ({_provider_name(policy.model_provider)}); "
              f"its lock allows {', '.join(policy.allowed_models)}")
        return
    # Before either is set: Hermes would refuse the second after setting the first.
    if model and (pinned := [key for key in ("model.provider", "model.default") if key in pinned_keys(policy)]):
        raise CommandError(f"{name}'s policy decides its {' and '.join(pinned)}: {model_edit(s, inst)}")
    uses, default = model_of(s, reg, name)
    if uses == proxy.DEVICE:
        uses = proxy.PROVIDER
    selecting = (provider or uses) == proxy.PROVIDER
    available = {} if selecting and model else available_models(name)
    for key in (proxy.PROVIDER, proxy.DEVICE):
        available.pop(key, None)   # never trust a stale custom-provider cache for enrollment
    if selecting or not model and inst.proxy_key:
        try:
            offered = proxy.catalog(s, inst)
            if not offered:
                raise CommandError("CLIProxyAPI has no models; sign in on the proxy host")
            available[proxy.PROVIDER] = offered
        except CommandError as exc:
            if model:
                raise
            available[proxy.PROVIDER] = [str(exc)]
    if not model:
        print(f"{name}: new chats start on {default} ({_provider_name(uses)})" if default else
              f"{name}: no model is set for new chats; pick one: thinny instance model {name} <model>")
        providers = dict.fromkeys([*available, uses, *PROVIDER_NAMES])   # and thinny's, signed in or not
        width = max(len(_provider_name(p)) for p in providers)
        for p in providers:
            text = ", ".join(available[p]) if p in available else f"not signed in (thinny instance login {name})"
            print(textwrap.fill(f"{_provider_name(p):<{width}}  {text}", 100, subsequent_indent=" " * (width + 2),
                                break_long_words=False, break_on_hyphens=False))
        return
    provider = provider or uses
    if provider not in available:
        raise CommandError(f"{name} is not signed in to {_provider_name(provider)}: thinny instance login {name}")
    # Hermes lists Claude's long-context models with [1m], and takes them without it too, as thinny suggests them.
    if model not in available[provider] and (provider == proxy.PROVIDER or f"{model}[1m]" not in available[provider]):
        raise CommandError(f"{_provider_name(provider)} offers {name} no model {model}; "
                           f"it offers {', '.join(available[provider])}")
    if uses == proxy.PROVIDER and not selecting:
        proxy.clear_route(s, name)
    for key, value in (("model.provider", provider), ("model.default", model)):
        hermes(name, ["config", "set", key, value])
    print(f"{name}: new chats start on {model} ({_provider_name(provider)})")


def login(reg: Registry, name: str, provider: str) -> None:
    _active(reg, name)
    if provider in (proxy.DEVICE, proxy.PROVIDER):
        raise CommandError("CLIProxyAPI accounts sign in on the host, not in an instance")
    if provider == CLAUDE_PROVIDER:
        print(f"Signing {name} in to a Claude subscription. Give the link below to whoever uses {name}, then "
              "enter the code they get back.")
        cmd = ["claude", "auth", "login"]
    else:
        print(f"Signing {name} in to {provider}. Give the code below to whoever uses {name}; it expires "
              "in about 15 minutes.")
        cmd = ["hermes", "auth", "add", provider, "--no-browser"]
    if as_user_interactive(name, cmd):
        raise CommandError("the login did not finish")


def password(s: Settings, reg: Registry, name: str, ask: Callable[[str], str] | None = None) -> None:
    """A new password for the instance's frontend: a random one, or the one `ask` gets once it is known to be
    active."""
    inst = _active(reg, name)
    typed = ask(name) if ask else None
    if inst.frontend == "webui":
        mark_restart([name])   # first: a failure leaves it for the next restart
        as_user(name, ["systemctl", "--user", "stop", "hermes-webui"], timeout=RESTART_TIMEOUT)
    new = reset_password(name, typed)
    start_or_restart_gateway(s, inst)
    if typed:
        print(f"{name}: new {FRONTEND_NAMES[inst.frontend]} password set   (open browsers must sign in again)")
        return
    print(f"{name}: new {FRONTEND_NAMES[inst.frontend]} password: {new}   (shown once; open browsers must sign in "
          "again)")


def disable(s: Settings, reg: Registry, name: str) -> None:
    """Disable an instance: its container stops for good; its data stays in it."""
    inst = reg.get(name)
    if inst.state == "disabled":
        print(f"{name} is already disabled")
        return
    if inst.state == "removed":
        raise RegistryError(f"{name} is removed")
    if inst.pbx or inst.remote_pbx:
        try:
            pbx.disconnect(s, reg, name, disabling=True)
        except CommandError:
            log(f"{name}: shared line cleanup incomplete; retry thinny pbx disconnect {name}")
    if inst.proxy_key:
        proxy.detach(s, reg, inst)
    if container_state(name) is not None:
        stop(name)
    inst.state = "disabled"
    reg.save()
    host.reconcile_access(s, reg)
    print(f"{name} disabled: container stopped, Webapp and agent with it. Its data stays in the container {name}.")


def remove(s: Settings, reg: Registry, name: str, purge: bool = False, keep_mailbox: bool = False) -> None:
    """Once the admin types its name, delete a disabled or pending instance's container, with all its data, and its
    mailbox unless `keep_mailbox` (e.g. another server's after a move). Its registry entry stays, so its name, port
    and address are not reused, and so does its access trace. Purged, a removed one too leaves the registry,
    freeing them, and its access trace stays under another name."""
    inst = reg.get(name)
    if inst.state == "active":
        raise CommandError(f"{name} is active; disable it first: thinny instance disable {name}")
    if inst.state == "removed" and not purge:
        print(f"{name} is already removed")
        return
    if not sys.stdin.isatty():
        raise CommandError("no terminal to confirm on; nothing removed")
    if inst.state != "removed":
        print(f"This deletes {name}'s container, with all its data.")
    if inst.mailbox:
        print(f"Its mailbox {inst.mailbox} stays: thinny did not create it." if inst.own_mailbox else
              f"Its mailbox {inst.mailbox} stays in Purelymail." if keep_mailbox else
              f"This deletes its mailbox {inst.mailbox} too, with all its mail.")
    if purge:
        print(f"This frees {name}'s name and port for a new instance.")
    try:
        answer = input(f"Type its name ({name}) to remove it: ")
    except (EOFError, KeyboardInterrupt):
        print()
        answer = ""
    if answer.strip() != name:
        raise CommandError("nothing removed")

    if inst.proxy_key:
        proxy.detach(s, reg, inst)
    if inst.mailbox:   # first: when Purelymail fails, the instance stays as it is
        if not keep_mailbox and not inst.own_mailbox:
            purelymail.delete(inst.mailbox)
        inst.mailbox = ""
        reg.save()   # at once: a mailbox created at its address later is not thinny's to delete
    if container_state(name) is not None:
        run(["incus", "delete", "--force", name])
    delete_pool(name)
    if (host.POLICIES / name).exists():
        shutil.rmtree(host.POLICIES / name)
    kept = trace.DIR / name
    if purge:
        if kept.exists():   # a new instance of the name starts a trace of its own
            kept = kept.rename(trace.DIR / f"{name}.purged-{time.strftime('%Y-%m-%dT%H%M%S')}")
        if (trace.UNSENT / name).exists():   # not for the sheet of a new instance of the name
            shutil.rmtree(trace.UNSENT / name)
        instance_file(name).unlink(missing_ok=True)   # a new instance of this name must not inherit the policy
        del reg.instances[name]
    else:
        inst.state = "removed"
        inst.remote_pbx = {}
    host.reconcile_access(s, reg)   # a pending instance's Webapp may be published
    reg.save()   # last: a failure leaves a remove to run again
    print(f"{name} {'purged' if purge else 'removed'}. Its access trace stays in {kept}.")


def stop(name: str) -> None:
    """Stop the instance's container and keep it stopped."""
    run(["incus", "config", "set", name, "boot.autostart=false"])  # first: a reboot must not bring it back
    if container_state(name) == "RUNNING" and \
            run(["incus", "stop", name, "--timeout", "60"], check=False, timeout=120).returncode != 0:
        run(["incus", "stop", name, "--force"])  # its root may refuse to shut down
    if container_state(name) == "RUNNING":
        raise CommandError(f"{name}'s container is still running")


def set_group(s: Settings, reg: Registry, name: str, group: str) -> None:
    """Put the instance in the group ("": in none); its policy pins the group's Hermes settings."""
    inst = _active(reg, name)
    hermes_settings(s, dataclasses.replace(inst, group=group))   # check conflicts before saving the membership
    inst.group = group
    reg.save()  # first: a failure on the way leaves the change for apply to finish
    update_policy(s, inst)
    restart_all(s, [], reg)
    print(f"{name} is in the group {group}" if group else f"{name} is in no group")


def list_groups(s: Settings, reg: Registry) -> None:
    members: dict[str, list[str]] = {}
    for inst in reg.current():
        if inst.group:
            members.setdefault(inst.group, []).append(inst.name)
    rows = [("GROUP", "INSTANCES")]
    for group in sorted(s.groups.keys() | members.keys()):
        missing = "" if group in s.groups else "   (its file is missing)"
        rows.append((group, (", ".join(members.get(group, [])) or "-") + missing))
    width = max(len(group) for group, _ in rows)
    for group, names in rows:
        print(f"{group:<{width}}  {names}")


def list_instances(reg: Registry, group: str | None = None) -> None:
    """CPU is how many of its CPUs an instance kept busy over a second; each instance's gateway, disk use
    and phone line are read meanwhile. `group`: its members only. A column with nothing in it (only -) is left out."""
    shown = [inst for inst in sorted(reg.instances.values(), key=lambda inst: inst.port)
             if group is None or inst.group == group]

    def probe(inst: Instance) -> tuple[bool | None, tuple[int, int], str]:
        """Whether its gateway is active (None: a disabled or removed instance shows none), its disk use and size,
        and whether it has a phone line (as add or the Webapp sets one up)."""
        try:
            phone = "remote" if inst.remote_pbx else "shared" if inst.pbx else "-"
            if phone == "-" and env_values(inst.name).get("SIP_USER"):
                phone = "yes"
        except CommandError:   # its users' .env, too large or not text
            phone = "?"
        return (None if inst.state in ("disabled", "removed") else gateway_active(inst.name), disk_use(inst.name),
                phone)

    before = _containers()
    start = time.monotonic()
    with ThreadPoolExecutor() as pool:
        probes = {inst.name: pool.submit(probe, inst) for inst in shown if inst.name in before}
        time.sleep(1)
        containers = _containers()
        seconds = time.monotonic() - start
    rows = [("NAME", "STATE", "GROUP", "FRONTEND", "GATEWAY", "CPU", "RAM", "DISK", "MAIL", "PHONE", "URL")]
    for inst in shown:
        c = containers.get(inst.name)
        gateway = cpu = ram = disk = phone = "-"
        if c:
            # A container started during the second is read now.
            active, (used, size), phone = probes[inst.name].result() if inst.name in probes else probe(inst)
            if active is not None:
                gateway = "active" if active else "INACTIVE"
            state = c["state"]
            disk = _gib(used, size)
            if c["status"] == "Running":
                ram = _gib(_memory_used(inst.name, state["memory"]["usage"]), state["memory"]["total"])
                if before.get(inst.name, {}).get("status") == "Running":   # not started in between
                    used = state["cpu"]["usage"] - before[inst.name]["state"]["cpu"]["usage"]   # in ns
                    cpu = f"{used / 1e9 / seconds:.1f}/{c['expanded_config']['limits.cpu']}"
        rows.append((inst.name, inst.state, inst.group or "-", inst.frontend, gateway, cpu, ram, disk,
                     "yes" if inst.mailbox else "-", phone, inst.url.rstrip("/")))
    columns = [column for column in zip(*rows) if set(column[1:]) != {"-"}]
    widths = [max(map(len, column)) for column in columns]
    for r in zip(*columns):
        print("  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip())


# The turns of the instance's users (their messages, not those of the agent's subagents) and the tokens it used (input,
# output and cache writes; cache reads count least against a limit) in the last 5 hours and 7 days, from the chats in
# its Hermes home (argv[1]), as JSON. Hermes counts a chat's tokens, not a reply's: they are shared out by its replies.
# Compaction and branches copy messages, keeping their uid; a branch starts without tokens. A subagent's chat has its
# own source, or a mark when it has the gateway's.
ACTIVITY = r'''
import json, sqlite3, sys, time
from pathlib import Path
db, now = Path(sys.argv[1]) / "state.db", time.time()
recent = "m.session_id IN (SELECT session_id FROM messages WHERE timestamp >= :since)"   # through an index
turns = f"""SELECT COUNT(DISTINCT m.message_uid) FROM messages m JOIN sessions s ON s.id = m.session_id
    WHERE {recent} AND m.role = 'user' AND m.timestamp >= :since AND NOT m._compressed_summary
        AND s.source != 'subagent'
        AND json_extract(CASE WHEN json_valid(s.model_config) THEN s.model_config END, '$._delegate_from') IS NULL"""
tokens = f"""SELECT COALESCE(SUM(tokens * replies_since / replies), 0) FROM (
    SELECT s.input_tokens + s.output_tokens + s.cache_write_tokens AS tokens,
           COUNT(DISTINCT CASE WHEN m.role = 'assistant' AND m.timestamp >= :since THEN m.message_uid END)
               AS replies_since,
           COUNT(DISTINCT CASE WHEN m.role = 'assistant' THEN m.message_uid END) AS replies
    FROM sessions s JOIN messages m ON m.session_id = s.id WHERE {recent} GROUP BY s.id)"""
con = sqlite3.connect(db.as_uri() + "?mode=ro", uri=True) if db.exists() else None
print(json.dumps({window: [con.execute(query, {"since": since}).fetchone()[0] if con else 0 for query in (turns, tokens)]
                  for window, since in (("5h", now - 5 * 3600), ("week", now - 7 * 24 * 3600))}))
'''


def activity(name: str) -> dict[str, tuple[int, int]] | None:
    """The turns and tokens of the instance's users in the last 5 hours ("5h") and 7 days ("week"), as ACTIVITY
    counts them; None without an answer. Its users control what it says."""
    try:
        res = hermes_python(name, ACTIVITY, check=False, timeout=USAGE_TIMEOUT)
        doc = json.loads(res.stdout)
        counts = {window: (doc[window][0], doc[window][1]) for window in ("5h", "week")}
    except (CommandError, ValueError, TypeError, KeyError, IndexError, RecursionError):
        return None
    # Below 2**53, where a float (Prometheus's numbers) keeps every integer.
    if res.returncode or not all(type(n) is int and 0 <= n < 2**53 for pair in counts.values() for n in pair):
        return None
    return counts


def usage(s: Settings, reg: Registry, name: str | None = None) -> None:
    """How much of their subscription's limits the users of every active instance (or the named one) used, as
    Hermes asks the provider now, and their turns and tokens of the last 7 days. All at once: one after another, they
    would add up to minutes."""
    targets = [_active(reg, name)] if name else [inst for inst in reg.current() if inst.state == "active"]
    with ThreadPoolExecutor() as pool:
        rows = [("NAME", "PROVIDER", "ACCOUNT", "TURNS 7D", "TOKENS 7D", "5H", "WEEK"),
                *pool.map(lambda inst: _usage_row(s, reg, inst.name), targets)]
    # With its users' texts (a provider, an account, a reason): without control characters, for the admin's terminal.
    rows = [[printable(c) for c in r] for r in rows]
    # A row's last text sets no column's width: a note (not signed in, ?) spans 5H and WEEK.
    widths = [max(len(r[i]) for r in rows if len(r) > i + 1) for i in range(6)]
    for r in rows:
        print("  ".join(c.ljust(w) for c, w in zip(r, [*widths, 0])).rstrip())


def _usage_row(s: Settings, reg: Registry, name: str) -> tuple[str, ...]:
    shown = account = "?"
    week = (activity(name) or {}).get("week")
    used = (str(week[0]), _count(week[1])) if week else ("?", "?")
    try:
        provider = provider_of(s, reg, name, timeout=USAGE_TIMEOUT)
        shown, account = _provider_name(provider), _account(name, provider)
        res = hermes(name, ["usage", "--json", "--provider", provider], check=False, timeout=USAGE_TIMEOUT)
        if res.returncode:   # Hermes got nothing: without a credential, or the provider did not answer
            status = hermes(name, ["auth", "status", provider], check=False, timeout=USAGE_TIMEOUT).stdout
            return name, shown, account, *used, "not signed in" if ": logged out" in status else "?"
        doc = json.loads(res.stdout)
        if reason := doc["unavailable_reason"]:   # the Claude plugin's way of saying it got nothing
            return (name, shown, account, *used,
                    "not signed in" if reason.startswith("no Claude subscription login") else reason)
        windows = {w["label"]: w for w in doc["windows"]}
        return (name, shown, account, *used,
                _window(windows, FIVE_HOURS, "%H:%M"), _window(windows, WEEK, "%a %H:%M"))
    except (CommandError, ValueError, TypeError, KeyError, AttributeError, OverflowError,
            RecursionError):   # or what its users made Hermes say
        return name, shown, account, *used, "?"


def _count(n: int) -> str:
    """A count, short: 999, 12k, 3.6M."""
    return f"{n / 1e6:.1f}M" if n >= 999_500 else f"{n / 1e3:.0f}k" if n >= 1000 else str(n)


def _account(name: str, provider: str) -> str:
    """The email of the account the instance is signed in to the provider with; - when there is none, ? when it
    is unknown. Claude Code tells it; Hermes keeps ChatGPT's in its tokens, but does not show it. Hermes may hold
    several, and picks one per request: each of their emails."""
    try:
        if provider == CLAUDE_PROVIDER:
            status = as_user(name, ["claude", "auth", "status"], check=False, timeout=USAGE_TIMEOUT).stdout
            return str(json.loads(status).get("email") or "-")
        if provider == "openai-codex":
            auth = json.loads(read_user_file(name, str(home(name) / "auth.json")) or "{}")
            emails = []
            for credential in auth.get("credential_pool", {}).get(provider, []):
                payload = credential["access_token"].split(".")[1]   # of a JWT
                claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
                emails.append(str(claims["https://api.openai.com/profile"]["email"]))
            return ", ".join(dict.fromkeys(emails)) or "-"
        return "-"
    except (CommandError, ValueError, TypeError, KeyError, IndexError, AttributeError,
            RecursionError):   # or what its users wrote
        return "?"


def _window(windows: dict[str, dict], labels: tuple[str, ...], form: str) -> str:
    """The share of a limit used, and when it resets in the server's time (`form`), as `37% → 21:00`."""
    window = next((windows[label] for label in labels if label in windows), None)
    if not window or window["used_percent"] is None:
        return "-"
    reset = window["resets_at"] and dt.datetime.fromisoformat(window["resets_at"]).astimezone()
    return f"{window['used_percent']:.0f}%" + (f" → {reset:{form}}" if reset else "")


def _provider_name(provider: str) -> str:
    return PROVIDER_NAMES.get(provider, provider)


def _containers() -> dict[str, dict]:
    """Every container as Incus describes it, with its state: name -> container."""
    return {c["name"]: c for c in json.loads(run(["incus", "list", "--format", "json"]).stdout)}


def _memory_used(name: str, usage: int) -> int:
    """Bytes the container uses without its file cache, which the kernel frees when it needs the memory. Incus's
    `usage` counts the cache, so an idle instance looked near its limit; it is the answer without the cgroup."""
    cgroup = CGROUPS / f"lxc.payload.{name}"
    try:
        stat = dict(line.split() for line in (cgroup / "memory.stat").read_text().splitlines())
        return int((cgroup / "memory.current").read_text()) - int(stat["active_file"]) - int(stat["inactive_file"])
    except OSError:
        return usage


def _gib(used: int, total: int) -> str:
    """Used and total GiB, as `0.7/4G`."""
    total_gib = f"{total / 2**30:.1f}".removesuffix(".0")
    return f"{used / 2**30:.1f}/{total_gib}G"


def _active(reg: Registry, name: str) -> Instance:
    inst = reg.get(name)
    if inst.state != "active":
        raise RegistryError(f"{name} is {inst.state}")
    return inst
