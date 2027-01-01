import json
from pathlib import Path

import pytest

from thinny import settings
from thinny.settings import Settings, SettingsError, fill, load, parse, parse_group, secret

EXAMPLE = Path(__file__).parent.parent / "config.example.toml"


def site(**changes):
    """config.toml text: a minimal valid site with `section__key=value` changes (None removes)."""
    sections = {"policy": {"model": "m1", "allowed_models": ["m1", "m2"]},
                "access": {"lan_address": "192.168.1.10"}}
    for name, value in changes.items():
        section, key = name.split("__")
        if value is None:
            sections[section].pop(key)
        else:
            sections.setdefault(section, {})[key] = value
    return "".join(f"[{section}]\n" + "".join(f"{k} = {json.dumps(v)}\n" for k, v in values.items())
                   for section, values in sections.items())


def test_minimal_settings_use_defaults():
    assert parse(site()) == Settings(model="m1", allowed_models=("m1", "m2"), lan_address="192.168.1.10")


def test_example_needs_real_values_before_use():
    with pytest.raises(SettingsError, match="lan_address must be an IP address"):
        parse(EXAMPLE.read_text())


def test_example_parses_once_filled_in():
    text = EXAMPLE.read_text().replace("<server LAN IP>", "10.0.0.5")
    s = parse(text)
    assert s.model_lock is False
    defaults = parse(site())
    assert s.approvals == defaults.approvals == "off"
    assert not s.parallel_updates and not defaults.parallel_updates
    assert not s.backup_incremental and not defaults.backup_incremental
    assert parse(site(hermes__parallel_updates=True)).parallel_updates
    assert s.container_memory_mb == defaults.container_memory_mb == 4096
    assert s.container_update_memory_mb == defaults.container_update_memory_mb == 6144
    assert s.port_range == (9120, 9199)
    for config in (s, defaults):
        assert config.redesign and config.minimal and config.interface == "simple"
        assert not config.tips and not config.tours
    assert (s.dashboard_enabled, s.dashboard_access, s.dashboard_port, s.dashboard_subscription_usage) == \
        (False, "local", 9200, False)


def test_filling_the_example_keeps_its_comments():
    template = EXAMPLE.read_text()
    text = fill(template, {("policy", "model"): 'gpt "5"', ("policy", "language_pack"): "hermes-lang-cs",
                           ("access", "default"): "url", ("access", "lan_address"): "", ("access", "tunnel_port"): 8080,
                           ("network", "interface"): "enp1s0"})
    s = parse(text)
    assert (s.model, s.language_pack, s.access_default, s.lan_address, s.tunnel_port, s.network_interface) == \
        ('gpt "5"', "hermes-lang-cs", "url", "", 8080, "enp1s0")
    assert s.language == "en" and s.port_range == (9120, 9199)  # the rest keeps the example's values
    assert [line.partition("#")[2] for line in text.splitlines()] == \
        [line.partition("#")[2] for line in template.splitlines()]


def test_model_lock_is_off_by_default_and_then_needs_no_model():
    s = parse(site(policy__allowed_models=None, policy__model=None))
    assert (s.model_lock, s.model, s.allowed_models) == (False, "", ())
    assert parse(site(policy__allowed_models=None, policy__model="<model id>")).model_lock is False   # ignored
    assert parse(site(policy__model_lock=True)).model_lock is True


@pytest.mark.parametrize("changes, message", [
    ({"policy__modle": "x"}, "unknown setting policy.modle"),
    ({"hermes__auto_update": "yes"}, "auto_update must be bool"),
    ({"webapp__port_range": [9120]}, "port_range"),
    ({"webapp__port_range": [80, 90]}, "port_range"),
    ({"webapp__port_range": ["a", "b"]}, "port_range must be a list of int"),
    ({"hermes__update_time": "3:00"}, "HH:MM"),
    ({"access__default": "vpn"}, "access.default"),
    ({"webapp__frontend": "open-webui"}, "webapp.frontend must be webapp or webui"),
    ({"webapp__minimal": "no"}, "minimal must be bool"),
    ({"network__blocked_networks": ["office"]}, "not a network"),
    ({"policy__approvals": "auto"}, "off, smart or manual"),
    ({"policy__approvals": False}, "approvals must be str"),
    ({"policy__model": "m3", "policy__model_lock": True}, "one of policy.allowed_models"),
    ({"policy__allowed_models": None, "policy__model_lock": True}, "one of policy.allowed_models"),
    ({"policy__model_lock": "yes"}, "model_lock must be bool"),
    ({"policy__model": None, "policy__model_lock": True}, "with policy.model_lock, set policy.model to one of"),
    ({"policy__allowed_models": ["m1", "<model id>"]}, "set policy.allowed_models to real model ids"),
    ({"access__lan_address": None}, "lan_address is required"),
    ({"access__lan_address": "server.lan"}, "must be an IP address"),
    ({"access__proxy_users": ["www-data"]}, "unknown setting access.proxy_users"),
    ({"access__tunnel_port": 80}, "access.tunnel_port"),
    ({"access__tunnel_port": 9150}, "access.tunnel_port"),   # a Webapp port
    ({"sandbox__image": "img"}, "unknown setting sandbox.image"),
    ({"container__cpu": 0}, "container.cpu must be at least 1"),
    ({"container__disk_gb": 1.5}, "container_disk_gb must be int"),
    ({"network__interface": "eth0; drop"}, "network.interface must be an interface name"),
    ({"telegram__manager_token": "1000:ABC"}, "unknown setting telegram.manager_token"),   # in secrets.env
    ({"email__api_token": "pm-live-x"}, "unknown setting email.api_token"),
    ({"email__domain": "<domain>"}, "email.domain must be a domain"),
    ({"email__domain": "Example.org"}, "email.domain must be a domain"),
    ({"email__provider": "gmail"}, "email.provider must be custom, purelymail or \"\" \\(off\\)"),
    ({"email__provider": "purelymail"}, "email.domain is required with purelymail"),
    ({"email__provider": "custom", "email__imap_host": "imap.example.org", "email__smtp_host": "smtp.example.org"},
     "email.imap_host, email.smtp_host and email.authserv_id are required with custom"),
    ({"email__provider": "custom", "email__imap_host": "imap.example.org:993", "email__smtp_host": "smtp.example.org",
      "email__authserv_id": "mx.example.org"}, "email.imap_host must be a host name in lowercase"),
    ({"dashboard__access": "url"}, "dashboard.access must be one of lan, tailscale, local"),
    ({"dashboard__enabled": True, "dashboard__access": "lan", "access__default": "local", "access__lan_address": None},
     "lan_address is required when dashboard.access is lan"),
    ({"dashboard__enabled": True, "dashboard__port": 9150}, "dashboard.port"),   # a Webapp port
    ({"dashboard__enabled": True, "dashboard__port": 80}, "dashboard.port"),
    ({"dashboard__enabled": True, "dashboard__port": 9090}, "dashboard.port"),   # Prometheus's
    ({"dashboard__enabled": True, "dashboard__port": 8080, "access__tunnel_port": 8080}, "dashboard.port"),
    ({"dashboard__enabled": True, "webapp__port_range": [9000, 9199]}, "must leave out 8444, 9090, 9100"),
    ({"dashboard__enabled": True, "access__tunnel_port": 8444}, "must leave out 8444, 9090, 9100"),
    ({"container__update_memory_mb": 0}, "container.update_memory_mb must be at least 1"),
    ({"dashboard__retention_days": 0}, "dashboard.retention_days must be at least 1"),
    ({"dashboard__subscription_usage": "yes"}, "dashboard_subscription_usage must be bool"),
])
def test_invalid_settings_are_refused(changes, message):
    with pytest.raises(SettingsError, match=message):
        parse(site(**changes))


def test_container_limits_and_webapp_look():
    s = parse(site(container__cpu=4, container__memory_mb=8192, container__update_memory_mb=5120, container__disk_gb=50))
    assert (s.container_cpu, s.container_memory_mb, s.container_update_memory_mb, s.container_disk_gb) == (4, 8192, 5120, 50)
    assert parse(site()).text_scale == 125


def test_new_instances_get_the_webapp_unless_the_site_chooses_webui():
    assert parse(site()).frontend == "webapp"
    assert parse(site(webapp__frontend="webui")).frontend == "webui"


def test_lan_address_is_optional_without_lan_default():
    assert parse(site(access__lan_address=None, access__default="tailscale")).lan_address == ""


def test_mailboxes_are_off_without_a_provider():
    assert parse(site()).email_provider == ""
    assert parse(site(email__provider="", email__domain="agents.example.org")).email_provider == ""
    s = parse(site(email__provider="custom", email__imap_host="imap.example.org", email__smtp_host="smtp.example.org",
                   email__authserv_id="mx.example.org"))
    assert (s.email_provider, s.email_imap_host, s.email_smtp_host, s.email_authserv_id) == \
        ("custom", "imap.example.org", "smtp.example.org", "mx.example.org")
    s = parse(site(email__provider="purelymail", email__domain="agents.example.org"))
    assert (s.email_provider, s.email_domain) == ("purelymail", "agents.example.org")


def test_a_config_from_before_providers_keeps_its_purelymail_mailboxes():
    s = parse(site(email__domain="agents.example.org"))
    assert (s.email_provider, s.email_domain) == ("purelymail", "agents.example.org")


def test_tokens_come_from_secrets_env_or_for_one_run_from_the_environment(monkeypatch):
    assert secret("THINNY_PURELYMAIL_API_TOKEN") == ""   # without secrets.env
    settings.SECRETS_ENV.write_text("# thinny's tokens\n\nTHINNY_PURELYMAIL_API_TOKEN = pm-live-x\n"
                                    "THINNY_TELEGRAM_MANAGER_TOKEN=\n")
    assert secret("THINNY_PURELYMAIL_API_TOKEN") == "pm-live-x"
    assert secret("THINNY_TELEGRAM_MANAGER_TOKEN") == ""
    monkeypatch.setenv("THINNY_PURELYMAIL_API_TOKEN", "pm-live-y")
    assert secret("THINNY_PURELYMAIL_API_TOKEN") == "pm-live-y"


@pytest.mark.parametrize("text, message", [
    ("pm-live-hush\n", "line 1 is not NAME=value"),
    ("# thinny's tokens\nTHINNY_HUSH=pm-live-hush\n", "line 2 is not one of thinny's tokens"),
    ("THINNY_TELEGRAM_MANAGER_TOKEN=@hush_bot\n", "THINNY_TELEGRAM_MANAGER_TOKEN must be the manager bot's token"),
])
def test_secrets_env_is_refused_without_showing_what_it_holds(text, message):
    settings.SECRETS_ENV.write_text(text)
    with pytest.raises(SettingsError, match=message) as refused:
        secret("THINNY_PURELYMAIL_API_TOKEN")
    assert "hush" not in str(refused.value).lower()


@pytest.mark.parametrize("name, token, message", [
    ("THINNY_TELEGRAM_MANAGER_TOKEN", "1000:hush hush", "must be the manager bot's token"),   # in a URL
    ("THINNY_PURELYMAIL_API_TOKEN", "pm-live-hush\nX-Other: 1", "line 2 is not NAME=value"),   # in a header
    ("THINNY_PBX_CALLER_ID", "00\n# hush", "ASCII digits"),
])
def test_a_token_from_the_environment_is_refused_like_one_from_secrets_env(monkeypatch, name, token, message):
    monkeypatch.setenv(name, token)
    with pytest.raises(SettingsError, match=f"{name} in the environment: .*{message}") as refused:
        secret(name)
    assert "hush" not in str(refused.value)


def test_the_dashboard_is_off_by_default_and_then_only_through_an_ssh_tunnel():
    s = parse(site())
    assert (s.dashboard_enabled, s.dashboard_access, s.dashboard_port, s.dashboard_retention_days,
            s.dashboard_subscription_usage) == (False, "local", 9200, 30, False)
    s = parse(site(dashboard__enabled=True, dashboard__access="lan", dashboard__port=9300,
                   dashboard__subscription_usage=True))
    assert (s.dashboard_enabled, s.dashboard_access, s.dashboard_port, s.dashboard_subscription_usage) == \
        (True, "lan", 9300, True)
    # without it, its defaults take nothing from other settings
    assert parse(site(webapp__port_range=[9000, 9299])).port_range == (9000, 9299)
    assert parse(site(access__tunnel_port=9200, access__lan_address=None, access__default="local")).tunnel_port == 9200


def test_the_tunnel_port_is_off_by_default():
    assert parse(site()).tunnel_port == 0
    assert parse(site(access__tunnel_port=8080)).tunnel_port == 8080


def test_instance_settings_are_separate_from_groups_of_the_same_name(tmp_path):
    (tmp_path / "config.toml").write_text(site())
    for folder in ("groups", "instances"):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "alice.toml").write_text(f'display.skin = "{folder}"')
    s = load(tmp_path / "config.toml")
    assert s.groups["alice"]["display"]["skin"] == "groups"
    assert s.overrides["alice"]["display"]["skin"] == "instances"


def test_groups_are_the_toml_files_next_to_config_toml(tmp_path):
    (tmp_path / "config.toml").write_text(site())
    (tmp_path / "groups").mkdir()
    (tmp_path / "groups/sales.toml").write_text('display.language = "cs"\n\n[mcp_servers.github]\ncommand = "npx"\n')
    assert load(tmp_path / "config.toml").groups == \
        {"sales": {"display": {"language": "cs"}, "mcp_servers": {"github": {"command": "npx"}}}}


@pytest.mark.parametrize("text, message", [
    ("[webapp]\nhost = \"0.0.0.0\"\n", "webapp is thinny's"),   # each instance's address and port
    ('terminal.backend = "docker"', "terminal.backend"),
    ('terminal.backend = "worker_ssh\\nOTHER=value"', "terminal.backend"),
    ('terminal = false', "terminal"),
    ('bot_desktop = false', "bot_desktop.placement"),
    ('bot_desktop.placement = "worker"', "bot_desktop.placement"),
    ('terminal.backend = "worker_ssh"\nplugins = false', "plugins"),
    ('terminal.backend = "worker_ssh"\nplugins.enabled = ["other"]', "plugins.enabled"),
    ('terminal.backend = "worker_ssh"\nplugins.enabled = "worker-ssh"', "plugins.enabled"),
    ('terminal.backend = "worker_ssh"\nplugins.disabled = ["worker-ssh"]', "plugins.disabled"),
    ('terminal.backend = "worker_ssh"\nplugins.isolation = "host"', "plugins.isolation"),
    ("cron.start = 2026-11-15\n", "no dates"),
    ("display = \n", "sales.toml"),
])
def test_a_group_refuses_what_its_policy_cannot_hold(text, message):
    with pytest.raises(SettingsError, match=message):
        parse_group(text, "/etc/thinny/groups/sales.toml")
