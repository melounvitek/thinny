"""Server settings from /etc/thinny/config.toml, and tokens from /etc/thinny/secrets.env."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import tomllib
from collections.abc import Iterable
from dataclasses import dataclass, field, fields, replace
from pathlib import Path

CONFIG_TOML = Path("/etc/thinny/config.toml")
# Tokens, which config.toml never holds, so that it is safe to show. Only root reads this file.
SECRETS_ENV = CONFIG_TOML.parent / "secrets.env"
SECRETS = ("THINNY_TELEGRAM_MANAGER_TOKEN", "THINNY_PURELYMAIL_API_TOKEN", "THINNY_BACKUP_PASSPHRASE",
           "THINNY_PBX_SIP_USER", "THINNY_PBX_SIP_PASSWORD", "THINNY_PBX_CALLER_ID",
           "THINNY_CLI_PROXY_API_KEY")
ACCESS_METHODS = ("lan", "tailscale", "url", "local")
FRONTENDS = ("webapp", "webui")   # Hermes's built-in Webapp, or hermes-webui
DASHBOARD_ACCESS = ("lan", "tailscale", "local")
# On 127.0.0.1 while the dashboard is on: Incus's metrics, Prometheus, its node exporter.
MONITORING_PORTS = (8444, 9090, 9100)
HOST_RE = re.compile(r"([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,63}")


class SettingsError(Exception):
    pass


@dataclass(frozen=True)
class Settings:
    model: str = ""
    allowed_models: tuple[str, ...] = ()
    model_lock: bool = False
    model_provider: str = "openai-codex"
    reasoning_effort: str = "high"
    approvals: str = "off"
    language: str = "en"
    language_pack: str = ""
    model_guard_message: str = "Model {model} is not allowed on this server. Allowed: {allowed}."
    auto_update: bool = True
    parallel_updates: bool = False
    update_time: str = "03:00"
    min_release_age_hours: float = 48
    container_cpu: int = 2
    container_memory_mb: int = 4096
    container_update_memory_mb: int = 6144
    container_disk_gb: int = 30
    port_range: tuple[int, int] = (9120, 9199)
    frontend: str = "webapp"
    theme: str = "light"
    text_scale: int = 125
    interface: str = "simple"
    redesign: bool = True
    minimal: bool = True
    tips: bool = False
    tours: bool = False
    known_models: tuple[str, ...] = ()
    access_default: str = "lan"
    lan_address: str = ""
    tunnel_port: int = 0
    network_interface: str = "eth0"
    blocked_networks: tuple[str, ...] = ()
    email_provider: str = ""   # "": no mailboxes | custom: the admin's own, anywhere | purelymail: thinny's
    email_domain: str = ""
    email_imap_host: str = ""
    email_smtp_host: str = ""
    email_authserv_id: str = ""
    proxy_access: str = "off"
    proxy_ui: str = "local"
    proxy_port: int = 8317
    proxy_url: str = ""
    dashboard_enabled: bool = False
    dashboard_access: str = "local"
    dashboard_port: int = 9200
    dashboard_retention_days: int = 30
    dashboard_subscription_usage: bool = False
    backup_target: str = ""
    backup_incremental: bool = False
    groups: dict[str, dict] = field(default_factory=dict)   # name -> the Hermes settings its members' policies pin
    overrides: dict[str, dict] = field(default_factory=dict)   # instance name -> settings over its group's
    hermes: dict = field(default_factory=dict)   # one instance's effective settings (instances.settings_for)
    email_gateway: bool = False   # this instance has a mailbox

    @property
    def terminal_backend(self) -> str:
        return self.hermes.get("terminal", {}).get("backend", "local")


# (section, key) in config.toml -> Settings field
KEYS = {
    ("hermes", "auto_update"): "auto_update",
    ("hermes", "parallel_updates"): "parallel_updates",
    ("hermes", "update_time"): "update_time",
    ("hermes", "min_release_age_hours"): "min_release_age_hours",
    ("policy", "model_provider"): "model_provider",
    ("policy", "model"): "model",
    ("policy", "allowed_models"): "allowed_models",
    ("policy", "model_lock"): "model_lock",
    ("policy", "reasoning_effort"): "reasoning_effort",
    ("policy", "approvals"): "approvals",
    ("policy", "language"): "language",
    ("policy", "language_pack"): "language_pack",
    ("policy", "model_guard_message"): "model_guard_message",
    ("container", "cpu"): "container_cpu",
    ("container", "memory_mb"): "container_memory_mb",
    ("container", "update_memory_mb"): "container_update_memory_mb",
    ("container", "disk_gb"): "container_disk_gb",
    ("webapp", "port_range"): "port_range",
    ("webapp", "frontend"): "frontend",
    ("webapp", "theme"): "theme",
    ("webapp", "text_scale"): "text_scale",
    ("webapp", "interface"): "interface",
    ("webapp", "redesign"): "redesign",
    ("webapp", "minimal"): "minimal",
    ("webapp", "tips"): "tips",
    ("webapp", "tours"): "tours",
    ("webapp", "known_models"): "known_models",
    ("access", "default"): "access_default",
    ("access", "lan_address"): "lan_address",
    ("access", "tunnel_port"): "tunnel_port",
    ("network", "interface"): "network_interface",
    ("network", "blocked_networks"): "blocked_networks",
    ("email", "provider"): "email_provider",
    ("email", "domain"): "email_domain",
    ("email", "imap_host"): "email_imap_host",
    ("email", "smtp_host"): "email_smtp_host",
    ("email", "authserv_id"): "email_authserv_id",
    ("cli_proxy_api", "access"): "proxy_access",
    ("cli_proxy_api", "web_ui"): "proxy_ui",
    ("cli_proxy_api", "port"): "proxy_port",
    ("cli_proxy_api", "url"): "proxy_url",
    ("dashboard", "enabled"): "dashboard_enabled",
    ("dashboard", "access"): "dashboard_access",
    ("dashboard", "port"): "dashboard_port",
    ("dashboard", "retention_days"): "dashboard_retention_days",
    ("dashboard", "subscription_usage"): "dashboard_subscription_usage",
    ("backup", "target"): "backup_target",
    ("backup", "incremental"): "backup_incremental",
}


def load(path: Path = CONFIG_TOML) -> Settings:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as e:
        raise SettingsError(f"cannot read {path}: {e.strerror}") from e
    return replace(parse(text, source=str(path)), groups=read_policies(path.parent.glob("groups/*.toml")),
                   overrides=read_policies(path.parent.glob("instances/*.toml")))


def read_policies(paths: Iterable[Path]) -> dict[str, dict]:
    return {path.stem: parse_group(path.read_text(encoding="utf-8"), str(path)) for path in sorted(paths)}


def group_file(name: str) -> Path:
    return CONFIG_TOML.parent / "groups" / f"{name}.toml"


def instance_file(name: str) -> Path:
    return CONFIG_TOML.parent / "instances" / f"{name}.toml"


def parse_group(text: str, source: str) -> dict:
    """A group's or one instance's Hermes settings: keys of Hermes's config.yaml, in TOML."""
    try:
        config = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise SettingsError(f"{source}: {e}") from e
    try:
        json.dumps(config, allow_nan=False)   # as the policy writes them
    except (TypeError, ValueError):
        raise SettingsError(f"{source}: Hermes's settings take strings, numbers, booleans, lists and tables: "
                            "no dates, nan or inf") from None
    if "webapp" in config:
        raise SettingsError(f"{source}: webapp is thinny's: it gives each instance its address and port")
    desktop = config.get("bot_desktop", {})
    if not isinstance(desktop, dict) or desktop.get("placement", "terminal") not in ("terminal", "gateway", "auto"):
        raise SettingsError(f"{source}: bot_desktop.placement must be terminal, gateway or auto")
    check_terminal(config, source)
    return config


def check_terminal(config: dict, source: str) -> None:
    # Written to the managed .env too: accept only the two literal backend names.
    terminal = config.get("terminal", {})
    if not isinstance(terminal, dict) or terminal.get("backend", "local") not in ("local", "worker_ssh"):
        raise SettingsError(f"{source}: terminal.backend must be local or worker_ssh")
    if terminal.get("backend") == "worker_ssh":
        plugins = config.get("plugins", {})
        if not isinstance(plugins, dict):
            raise SettingsError(f"{source}: plugins must be a table")
        # Without a managed list, Hermes can enable the worker alongside the instance's own plugins.
        enabled = plugins.get("enabled")
        if enabled is not None and (not isinstance(enabled, list) or "worker-ssh" not in enabled
                                    or not all(isinstance(p, str) for p in enabled)):
            raise SettingsError(f"{source}: a pinned plugins.enabled list must include worker-ssh")
        disabled = plugins.get("disabled", [])
        if not isinstance(disabled, list) or "worker-ssh" in disabled:
            raise SettingsError(f"{source}: plugins.disabled must be a list without worker-ssh")
        if plugins.get("isolation", "in_process") != "in_process":
            raise SettingsError(f"{source}: worker_ssh needs plugins.isolation = \"in_process\"")


def _caller_id(value: str, source: str) -> str:
    if not re.fullmatch(r"[0-9]{2,17}", value):
        raise SettingsError(f"{source}: THINNY_PBX_CALLER_ID must be 2–17 ASCII digits")
    return value


def secret(name: str) -> str:
    """A token from the environment, for one run, or else from secrets.env; "" without one."""
    if name in os.environ:   # checked alike: a malformed token would show in the error of a URL or header
        source = f"{name} in the environment"
        if name == "THINNY_PBX_CALLER_ID":
            return _caller_id(os.environ[name], source)
        return parse_secrets(f"{name}={os.environ[name]}", source)[name]
    try:
        text = SECRETS_ENV.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""
    return parse_secrets(text, str(SECRETS_ENV)).get(name, "")


def parse_secrets(text: str, source: str) -> dict[str, str]:
    """The tokens in secrets.env's NAME=value lines, besides comments and blank lines. Its errors never show what
    it holds."""
    tokens = {}
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        name, equals, value = line.partition("=")
        if not equals:
            raise SettingsError(f"{source}: line {number} is not NAME=value")
        name = name.strip()
        if name not in SECRETS:
            raise SettingsError(f"{source}: line {number} is not one of thinny's tokens: {', '.join(SECRETS)}")
        value = value.strip()
        if name == "THINNY_PBX_CALLER_ID":
            if name in tokens:
                raise SettingsError(f"{source}: set THINNY_PBX_CALLER_ID only once")
            value = _caller_id(value, source)
        tokens[name] = value
    telegram = tokens.get("THINNY_TELEGRAM_MANAGER_TOKEN")
    if telegram and not re.fullmatch(r"\d+:[\w-]+", telegram):
        raise SettingsError(f"{source}: THINNY_TELEGRAM_MANAGER_TOKEN must be the manager bot's token from @BotFather, "
                            "like 123456:ABC-xyz")
    return tokens


def parse(text: str, source: str = "config.toml") -> Settings:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise SettingsError(f"{source}: {e}") from e

    values = {}
    for section, table in data.items():
        if not isinstance(table, dict):
            raise SettingsError(f"{source}: [{section}] must be a section")
        for key, value in table.items():
            name = KEYS.get((section, key))
            if name is None:
                raise SettingsError(f"{source}: unknown setting {section}.{key}")
            values[name] = value
    if "provider" not in data.get("email", {}) and values.get("email_domain"):   # from before custom mailboxes
        values["email_provider"] = "purelymail"

    types = {f.name: f.type for f in fields(Settings)}
    for name, value in values.items():
        values[name] = _convert(name, types[name], value, source)
    if values.get("proxy_url"):
        values.setdefault("proxy_ui", "off")
    settings = Settings(**values)
    _validate(settings, source)
    return settings


def fill(template: str, values: dict[tuple[str, str], object]) -> str:
    """config.toml text: `template` with `values` ((section, key) -> value) set, its comments kept (in their
    column when the value fits)."""
    lines, section = [], ""
    for line in template.splitlines():
        if m := re.match(r"\[(\w+)\]", line):
            section = m[1]
        elif (m := re.match(r"(\w+) = .*?(?:\s+(#.*))?$", line)) and (section, m[1]) in values:
            new = f"{m[1]} = {json.dumps(values[section, m[1]])}"  # JSON strings, numbers and booleans are TOML
            line = f"{new:<{m.start(2) - 1}} {m[2]}" if m[2] else new
        lines.append(line)
    return "\n".join(lines) + "\n"


def _convert(name, type_name, value, source):
    if type_name.startswith("tuple"):
        item_type = "int" if type_name == "tuple[int, int]" else "str"
        if not isinstance(value, list) or not all(_is(item, item_type) for item in value):
            raise SettingsError(f"{source}: {name} must be a list of {item_type}")
        return tuple(value)
    if not _is(value, type_name):
        raise SettingsError(f"{source}: {name} must be {type_name}, not {value!r}")
    return value


def _is(value, type_name):
    if isinstance(value, bool):
        return type_name == "bool"
    expected = {"bool": bool, "str": str, "int": int, "float": (int, float)}[type_name]
    return isinstance(value, expected)


def _validate(s: Settings, source: str) -> None:
    def fail(message):
        raise SettingsError(f"{source}: {message}")

    for model in s.allowed_models:
        if not model or "<" in model:
            fail("set policy.allowed_models to real model ids")
    if s.model_lock and s.model not in s.allowed_models:   # so it is required
        fail("with policy.model_lock, set policy.model to one of policy.allowed_models")
    if s.approvals not in ("off", "smart", "manual"):
        fail("policy.approvals must be off, smart or manual")
    if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", s.update_time):
        fail("hermes.update_time must be HH:MM")
    if len(s.port_range) != 2 or not 1024 <= s.port_range[0] < s.port_range[1] <= 65535:
        fail("webapp.port_range must be [low, high] between 1024 and 65535")
    for name, value in (("cpu", s.container_cpu), ("memory_mb", s.container_memory_mb),
                        ("update_memory_mb", s.container_update_memory_mb), ("disk_gb", s.container_disk_gb)):
        if value < 1:
            fail(f"container.{name} must be at least 1")
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,15}", s.network_interface):
        fail("network.interface must be an interface name, e.g. eth0")
    if s.frontend not in FRONTENDS:
        fail("webapp.frontend must be webapp or webui")
    if s.theme not in ("light", "dark"):
        fail("webapp.theme must be light or dark")
    if s.access_default not in ACCESS_METHODS:
        fail(f"access.default must be one of {', '.join(ACCESS_METHODS)}")
    if s.lan_address:
        try:
            ipaddress.ip_address(s.lan_address)
        except ValueError:
            fail("access.lan_address must be an IP address")
    elif s.access_default == "lan":
        fail("access.lan_address is required when access.default is lan")
    if s.tunnel_port and not (1024 <= s.tunnel_port <= 65535) or s.port_range[0] <= s.tunnel_port <= s.port_range[1]:
        fail("access.tunnel_port must be 0 (off) or a port between 1024 and 65535 outside webapp.port_range")
    for network in s.blocked_networks:
        try:
            ipaddress.ip_network(network)
        except ValueError:
            fail(f"network.blocked_networks: {network!r} is not a network")
    if s.email_domain and not HOST_RE.fullmatch(s.email_domain):
        fail("email.domain must be a domain in lowercase, like example.org")
    if s.email_provider not in ("", "custom", "purelymail"):
        fail('email.provider must be custom, purelymail or "" (off)')
    if s.email_provider == "purelymail" and not s.email_domain:
        fail("email.domain is required with purelymail")
    if s.email_provider == "custom":
        if not (s.email_imap_host and s.email_smtp_host and s.email_authserv_id):
            fail("email.imap_host, email.smtp_host and email.authserv_id are required with custom")
        for key, value in (("imap_host", s.email_imap_host), ("smtp_host", s.email_smtp_host)):
            if not HOST_RE.fullmatch(value):
                fail(f"email.{key} must be a host name in lowercase, like mail.example.org")
    if s.dashboard_access not in DASHBOARD_ACCESS:
        fail(f"dashboard.access must be one of {', '.join(DASHBOARD_ACCESS)}")
    if s.dashboard_retention_days < 1:
        fail("dashboard.retention_days must be at least 1")
    # Plain characters only: the path goes into the backup machine's authorized_keys and crontab.
    if s.backup_target and not re.fullmatch(r"[a-z_][a-z0-9_.-]*@[A-Za-z0-9.-]+:[A-Za-z0-9_./-]+", s.backup_target):
        fail("backup.target must be user@host:path, e.g. you@nas:thinny-backups (a relative path is in that "
             "account's home)")
    if s.proxy_access not in ("off", "opt-in", "all") or s.proxy_ui not in ("off", *DASHBOARD_ACCESS):
        fail("cli_proxy_api.access must be off, opt-in or all; web_ui must be off, local, lan or tailscale")
    if s.proxy_url:
        origin = re.fullmatch(r"https://(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.){2}ts\.net(?::([1-9][0-9]{0,4}))?", s.proxy_url)
        if not origin or int(origin[1] or 443) > 65535 or s.proxy_ui != "off":
            fail('cli_proxy_api.url needs https://machine.tailnet.ts.net[:port] and web_ui = "off"')
    if s.proxy_access != "off":
        reserved = {s.tunnel_port, 2019}
        if s.dashboard_enabled:
            reserved.update((s.dashboard_port, *MONITORING_PORTS))
        for port in (s.proxy_port, s.proxy_port + 1):
            if not 1024 <= port <= 65535 or port in reserved or s.port_range[0] <= port <= s.port_range[1]:
                fail("cli_proxy_api.port and the next port must be free, between 1024 and 65535")
        if s.proxy_ui == "lan" and (not s.lan_address or not any(ipaddress.ip_address(s.lan_address) in
                ipaddress.ip_network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7"))):
            fail("cli_proxy_api.web_ui lan needs a private access.lan_address")
    if not s.dashboard_enabled:   # its defaults take nothing from a server without it
        return
    if s.dashboard_access == "lan" and not s.lan_address:
        fail("access.lan_address is required when dashboard.access is lan")
    low, high = s.port_range
    if not 1024 <= s.dashboard_port <= 65535 or low <= s.dashboard_port <= high or \
            s.dashboard_port in (s.tunnel_port, *MONITORING_PORTS):
        fail("dashboard.port must be a port between 1024 and 65535 outside webapp.port_range, other than "
             f"access.tunnel_port and {', '.join(map(str, MONITORING_PORTS))}")
    if any(low <= port <= high or port == s.tunnel_port for port in MONITORING_PORTS):
        fail(f"with the dashboard, webapp.port_range and access.tunnel_port must leave out "
             f"{', '.join(map(str, MONITORING_PORTS))}: it uses them on 127.0.0.1")
