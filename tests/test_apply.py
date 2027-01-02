import dataclasses
import io
import json
import subprocess
import tomllib

import pytest
import yaml
from test_instances import LOCKED, PROVIDER_KEY, incus, shared  # noqa: F401 - incus: the fake Incus fixture

from thinny import apply, dashboard, host, instances, proxy, render, system, trace
from thinny.registry import Instance, Registry
from thinny.settings import Settings, SettingsError, parse_group
from thinny.system import CommandError

S = Settings(model="m1", allowed_models=("m1",), access_default="local")


@pytest.fixture
def policies(monkeypatch):
    """Every instance has a container; records which instances' policies are written."""
    written = []
    monkeypatch.setattr(instances, "container_state", lambda name: "RUNNING")
    monkeypatch.setattr(instances, "ensure_device", lambda *a: None)
    monkeypatch.setattr(instances, "hide_update_offer", lambda name: None)
    monkeypatch.setattr(instances, "install_minimal", lambda s, inst: None)
    monkeypatch.setattr(instances, "devices", lambda name: {})
    monkeypatch.setattr(host, "write_policy", lambda s, name: written.append(name))
    return written


def test_a_policy_change_restarts_every_instance_even_after_a_failed_apply(tmp_path, monkeypatch, policies):
    reg = Registry({n: Instance(n, 9120 + i, "local", state="active") for i, n in enumerate(["alice", "bob"])})
    monkeypatch.setattr(Registry, "load", classmethod(lambda cls, path=None: reg))
    monkeypatch.setattr(Registry, "save", lambda self, path=None: None)
    monkeypatch.setattr(instances, "RESTART_PENDING", tmp_path / "restart-pending")
    monkeypatch.setattr(system, "LOG_FILE", tmp_path / "log")
    monkeypatch.setattr(host, "policy_current", lambda s, name: name in policies)
    for step in ("install_units", "ensure_profile"):
        monkeypatch.setattr(host, step, lambda *a: None)
    monkeypatch.setattr(instances, "ensure_trace", lambda name: None)
    monkeypatch.setattr(instances, "url_for", lambda s, inst: inst.url)
    monkeypatch.setattr(instances, "configure_webapp", lambda s, inst: False)
    restarted = []
    monkeypatch.setattr(instances, "_gateway_up", lambda s, inst: restarted.append(inst.name))

    monkeypatch.setattr(host, "firewall", lambda s, reg: None)

    def tailscale_down(s, reg):
        raise CommandError("tailscale serve -> exit 1")
    monkeypatch.setattr(host, "reconcile_access", tailscale_down)
    with pytest.raises(CommandError):
        apply.apply(S)          # the new policy is written, but no instance was restarted
    assert policies == ["alice", "bob"] and restarted == []

    monkeypatch.setattr(host, "reconcile_access", lambda s, reg: None)
    apply.apply(S)              # nothing changes any more, yet the restarts are still owed
    assert restarted == ["alice", "bob"]


@pytest.mark.parametrize("model_lock", [True, False])
def test_turning_the_model_lock_on_first_removes_the_model_instances_started_with(tmp_path, monkeypatch, policies,
                                                                                 model_lock):
    reg = Registry({"alice": Instance("alice", 9120, "local", state="active"),
                    "bob": Instance("bob", 9121, "local", state="pending")})   # an add that stopped halfway
    monkeypatch.setattr(Registry, "load", classmethod(lambda cls, path=None: reg))
    monkeypatch.setattr(Registry, "save", lambda self, path=None: None)
    monkeypatch.setattr(instances, "RESTART_PENDING", tmp_path / "restart-pending")
    monkeypatch.setattr(system, "LOG_FILE", tmp_path / "log")
    for step in ("firewall", "install_units", "ensure_profile", "reconcile_access"):
        monkeypatch.setattr(host, step, lambda *a: None)
    monkeypatch.setattr(instances, "ensure_trace", lambda name: None)
    monkeypatch.setattr(instances, "url_for", lambda s, inst: inst.url)
    monkeypatch.setattr(instances, "configure_webapp", lambda s, inst: False)
    monkeypatch.setattr(instances, "_gateway_up", lambda s, inst: None)
    monkeypatch.setattr(host, "policy_current", lambda s, name: False)
    done = policies
    monkeypatch.setattr(instances, "hermes", lambda name, args, **kw: done.append(f"{name}: hermes {' '.join(args)}"))

    apply.apply(dataclasses.replace(S, model_lock=model_lock))
    # Hermes would drop them from the instance's config once pinned, and can leave it unreadable.
    keys = ("model.provider", "model.default", "agent.reasoning_effort") if model_lock else ()
    assert done == [step for name in ("alice", "bob")
                    for step in [f"{name}: hermes config unset {key}" for key in keys] + [name]]


@pytest.fixture
def server(incus, monkeypatch):
    """apply on the fake Incus with the registry it returns; records the restarts."""
    reg = Registry()
    monkeypatch.setattr(Registry, "load", classmethod(lambda cls, path=None: reg))
    for step in ("firewall", "install_units", "ensure_profile"):
        monkeypatch.setattr(host, step, lambda *a: None)
    monkeypatch.setattr(instances, "url_for", lambda s, inst: inst.url)
    monkeypatch.setattr(instances, "configure_webapp", lambda s, inst: False)
    restarted = []
    monkeypatch.setattr(instances, "_gateway_up", lambda s, inst: restarted.append(inst.name))
    return reg, restarted


def test_apply_all_includes_existing_webui_except_exclusions_and_cleans_up_after_a_stop(server, incus, shared):
    reg, restarted = server
    for name in ("alice", "bob"):
        instances.add(S, reg, name, "local", frontend="webui")
    proxy.change(S, reg, "bob", "disconnect")
    restarted.clear()
    s = dataclasses.replace(S, proxy_access="all")
    apply.apply(s)
    apply.apply(s)
    assert restarted == ["alice"] and shared[1] == [reg.get("alice").proxy_key]
    alice = incus.containers["alice"]
    assert PROVIDER_KEY in alice["hermes_config"] and PROVIDER_KEY not in incus.containers["bob"]["hermes_config"]
    alice["state"] = "STOPPED"
    proxy.change(s, reg, "alice", "disconnect")
    assert not shared[1] and proxy.DEVICE not in alice["devices"]
    proxy.apply(S, reg)
    alice["state"] = "RUNNING"
    apply.apply(S)
    assert PROVIDER_KEY not in alice["hermes_config"] and proxy.ENV not in instances.env_values("alice")


def test_apply_tolerates_an_enrolled_pending_add_without_hermes(server, incus, shared, monkeypatch):
    reg, restarted = server
    s = dataclasses.replace(S, proxy_access="all")

    def interrupted(*args):
        raise CommandError("interrupted")

    monkeypatch.setattr(instances, "ensure_packages", interrupted)
    with pytest.raises(CommandError, match="interrupted"):
        instances.add(s, reg, "alice", "local", frontend="webui")
    assert reg.get("alice").proxy_key and reg.get("alice").state == "pending"
    monkeypatch.setattr(instances, "hermes_python", lambda *a, **kw: pytest.fail("not installed yet"))
    apply.apply(s)
    assert not restarted


def test_apply_moves_every_container_to_a_policy_of_its_own(server, incus):
    reg, restarted = server
    # alice and carol from before, on the policy all instances shared; bob's add stopped before his container
    shared = {"type": "disk", "source": "/etc/hermes", "path": "/etc/hermes", "readonly": "true", "shift": "true"}
    reg.instances.update(alice=Instance("alice", 9120, "local", state="active"),
                         bob=Instance("bob", 9121, "local", state="pending"),
                         carol=Instance("carol", 9122, "local", state="disabled"))
    for name in ("alice", "carol"):
        incus.containers[name] = {"state": "RUNNING", "devices": {"policy": dict(shared)}}

    apply.apply(S)
    assert incus.containers["alice"]["devices"]["policy"] == \
        shared | {"source": str(host.POLICIES / "alice"), "shift": "false"}
    assert (host.POLICIES / "alice/config.yaml").read_text() == render.managed_config(S)
    assert restarted == ["alice"]
    assert incus.containers["carol"]["devices"]["policy"] == shared and sorted(host.POLICIES.iterdir()) == \
        [host.POLICIES / "alice"]   # bob's add writes his

    apply.apply(S)
    assert restarted == ["alice"]


def test_apply_stops_self_updates_on_existing_instances_without_restarting_them(server, incus):
    reg, restarted = server
    reg.instances["alice"] = Instance("alice", 9120, "local", state="active")
    stamp = "/home/alice/.hermes/hermes-agent/.install_method"
    incus.containers["alice"] = {"state": "RUNNING", "devices": {}, "files": {stamp: "git\n"}}
    host.write_policy(S, "alice")
    marker = host.POLICIES / "alice/image-provenance.json"
    marker.unlink(missing_ok=True)   # a policy from before thinny blocked Hermes's updater

    apply.apply(S)
    assert marker.is_file()
    assert incus.containers["alice"]["files"][stamp] == "unknown\n"
    assert not restarted


def test_apply_takes_the_shift_off_the_disks_containers_have(server, incus):
    # Incus does not lock a disk added to a running container read-only: with shift, the container's root
    # could remount it and write into the host's folder as the host's root.
    reg, _ = server
    reg.instances.update(alice=Instance("alice", 9120, "local", state="active"),
                         bob=Instance("bob", 9121, "local", state="pending"),     # stopped after its model guard
                         carol=Instance("carol", 9122, "local", state="pending"),  # stopped before its Hermes
                         dave=Instance("dave", 9123, "local", state="pending"))    # a move stopped after its import
    for name in reg.instances:
        guard = f"/home/{name}/.hermes/hermes-agent/plugins/model-guard"
        incus.containers[name] = {"state": "STOPPED" if name == "dave" else "RUNNING", "devices": {
            "policy": {"type": "disk", "source": str(host.POLICIES / name), "path": "/etc/hermes", "readonly": "true",
                       "shift": "true"},
            "model-guard": {"type": "disk", "source": str(host.FILES / "model-guard"), "path": guard,
                            "readonly": "true", "shift": "true"}}}
    del incus.containers["carol"]["devices"]["model-guard"]
    apply.apply(S)
    shifts = {name: {device: props["shift"] for device, props in c["devices"].items()}
              for name, c in incus.containers.items()}
    assert shifts == {"alice": {"policy": "false", "model-guard": "false", "trace": "false"},   # active: its trace
                      "bob": {"policy": "false", "model-guard": "false"},
                      "carol": {"policy": "false"},
                      "dave": {"policy": "false", "model-guard": "false"}}


def test_apply_keeps_the_locks_instances_have_on_their_own(server, incus):
    reg, restarted = server
    reg.instances.update(alice=Instance("alice", 9120, "local", state="active", lock=["m2"], lock_provider="nous"),
                         bob=Instance("bob", 9121, "local", state="active", lock=[]),
                         carol=Instance("carol", 9122, "local", state="active"))
    for name in reg.instances:
        incus.containers[name] = {"state": "RUNNING", "devices": {}}
    apply.apply(LOCKED)
    assert host.policy_current(dataclasses.replace(LOCKED, model_provider="nous", model="m2", allowed_models=("m2",)),
                               "alice")
    assert host.policy_current(S, "bob") and host.policy_current(LOCKED, "carol")


# With the plugins the lock turned on but its guard: a phone line, for one, stops without them.
LOCKS_PLUGINS = {"plugins.enabled": json.dumps(["hermes-lang-cs", *(name for name, _ in render.PLUGINS)])}
LOCKS_MODEL = LOCKS_PLUGINS | {"model.provider": "openai-codex", "agent.reasoning_effort": "high", "model.default": "m1"}


def test_turning_the_model_lock_off_leaves_instances_on_the_locks_model(server, incus):
    reg, restarted = server
    reg.instances.update(alice=Instance("alice", 9120, "local", state="active"),
                         bob=Instance("bob", 9121, "local", state="active", lock=["m2"], lock_provider="nous"),
                         carol=Instance("carol", 9122, "local", state="active", lock=[]),
                         dave=Instance("dave", 9123, "local", state="active"))
    for name in reg.instances:
        incus.containers[name] = {"state": "RUNNING", "devices": {}}
    apply.apply(LOCKED)
    incus.containers["carol"]["hermes_config"] = {"model.provider": "nous", "model.default": "hermes-4"}
    incus.containers["dave"]["hermes_config"] = {"model.default": "gpt-5.5"}   # a model of its own all along
    restarted.clear()

    # The lock's model comes from its policy: config.toml may have another, or none, without the lock.
    unlocked = dataclasses.replace(S, model="", reasoning_effort="low")
    apply.apply(unlocked)
    assert incus.containers["alice"]["hermes_config"] == LOCKS_MODEL
    assert "hermes_config" not in incus.containers["bob"]   # still on its own lock
    assert incus.containers["carol"]["hermes_config"] == {"model.provider": "nous", "model.default": "hermes-4"}
    assert incus.containers["dave"]["hermes_config"] == {"model.default": "gpt-5.5"} | LOCKS_PLUGINS
    assert restarted == ["alice", "bob", "dave"]   # bob: the server's effort changed

    incus.containers["alice"]["hermes_config"]["model.default"] = "gpt-5.5"   # its users chose another
    apply.apply(unlocked)
    assert incus.containers["alice"]["hermes_config"]["model.default"] == "gpt-5.5"
    assert restarted == ["alice", "bob", "dave"]


def test_an_apply_that_failed_after_unlocking_an_instance_still_gives_it_the_locks_model(server, incus, monkeypatch):
    reg, restarted = server
    reg.instances["alice"] = Instance("alice", 9120, "local", state="active")
    incus.containers["alice"] = {"state": "RUNNING", "devices": {}}
    apply.apply(LOCKED)
    set_config = instances.set_config

    def failing(s, name, values):
        raise CommandError("hermes config set -> exit 1")
    monkeypatch.setattr(instances, "set_config", failing)
    with pytest.raises(CommandError):
        apply.apply(S)
    assert host.policy_current(S, "alice") and not incus.containers["alice"].get("hermes_config")

    monkeypatch.setattr(instances, "set_config", set_config)
    apply.apply(S)
    assert incus.containers["alice"]["hermes_config"] == LOCKS_MODEL
    assert restarted == ["alice", "alice"]


def test_webui_instances_have_no_model_lock_and_keep_their_model(server, incus, capsys):
    reg, restarted = server
    # From before thinny left WebUI unlocked: ivet with a lock of her own and the model her users set in WebUI,
    # bob under the server's lock without one (Hermes dropped it from his config).
    reg.instances.update(ivet=Instance("ivet", 9120, "local", state="active", frontend="webui", lock=["m2"],
                                       lock_provider="nous"),
                         bob=Instance("bob", 9121, "local", state="active", frontend="webui"),
                         carol=Instance("carol", 9122, "local", state="active"))
    for name in reg.instances:
        incus.containers[name] = {"state": "RUNNING", "devices": {}}
    own = {"model.provider": instances.CLAUDE_PROVIDER, "model.default": "claude-opus-5-5[1m]"}
    incus.containers["ivet"]["hermes_config"] = dict(own)
    host.write_policy(LOCKED, "carol")
    host.write_policy(dataclasses.replace(LOCKED, model_provider="nous", model="m2", allowed_models=("m2",)), "ivet")
    host.write_policy(LOCKED, "bob")

    apply.apply(LOCKED)
    unlocked = dataclasses.replace(LOCKED, model_lock=False)
    assert host.policy_current(unlocked, "ivet") and host.policy_current(unlocked, "bob")
    assert host.policy_current(LOCKED, "carol")
    assert incus.containers["ivet"]["hermes_config"] == own | LOCKS_PLUGINS
    assert incus.containers["bob"]["hermes_config"] == LOCKS_MODEL
    assert sorted(restarted) == ["bob", "ivet"]
    assert "The server's model lock doesn't apply to WebUI instances: ivet, bob" in capsys.readouterr().out.splitlines()
    apply.apply(S)
    assert "WebUI" not in capsys.readouterr().out


def test_webui_members_of_a_group_that_sets_the_model_have_it_as_their_own(server, incus, capsys):
    reg, restarted = server
    sales = {"model": {"default": "m9"}, "display": {"language": "cs"}}
    s = dataclasses.replace(S, groups={"sales": sales})
    # carol from before thinny left WebUI the group's model (pinned: not in her config), dave with a model of his own
    reg.instances.update(carol=Instance("carol", 9122, "local", state="active", frontend="webui", group="sales"),
                         dave=Instance("dave", 9123, "local", state="active", frontend="webui", group="sales"))
    for name in reg.instances:
        incus.containers[name] = {"state": "RUNNING", "devices": {}}
    host.write_policy(dataclasses.replace(s, hermes=sales), "carol")
    incus.containers["dave"]["hermes_config"] = {"model.default": "gpt-5.5"}

    apply.apply(s)
    for name in reg.instances:
        assert host.policy_current(dataclasses.replace(s, hermes={"display": {"language": "cs"}}), name)
    assert incus.containers["carol"]["hermes_config"] == {"model.default": "m9"}
    assert incus.containers["dave"]["hermes_config"] == {"model.default": "gpt-5.5"}
    assert "WebUI instances don't follow the model in their policy: carol, dave" \
        in capsys.readouterr().out.splitlines()


def test_an_interrupted_unlock_keeps_the_locks_model_through_other_changes_or_gives_way_to_a_new_lock(server, incus,
                                                                                                    monkeypatch):
    reg, _ = server
    # From before thinny left WebUI unlocked; its group pins an effort, which a WebUI member keeps pinned.
    reg.instances["ivet"] = Instance("ivet", 9120, "local", state="active", frontend="webui", group="sales")
    incus.containers["ivet"] = {"state": "RUNNING", "devices": {}}
    s = dataclasses.replace(S, groups={"sales": {"agent": {"reasoning_effort": "low"}}})
    host.write_policy(dataclasses.replace(LOCKED, groups=s.groups, hermes=s.groups["sales"]), "ivet")
    set_config = instances.set_config

    def failing(s, name, values):
        raise CommandError("hermes config set -> exit 1")
    monkeypatch.setattr(instances, "set_config", failing)
    with pytest.raises(CommandError):
        apply.apply(s)

    monkeypatch.setattr(instances, "set_config", set_config)
    s = dataclasses.replace(s, groups={"sales": {"agent": {"reasoning_effort": "medium"}}})   # meanwhile
    apply.apply(s)
    assert incus.containers["ivet"]["hermes_config"] == \
        {key: value for key, value in LOCKS_MODEL.items() if key != "agent.reasoning_effort"}   # the group's

    del incus.containers["ivet"]["hermes_config"]
    reg.instances["ivet"].frontend, reg.instances["ivet"].group = "webapp", ""
    apply.apply(LOCKED)
    monkeypatch.setattr(instances, "set_config", failing)
    with pytest.raises(CommandError):
        apply.apply(S)
    monkeypatch.setattr(instances, "set_config", set_config)
    incus.calls.clear()
    apply.apply(LOCKED)   # locked again before the handover: the lock pins what it would set
    assert not incus.ran("hermes config set") and not (host.POLICIES / "ivet/starting-model.json").exists()
    apply.apply(LOCKED)


def test_running_instances_get_their_trace(server, incus):
    reg, _ = server
    reg.instances.update(alice=Instance("alice", 9120, "local", state="active"),
                         bob=Instance("bob", 9121, "local", state="disabled"))
    for name, state in (("alice", "RUNNING"), ("bob", "STOPPED")):
        incus.containers[name] = {"state": state, "devices": {}}

    apply.apply(S)
    assert incus.containers["alice"]["devices"]["trace"] == {
        "type": "disk", "source": str(trace.DIR / "alice"), "path": "/var/log/thinny", "readonly": "true",
        "shift": "false", "required": "false"}
    assert (trace.DIR / "alice").is_dir()
    assert incus.containers["bob"]["devices"] == {}


@pytest.mark.parametrize("legacy", [None, False, True])
def test_apply_never_replaces_webapp_choices_or_fills_in_missing_keys(server, incus, legacy):
    reg, _ = server
    reg.instances["alice"] = Instance("alice", 9120, "local", state="active", redesign=legacy)
    # Advanced has no mode key. Older instances can lack the redesign switch too.
    prefs = {"hermes.desktop.tips.rotation.v1": "true", "hermes.desktop.tours.v1": "true"}
    if legacy is not None:
        prefs["hermes.desktop.agentShell.v1"] = str(legacy).lower()
    incus.containers["alice"] = {"state": "RUNNING", "devices": {}, "ui": prefs.copy()}

    for s in (S, dataclasses.replace(S, redesign=False), S):
        apply.apply(s)
        assert incus.containers["alice"]["ui"] == prefs


def test_apply_upgrades_only_managed_unchanged_webapp_plugins(server, incus, tmp_path, monkeypatch):
    reg, restarted = server
    instances.add(S, reg, "alice", "local")
    plugin = incus.homes / "alice/.hermes/desktop-plugins/thinny-minimal/plugin.js"
    original = plugin.stat()
    restarted.clear()
    apply.apply(S)
    assert plugin.stat().st_mtime_ns == original.st_mtime_ns

    package = tmp_path / "package"
    package.mkdir()
    (package / "install.sh").write_bytes((host.FILES / "thinny-minimal/install.sh").read_bytes())
    (package / "plugin.js").write_text("// next release\n")
    monkeypatch.setattr(instances, "MINIMAL_FILES", package)
    apply.apply(dataclasses.replace(S, minimal=False))
    assert plugin.stat().st_mtime_ns == original.st_mtime_ns
    apply.apply(S)
    assert plugin.read_text() == "// next release\n"
    assert not restarted

    plugin.write_text("// my changes\n")
    apply.apply(S)
    assert plugin.read_text() == "// my changes\n"
    plugin.unlink()
    apply.apply(S)
    assert not plugin.exists()
    plugin.parent.rename(tmp_path / "saved-plugin")
    apply.apply(S)
    assert not plugin.parent.exists()   # moving the entire directory out is a rollback too


@pytest.mark.parametrize("copy", ["managed", "edited", "manual"])
def test_apply_remembers_a_plugin_installed_before_the_rollout_even_after_rollback(server, incus, tmp_path, copy):
    reg, _ = server
    reg.instances["alice"] = Instance("alice", 9120, "local", state="active")
    incus.containers["alice"] = {"state": "RUNNING", "devices": {}}
    folder = incus.homes / "alice/.hermes/desktop-plugins/thinny-minimal"
    folder.mkdir(parents=True)
    (folder / "plugin.js").write_bytes((host.FILES / "thinny-minimal/plugin.js").read_bytes())
    if copy != "manual":
        (folder / ".thinny.sha256").write_bytes(subprocess.check_output(["sha256sum", "plugin.js"], cwd=folder))
    if copy == "edited":
        (folder / "plugin.js").write_text("// my changes\n")
    apply.apply(S)
    folder.rename(tmp_path / "saved-plugin")
    apply.apply(S)
    assert not folder.exists()


@pytest.mark.parametrize("collision", ["directory", "file", "symlink"])
def test_add_and_apply_leave_unmanaged_plugin_paths_alone(server, incus, collision):
    reg, _ = server
    root = incus.homes / "alice/.hermes/desktop-plugins"
    root.mkdir(parents=True)
    folder = root / "thinny-minimal"
    if collision == "symlink":
        target = incus.homes / "elsewhere"
        target.mkdir()
        folder.symlink_to(target)
    else:
        folder.mkdir()
    plugin = folder / "plugin.js"
    if collision == "file":
        plugin.write_text("// unmanaged")
    instances.add(S, reg, "alice", "local")
    apply.apply(S)
    assert list(folder.iterdir()) == ([plugin] if collision == "file" else [])
    if collision == "file":
        assert plugin.read_text() == "// unmanaged"


@pytest.mark.parametrize("mode, redesign", [("simple", "true"), (None, "true"), ("simple", "false")])
def test_setup_installs_minimal_on_existing_webapps_without_touching_preferences(server, incus, mode, redesign):
    reg, _ = server
    reg.instances["alice"] = Instance("alice", 9120, "local", state="active", moved=True)
    incus.containers["alice"] = {"state": "RUNNING", "devices": {}}
    home = incus.homes / "alice/.hermes"
    home.mkdir(parents=True)
    prefs = {"hermes.desktop.agentShell.v1": redesign, "hermes.desktop.tips.rotation.v1": "true"}
    if mode:
        prefs["hermes.desktop.interfaceMode.v1"] = mode
    store = home / "ui-preferences.json"
    saved = json.dumps({"revision": 17, "values": prefs})
    store.write_text(saved)
    plugin = home / "desktop-plugins/thinny-minimal/plugin.js"

    apply.setup(S)   # install.sh runs setup on a new thinny commit
    assert plugin.read_bytes() == (host.FILES / "thinny-minimal/plugin.js").read_bytes()
    original = plugin.stat().st_mtime_ns
    apply.apply(S)
    assert plugin.stat().st_mtime_ns == original
    assert store.read_text() == saved and not incus.ran(instances.WRITE_UI)


def test_apply_respects_minimal_opt_out_and_skips_webui(server, incus):
    reg, _ = server
    reg.instances["alice"] = Instance("alice", 9120, "local", state="active")
    incus.containers["alice"] = {"state": "RUNNING", "devices": {}}
    instances.add(S, reg, "bob", "local", frontend="webui")
    apply.apply(dataclasses.replace(S, minimal=False))
    assert not incus.ran("thinny-minimal")
    apply.apply(S)
    assert (incus.homes / "alice/.hermes/desktop-plugins/thinny-minimal/plugin.js").is_file()
    assert not any("thinny-minimal" in c and "runuser -u bob" in c for c in incus.calls)


def test_mailboxes_from_before_get_the_email_client(server, incus):
    reg, _ = server
    reg.instances.update(alice=Instance("alice", 9120, "local", state="active", mailbox="alice@example.org"),
                         bob=Instance("bob", 9121, "local", state="active"))
    for name in reg.instances:
        incus.containers[name] = {"state": "RUNNING", "devices": {}}
    incus.containers["alice"]["files"] = {"/home/alice/.hermes/.env": 'EMAIL_ADDRESS="alice@example.org"\n'
                                          'EMAIL_IMAP_HOST="imap.example.net"\nEMAIL_SMTP_HOST="smtp.example.net"\n'}

    apply.apply(S)
    assert incus.containers["alice"]["himalaya"] == instances.HIMALAYA
    config = tomllib.loads(incus.containers["alice"]["files"]["/home/alice/.config/himalaya/config.toml"])
    account = config["accounts"]["alice@example.org"]
    # its provider's, as its .env has them
    assert (account["backend"]["host"], account["message"]["send"]["backend"]["host"]) == \
        ("imap.example.net", "smtp.example.net")
    assert "himalaya" not in incus.containers["bob"]
    assert "/home/bob/.config/himalaya/config.toml" not in incus.containers["bob"].get("files", {})


def test_agents_of_mailboxes_from_before_learn_how_to_send_mail_after_their_groups_own_hint(server, incus):
    reg, restarted = server
    reg.instances.update(alice=Instance("alice", 9120, "local", state="active", group="sales",
                                        mailbox="alice@example.org"),
                         bob=Instance("bob", 9121, "local", state="active", group="sales"))
    for name in reg.instances:
        incus.containers[name] = {"state": "RUNNING", "devices": {}, "hermes_config": {"agent.environment_hint": "x"}}
    sales = {"agent": {"environment_hint": "Office hours: 9-17."}}
    s = dataclasses.replace(S, groups={"sales": sales})

    apply.apply(s)
    hints = {name: yaml.safe_load((host.POLICIES / name / "config.yaml").read_text())["agent"]["environment_hint"]
             for name in reg.instances}
    groups = f"{render.SERVER_HINT}\n\nOffice hours: 9-17."
    assert hints == {"alice": f"{groups}\n\n" + render.mail_hint("alice@example.org", instances.HIMALAYA_BIN),
                     "bob": groups}
    assert incus.containers["alice"]["hermes_config"] == {}   # pinned now
    assert restarted == ["alice", "bob"]
    assert sales == {"agent": {"environment_hint": "Office hours: 9-17."}}   # the group's own stays as it is


def test_only_group_members_use_the_worker_and_leaving_restores_both_local_pins(server, incus):
    reg, restarted = server
    reg.instances.update(alice=Instance("alice", 9120, "local", state="active"),
                         bob=Instance("bob", 9121, "local", state="active"))
    for name in reg.instances:
        incus.containers[name] = {"state": "RUNNING", "devices": {}}
        host.write_policy(S, name)
    worker = parse_group('terminal.backend = "worker_ssh"\nterminal.timeout = 90\nplugins.enabled = ["worker-ssh"]',
                         "worker.toml")
    s = dataclasses.replace(S, groups={"worker": worker})
    instances.set_group(s, reg, "alice", "worker")
    policy = host.POLICIES / "alice"
    config = yaml.safe_load((policy / "config.yaml").read_text())
    assert config["terminal"] == {"backend": "worker_ssh", "timeout": 90}
    assert config["bot_desktop"] == {"placement": "terminal"}
    assert config["plugins"]["enabled"] == ["worker-ssh"]
    assert "TERMINAL_ENV=worker_ssh\n" in (policy / ".env").read_text()
    apply.apply(s)
    assert restarted == ["alice"] and host.policy_current(S, "bob")

    instances.set_group(s, reg, "alice", "")
    assert restarted == ["alice", "alice"] and host.policy_current(S, "alice")


def test_a_worker_can_run_its_desktop_in_the_gateway_without_moving_its_terminal(server, incus):
    reg, restarted = server
    reg.instances["alice"] = Instance("alice", 9120, "local", state="active", group="workers")
    incus.containers["alice"] = {"state": "RUNNING", "devices": {}}
    group = parse_group('terminal.backend = "worker_ssh"\nbot_desktop.placement = "auto"', "workers.toml")
    override = parse_group('bot_desktop.placement = "gateway"', "alice.toml")
    s = dataclasses.replace(S, groups={"workers": group}, overrides={"alice": override})
    policy = host.POLICIES / "alice"
    apply.apply(s)
    config = yaml.safe_load((policy / "config.yaml").read_text())
    assert config["bot_desktop"]["placement"] == "gateway"
    assert config["terminal"]["backend"] == "worker_ssh"
    assert "TERMINAL_ENV=worker_ssh\n" in (policy / ".env").read_text()
    apply.apply(s)
    assert restarted == ["alice"]
    apply.apply(dataclasses.replace(s, overrides={}))
    assert yaml.safe_load((policy / "config.yaml").read_text())["bot_desktop"]["placement"] == "auto"
    assert restarted == ["alice", "alice"]


def test_a_terminal_only_override_leaves_the_instances_plugins_alone(server, incus):
    reg, _ = server
    reg.instances["alice"] = Instance("alice", 9120, "local", state="active")
    enabled = json.dumps([instances.CLAUDE_PROVIDER, "extra", "worker-ssh"])
    incus.containers["alice"] = {"state": "RUNNING", "devices": {}, "hermes_config": {"plugins.enabled": enabled}}
    worker = parse_group('terminal.backend = "worker_ssh"', "alice.toml")
    apply.apply(dataclasses.replace(S, overrides={"alice": worker}))
    policy = yaml.safe_load((host.POLICIES / "alice/config.yaml").read_text())
    assert policy["terminal"]["backend"] == "worker_ssh"
    assert "enabled" not in policy.get("plugins", {})
    assert incus.containers["alice"]["hermes_config"]["plugins.enabled"] == enabled
    apply.apply(S)
    assert incus.containers["alice"]["hermes_config"]["plugins.enabled"] == enabled


def test_a_terminal_only_override_keeps_the_worker_and_claude_on_unlock(server, incus):
    reg, _ = server
    reg.instances["alice"] = Instance("alice", 9120, "local", state="active")
    incus.containers["alice"] = {"state": "RUNNING", "devices": {}}
    s = dataclasses.replace(LOCKED, overrides={"alice": {"terminal": {"backend": "worker_ssh"}}})
    apply.apply(s)
    policy = host.POLICIES / "alice/config.yaml"
    enabled = [*json.loads(LOCKS_PLUGINS["plugins.enabled"]), "worker-ssh"]
    assert yaml.safe_load(policy.read_text())["plugins"]["enabled"] == ["model-guard", *enabled]
    apply.apply(dataclasses.replace(s, model_lock=False))
    assert "enabled" not in yaml.safe_load(policy.read_text()).get("plugins", {})
    assert json.loads(incus.containers["alice"]["hermes_config"]["plugins.enabled"]) == enabled


def test_instance_settings_override_just_one_members_policy_until_cleared(server, incus):
    reg, restarted = server
    sales = {"terminal": {"timeout": 90, "backend": "local"}, "plugins": {"enabled": ["sales"]}}
    s = dataclasses.replace(S, groups={"sales": sales})
    for port, name in enumerate(("alice", "bob"), 9120):
        reg.instances[name] = Instance(name, port, "local", state="active", group="sales")
        incus.containers[name] = {"state": "RUNNING", "devices": {}}
        host.write_policy(dataclasses.replace(s, hermes=sales), name)
    worker = {"terminal": {"backend": "worker_ssh"}, "plugins": {"enabled": ["worker-ssh"]},
              "approvals": {"mode": "manual"}}
    changed = dataclasses.replace(s, overrides={"alice": worker})
    apply.apply(changed)
    apply.apply(changed)
    policy = host.POLICIES / "alice"
    config = yaml.safe_load((policy / "config.yaml").read_text())
    assert config["terminal"] == {"backend": "worker_ssh", "timeout": 90}
    assert config["plugins"]["enabled"] == ["worker-ssh"]
    assert config["approvals"]["mode"] == S.approvals
    assert "TERMINAL_ENV=worker_ssh\n" in (policy / ".env").read_text()
    assert restarted == ["alice"]
    apply.apply(s)
    assert restarted == ["alice", "alice"]
    for inst in reg.current():
        assert inst.group == "sales" and host.policy_current(dataclasses.replace(s, hermes=sales), inst.name)


def test_a_group_change_cannot_break_an_instance_worker(server, incus):
    reg, restarted = server
    alice = Instance("alice", 9120, "local", state="active")
    reg.instances["alice"] = alice
    worker = {"terminal": {"backend": "worker_ssh"}, "plugins": {"enabled": ["worker-ssh"]}}
    s = dataclasses.replace(S, groups={"sales": {"plugins": {"isolation": "host"}}}, overrides={"alice": worker})
    with pytest.raises(SettingsError, match="alice.*plugins.isolation"):
        instances.set_group(s, reg, "alice", "sales")
    assert not alice.group and not restarted
    alice.group = "sales"   # the same conflict after editing the files by hand
    with pytest.raises(SettingsError, match="alice.*plugins.isolation"):
        apply.apply(s)
    assert not restarted


def test_a_worker_does_not_get_instructions_to_read_the_containers_mail_config(server, incus):
    reg, _ = server
    reg.instances["alice"] = Instance("alice", 9120, "local", state="active", group="worker", frontend="webui",
                                      mailbox="alice@example.org")
    incus.containers["alice"] = {"state": "RUNNING", "devices": {}}
    worker = {"terminal": {"backend": "worker_ssh"}, "plugins": {"enabled": ["worker-ssh"]},
              "agent": {"environment_hint": "Office hours: 9-17."}}
    apply.apply(dataclasses.replace(LOCKED, groups={"worker": worker}))
    config = yaml.safe_load((host.POLICIES / "alice/config.yaml").read_text())
    assert config["agent"]["environment_hint"] == f"{render.WORKER_HINT}\n\nOffice hours: 9-17."
    assert config["plugins"]["enabled"] == ["worker-ssh"]   # WebUI has no lock


def test_the_model_lock_adds_only_the_worker_plugin_and_does_not_hand_it_over_on_unlock(server, incus):
    reg, _ = server
    alice = Instance("alice", 9120, "local", state="active", group="worker")
    reg.instances["alice"] = alice
    incus.containers["alice"] = {"state": "RUNNING", "devices": {}}
    worker = {"terminal": {"backend": "worker_ssh"}, "plugins": {"enabled": ["worker-ssh", "extra", "hermes-3310"]}}
    s = dataclasses.replace(LOCKED, groups={"worker": worker})
    apply.apply(s)
    policy = host.POLICIES / "alice/config.yaml"
    plugins = yaml.safe_load(policy.read_text())["plugins"]
    assert plugins == {"enabled": ["model-guard", *json.loads(LOCKS_PLUGINS["plugins.enabled"]), "worker-ssh"],
                       "disabled": []}

    # Leaving the group and lifting the lock in one apply must not copy worker-ssh into the user's config.
    alice.group = ""
    apply.apply(S)
    assert incus.containers["alice"]["hermes_config"]["plugins.enabled"] == LOCKS_PLUGINS["plugins.enabled"]
    assert host.policy_current(S, "alice")


def test_members_of_a_group_get_its_settings_after_losing_their_own(server, incus):
    reg, restarted = server
    reg.instances.update(alice=Instance("alice", 9120, "local", state="active", group="sales"),
                         bob=Instance("bob", 9121, "local", state="active"))
    for name in reg.instances:
        incus.containers[name] = {"state": "RUNNING", "devices": {},
                                  "hermes_config": {"display.language": "en", "display.skin": "mono"}}
    sales = {"display": {"language": "cs"}, "mcp_servers": {"github": {"command": "npx"}}}
    s = dataclasses.replace(S, groups={"sales": sales})
    apply.apply(s)
    assert host.policy_current(dataclasses.replace(s, hermes=sales), "alice") and host.policy_current(s, "bob")
    # Hermes refuses to unset them once pinned, and drops them from a config it saves anyway.
    assert incus.containers["alice"]["hermes_config"] == {"display.skin": "mono"}
    assert incus.containers["bob"]["hermes_config"] == {"display.language": "en", "display.skin": "mono"}
    assert incus.ran("hermes config unset mcp_servers.github.command")
    assert restarted == ["alice", "bob"]


def test_a_member_of_a_missing_group_stops_apply_before_any_change(server, incus, monkeypatch):
    reg, restarted = server
    reg.instances["alice"] = Instance("alice", 9120, "local", state="pending", group="sales")
    reg.instances["bob"] = Instance("bob", 9121, "local", state="disabled", group="support")   # left alone
    changed = []
    monkeypatch.setattr(host, "firewall", lambda s, reg: changed.append("firewall"))
    with pytest.raises(CommandError, match="alice is in the group sales, but .*groups/sales.toml is missing"):
        apply.apply(dataclasses.replace(S, groups={"support": {}}))
    assert changed == [] and not host.POLICIES.exists()


def test_without_a_terminal_apply_does_all_but_install_the_dashboard(server, incus, monkeypatch, capsys):
    reg, restarted = server
    reg.instances["alice"] = Instance("alice", 9120, "local", state="active")
    incus.containers["alice"] = {"state": "RUNNING", "devices": {}}
    monkeypatch.setattr(dashboard, "run", incus.run)   # Incus's metrics are off, no package installed
    monkeypatch.setattr(dashboard.sys, "stdin", io.StringIO())   # e.g. the nightly update's install.sh
    apply.apply(dataclasses.replace(S, dashboard_enabled=True))
    assert "Run on a terminal: thinny config apply" in capsys.readouterr().err
    assert not incus.ran("apt-get") and not incus.ran("incus config set")
    assert host.policy_current(S, "alice") and restarted == ["alice"]


@pytest.fixture
def bare_setup(monkeypatch):
    """setup without apply, instances or ufw."""
    monkeypatch.setattr(apply, "apply", lambda s: None)
    monkeypatch.setattr(Registry, "load", classmethod(lambda cls, path=None: Registry()))
    monkeypatch.setattr(host.shutil, "which", lambda cmd: None)
    monkeypatch.delenv("SUDO_USER", raising=False)


@pytest.mark.parametrize("tunnel_port, hint", [(0, False), (8080, True)])
def test_setup_ends_with_where_the_tunnel_goes(bare_setup, capsys, tunnel_port, hint):
    apply.setup(dataclasses.replace(S, tunnel_port=tunnel_port))
    assert ("Point your tunnel at http://127.0.0.1:8080" in capsys.readouterr().out) == hint


@pytest.fixture
def ufw(bare_setup, tmp_path, monkeypatch):
    """ufw on a server with 192.168.1.191/24 and 10.0.0.5/32: the test writes its ufw.conf and the rules
    `ufw show added` lists."""
    monkeypatch.setattr(host.shutil, "which", lambda cmd: f"/usr/sbin/{cmd}")
    monkeypatch.setattr(host, "UFW_CONF", tmp_path / "ufw.conf")
    rules = []

    def run(cmd, **kw):
        if cmd[:5] == ["ip", "-o", "addr", "show", "to"]:
            address = {"192.168.1.191": "192.168.1.191/24", "10.0.0.5": "10.0.0.5/32"}.get(cmd[5])
            return subprocess.CompletedProcess(cmd, 0, f"2: eth0    inet {address} scope global eth0\n" if address else "", "")
        if cmd != ["ufw", "show", "added"]:
            return subprocess.CompletedProcess(cmd, 1, "", "")
        added = "\n".join(["Added user rules (see 'ufw status' for running firewall):", *(rules or ["(None)"])])
        return subprocess.CompletedProcess(cmd, 0, added + "\n", "")
    monkeypatch.setattr(host, "run", run)
    return rules


LAN = dataclasses.replace(S, access_default="lan", lan_address="192.168.1.191")
OFFICE = ["ufw allow from 192.168.1.0/24 to any port 9120:9199 proto tcp",
          "ufw allow from 192.168.1.0/24 to any port 80 proto tcp"]


@pytest.mark.parametrize("enabled, rules, hint", [
    ("no", [], False),
    ("yes", [], True),
    ("yes", ["ufw allow 22/tcp"], True),
    ("yes", ["ufw allow 22/tcp", "ufw route allow in on thinny-+"], False),
    ("yes", ["ufw route allow in on thinny-+ comment 'Incus containers'"], False),
])
def test_setup_tells_the_admin_when_ufw_lacks_the_containers_forward_rule(ufw, capsys, enabled, rules, hint):
    host.UFW_CONF.write_text(f"# Set to yes to start on boot.\nENABLED={enabled}\n\nLOGLEVEL=low\n")
    ufw.extend(rules)
    apply.setup(S)
    out = capsys.readouterr().out
    assert ("ufw route allow in on thinny-+" in out) == hint
    assert out.endswith("Ready. Add instances with: thinny instance add <name>\n")


def test_setup_skips_the_ufw_hints_while_ufw_waits_for_its_lock(ufw, capsys, monkeypatch):
    host.UFW_CONF.write_text("ENABLED=yes\n")
    answer = host.run

    def waiting(cmd, **kw):   # an admin's `ufw delete` holds ufw's lock while it asks to confirm
        if cmd[0] != "ufw":
            return answer(cmd, **kw)
        raise CommandError(f"{' '.join(cmd)}: timed out after 30 s")
    monkeypatch.setattr(host, "run", waiting)
    apply.setup(LAN)
    assert capsys.readouterr().out == "Ready. Add instances with: thinny instance add <name>\n"


@pytest.mark.parametrize("sudo_user, command", [(None, "ufw"), ("admin", "sudo ufw")])
def test_the_ufw_hint_has_sudo_when_the_admin_used_it(ufw, capsys, monkeypatch, sudo_user, command):
    host.UFW_CONF.write_text("ENABLED=yes\n")
    if sudo_user:
        monkeypatch.setenv("SUDO_USER", sudo_user)
    apply.setup(S)
    assert f"(see README, Prerequisites). Run: {command} route allow in on thinny-+\n" in capsys.readouterr().out


@pytest.mark.parametrize("enabled, rules, hint", [
    ("no", [], []),
    ("yes", [], OFFICE),
    ("yes", [OFFICE[1]], OFFICE[:1]),
    ("yes", [OFFICE[0], f"{OFFICE[1]} comment 'root certificate'"], []),
])
def test_setup_tells_the_admin_when_ufw_keeps_office_pcs_out(ufw, capsys, enabled, rules, hint):
    host.UFW_CONF.write_text(f"ENABLED={enabled}\n")
    ufw.extend([host.UFW_FORWARD, *rules])
    apply.setup(LAN)
    out = capsys.readouterr().out
    assert [rule for rule in OFFICE if f"\n  {rule}\n" in out] == hint
    assert out.endswith("Ready. Add instances with: thinny instance add <name>\n")


@pytest.mark.parametrize("default, instance, hint", [
    ("lan", None, True),
    ("tailscale", Instance("alice", 9120, "lan", state="active"), True),
    ("tailscale", Instance("alice", 9120, "lan", state="disabled"), False),
    ("tailscale", Instance("alice", 9120, "tailscale", state="active"), False),
])
def test_the_office_hint_comes_only_with_lan_access_in_use(ufw, capsys, monkeypatch, default, instance, hint):
    host.UFW_CONF.write_text("ENABLED=yes\n")
    ufw.append(host.UFW_FORWARD)
    reg = Registry({instance.name: instance} if instance else {})
    monkeypatch.setattr(Registry, "load", classmethod(lambda cls, path=None: reg))
    apply.setup(dataclasses.replace(LAN, access_default=default))
    assert (OFFICE[0] in capsys.readouterr().out) == hint


def test_the_office_hint_has_the_configured_ports_and_sudo(ufw, capsys, monkeypatch):
    host.UFW_CONF.write_text("ENABLED=yes\n")
    ufw.append(host.UFW_FORWARD)
    monkeypatch.setenv("SUDO_USER", "admin")
    apply.setup(dataclasses.replace(LAN, port_range=(9200, 9249)))
    assert capsys.readouterr().out == (
        "ufw blocks office PCs, so they cannot open the Webapps or get the root certificate (see README, "
        "Prerequisites). Run:\n"
        "  sudo ufw allow from 192.168.1.0/24 to any port 9200:9249 proto tcp\n"
        "  sudo ufw allow from 192.168.1.0/24 to any port 80 proto tcp\n"
        "Ready. Add instances with: thinny instance add <name>\n")


def test_the_office_hint_opens_the_dashboard_on_the_lan_too(ufw, capsys):
    host.UFW_CONF.write_text("ENABLED=yes\n")
    ufw.append(host.UFW_FORWARD)
    host.DASHBOARD_STATE.write_text("9200 lan\n")
    apply.setup(dataclasses.replace(LAN, access_default="tailscale"))   # no instance on the LAN
    assert "\n  ufw allow from 192.168.1.0/24 to any port 9200 proto tcp\n" in capsys.readouterr().out


# On no interface (Caddy cannot bind it either), or on one with no network around it
@pytest.mark.parametrize("lan_address", ["10.0.0.9", "10.0.0.5"])
def test_setup_names_no_office_network_it_cannot_find(ufw, capsys, lan_address):
    host.UFW_CONF.write_text("ENABLED=yes\n")
    ufw.append(host.UFW_FORWARD)
    apply.setup(dataclasses.replace(LAN, lan_address=lan_address))
    assert capsys.readouterr().out == "Ready. Add instances with: thinny instance add <name>\n"
