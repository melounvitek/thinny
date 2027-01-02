"""Run the timer's actual CLI and guest discovery against isolated profile homes and fake Incus."""

import json
import shutil
import subprocess
import sys

import pytest
from test_instances import S, incus  # noqa: F401
from test_pbx import ALICE, SHARING, clients, server  # noqa: F401

from thinny import cli, instances, pbx, render, system, update
from thinny.registry import Registry
from thinny.system import CommandError


@pytest.fixture
def homes(clients, incus, monkeypatch, tmp_path):
    reg, _ = clients
    root = tmp_path / "alice"
    root.mkdir()
    original = incus.answer
    files = incus.containers["alice"]["files"]
    monkeypatch.setattr(cli.os, "geteuid", lambda: 0)
    monkeypatch.setattr(cli, "load", lambda: S)
    monkeypatch.setattr(Registry, "load", classmethod(lambda cls: reg))
    monkeypatch.setattr(system, "LOCK_FILE", tmp_path / "lock")
    monkeypatch.setattr(update, "POOL_ACTIVE", tmp_path / "busy")
    monkeypatch.setattr(update, "UNFINISHED", tmp_path / "update")

    def answer(cmd, input=None):
        if "-c" in cmd and "profile.yaml" in cmd[-2]:
            home = tmp_path / cmd[2]
            home.mkdir(exist_ok=True)
            checkout = home / "hermes-agent"
            checkout.mkdir(exist_ok=True)
            (checkout / "hermes_yaml.py").write_text("from yaml import safe_load\n")
            result = subprocess.run([sys.executable, "-I", "-c", cmd[-2], home], capture_output=True, text=True)
            return result.stdout, result.returncode
        if cmd[-1] == "core show channels count":
            return f"{getattr(incus, 'channels', 0)} active channels\n", 0
        if cmd[-1].endswith("/cert.pem") and cmd[-2] == "cat":
            return "public certificate\n", 0
        if "hermes" in cmd and cmd[cmd.index("hermes") + 1] == "-p":
            profile, *args = cmd[cmd.index("hermes") + 2:]
            if profile != "default":
                path = f"/home/alice/.hermes/profiles/{profile}/"
                if args[:2] == ["plugins", "install"]:
                    assert args[2:5] == [pbx.REPO, "--ref", pbx.PIN]
                    files[path + "plugins/hermes-3310/plugin.yaml"] = "name: hermes-3310"
                    files[path + "plugins/.install-metadata.json"] = json.dumps({
                        "hermes-3310": {"source": pbx.REPO, "revision": pbx.PIN, "pinned": True}})
                if args[:2] == ["plugins", "list"]:
                    return '[{"name":"hermes-3310","status":"enabled"}]', 0
                return "", 0
        return original(cmd, input)

    monkeypatch.setattr(incus, "answer", answer)

    def create(profile="qwen", display="Work"):
        home = root / "profiles" / profile
        home.mkdir(parents=True, exist_ok=True)
        (home / "profile.yaml").write_text(json.dumps({"display_name": display}))
        (home / "config.yaml").write_text("model: qwen\n")
        (home / ".env").write_text("OWN_KEY=private\n")
        files.setdefault(f"/home/alice/.hermes/profiles/{profile}/.env", "OWN_KEY=private\n")
        return home
    return create


def tick():
    assert cli.main(["pbx-profiles"]) == 0


def test_timer_adds_a_third_choice_and_inherits_only_phone_settings(clients, homes, incus, capsys):
    reg, deployments = clients
    pbx.connect(S, reg, "alice", ALICE, menu_label="Alice")
    pbx.connect(S, reg, "bob-b", SHARING, menu_label="Bob")
    tick()
    before = deployments[-1]
    default = instances.env_values("alice")
    homes()
    incus.calls.clear()
    tick()
    env = instances.env_values("alice", profile="qwen")
    identity = env["PHONE_PBX_INSTANCE"]
    assert deployments[-1]["instances"] == before["instances"] | {
        identity: before["instances"]["alice"] | {"menu_label": "Work"}}
    assert deployments[-1]["tokens"] == before["tokens"] | {"PBX_TOKEN_" + identity: env["PHONE_PBX_TOKEN"]}
    assert len(set(deployments[-1]["tokens"].values())) == 3
    assert instances.env_values("alice") == default
    for key in ("PHONE_PIN", "PHONE_ALLOWED_CALLERS", "PHONE_HOME_NUMBER", "PHONE_PBX_URL"):
        assert env[key] == default[key]
    assert env["OWN_KEY"] == "private" and "VOICE_TOOLS_OPENAI_KEY" not in env
    assert env["PHONE_PBX_CA_FILE"] == "/home/alice/.hermes/profiles/qwen/pbx.crt"
    assert incus.ran("hermes -p qwen plugins install") and incus.ran("hermes -p qwen config set platforms.phone.enabled true")
    assert pbx.status(reg) == 0
    report = repr(capsys.readouterr()) + repr(incus.calls) + system.LOG_FILE.read_text() + repr(reg.get("alice"))
    assert "qwen" in report and env["PHONE_PIN"] not in report and env["PHONE_PBX_TOKEN"] not in report
    assert env["PHONE_PIN"] not in repr(deployments)
    count = len(deployments)
    incus.calls.clear()
    tick()
    assert len(deployments) == count and not incus.ran("gateway restart") and not incus.ran("plugins install")

    pbx.connect(S, reg, "alice", {"PHONE_PIN": "098761", "PHONE_ALLOWED_CALLERS": "420777000444", "PHONE_HOME_NUMBER": ""})
    changed = instances.env_values("alice", profile="qwen")
    assert changed == env | {"PHONE_PIN": "098761", "PHONE_ALLOWED_CALLERS": "420777000444", "PHONE_HOME_NUMBER": ""}
    assert deployments[-1]["instances"][identity]["allowed_callers"] == ["420777000444"]
    instances.set_env("alice", {"PHONE_PIN": "012345"})
    tick()
    assert instances.env_values("alice", profile="qwen")["PHONE_PIN"] == "012345"


def test_existing_profile_opt_out_reenable_deletion_and_parent_disconnect(clients, homes, incus):
    reg, deployments = clients
    home = homes()
    tick()
    assert not incus.ran("hermes -p qwen")
    pbx.connect(S, reg, "alice", ALICE)
    tick()
    initial = instances.env_values("alice", profile="qwen")
    assert len(deployments[-1]["instances"]) == 2
    assert cli.main(["pbx", "disconnect", "alice", "--profile", "qwen"]) == 0
    tick()
    assert list(deployments[-1]["instances"]) == ["alice"]
    assert instances.env_values("alice", profile="qwen") == {"OWN_KEY": "private"}
    assert cli.main(["pbx", "connect", "alice", "--profile", "qwen"]) == 0
    tick()
    new = instances.env_values("alice", profile="qwen")
    assert initial["PHONE_PBX_TOKEN"] != new["PHONE_PBX_TOKEN"]
    assert initial["PHONE_PBX_INSTANCE"] == new["PHONE_PBX_INSTANCE"]
    shutil.rmtree(home)
    tick()
    assert list(deployments[-1]["instances"]) == ["alice"] and not reg.get("alice").pbx_profiles
    homes()
    tick()
    pbx.disconnect(S, reg, "alice")
    tick()
    assert not deployments[-1]["instances"] and not reg.get("alice").pbx_profiles
    assert instances.env_values("alice", profile="qwen") == {"OWN_KEY": "private"}


def test_active_calls_defer_a_new_profile_even_without_a_config_file(clients, homes, incus):
    reg, deployments = clients
    pbx.connect(S, reg, "alice", ALICE)
    home = homes()
    (home / "config.yaml").unlink()
    (home / "profile.yaml").unlink()
    (home / "SOUL.md").write_text("Hello")
    incus.channels = 2
    tick()
    assert len(deployments) == 2 and not incus.ran("hermes -p qwen plugins install")
    incus.channels = 0
    tick()
    assert len(deployments[-1]["instances"]) == 2


def test_last_profile_removal_keeps_the_public_default_name_for_other_callers(clients, homes):
    reg, deployments = clients
    home = homes()
    (home.parent.parent / "profile.yaml").write_text('display_name: Jana\n')
    pbx.connect(S, reg, "alice", ALICE)
    tick()
    pbx.connect(S, reg, "bob-b", SHARING, menu_label="Bob")
    shutil.rmtree(home)
    tick()
    assert {name: p["menu_label"] for name, p in deployments[-1]["instances"].items()} == {"alice": "Jana", "bob-b": "Bob"}


def test_a_bad_sibling_does_not_prevent_pin_changes_or_deletions(clients, homes, incus):
    reg, deployments = clients
    pbx.connect(S, reg, "alice", ALICE)
    homes()
    removed = homes("former")
    tick()
    shutil.rmtree(removed)
    homes("broken")
    files = incus.containers["alice"]["files"]
    files["/home/alice/.hermes/profiles/broken/.env"] = "SIP_PASSWORD=another-line\n"
    instances.set_env("alice", {"PHONE_PIN": "098761"})
    assert cli.main(["pbx-profiles"]) == 1
    assert instances.env_values("alice", profile="qwen")["PHONE_PIN"] == "098761"
    assert len(deployments[-1]["instances"]) == 2 and list(reg.get("alice").pbx_profiles) == ["qwen"]


def test_partial_cleanup_retries_without_restoring_revoked_tokens(clients, homes, incus, monkeypatch):
    reg, deployments = clients
    pbx.connect(S, reg, "alice", ALICE)
    homes()
    homes("work")
    tick()
    original = incus.answer

    def fail(cmd, input=None):
        if "qwen" in cmd and "set" in cmd:
            return "", 1
        return original(cmd, input)

    with monkeypatch.context() as patch:
        patch.setattr(incus, "answer", fail)
        with pytest.raises(CommandError):
            pbx.disconnect(S, reg, "alice")
        assert not deployments[-1]["tokens"]
        assert "PHONE_PIN" not in instances.env_values("alice", profile="work")
    pbx.disconnect(S, reg, "alice")
    assert "PHONE_PIN" not in instances.env_values("alice", profile="qwen")


def test_revoked_siblings_cleanup_cannot_block_a_pin_change(clients, homes, incus, monkeypatch):
    reg, deployments = clients
    pbx.connect(S, reg, "alice", ALICE)
    homes()
    tick()
    original = incus.answer

    def fail(cmd, input=None):
        if "qwen" in cmd and "set" in cmd:
            return "", 1
        return original(cmd, input)

    monkeypatch.setattr(incus, "answer", fail)
    assert cli.main(["pbx", "disconnect", "alice", "--profile", "qwen"]) == 1
    assert list(deployments[-1]["instances"]) == ["alice"]
    pbx.connect(S, reg, "alice", ALICE | {"PHONE_PIN": "098761"})
    assert instances.env_values("alice")["PHONE_PIN"] == "098761"


def test_bot_titles_precede_display_names_and_follow_renames(clients, homes):
    reg, deployments = clients
    pbx.connect(S, reg, "alice", ALICE)
    home = homes()
    default = home.parent.parent / "profile.yaml"
    default.write_text("display_name: Alice\nui_meta:\n  hermes-bots:\n    title: Jana\n")
    profile = home / "profile.yaml"
    profile.write_text("ui_meta:\n  hermes-bots:\n    title: LocalLLM\n")
    identity = pbx.route_id("alice", "qwen")

    def labels():
        tick()
        return {name: route["menu_label"] for name, route in deployments[-1]["instances"].items()}

    assert labels() == {"alice": "Jana", identity: "LocalLLM"}
    profile.write_text("display_name: Office\nui_meta:\n  hermes-bots:\n    title: Renamed\n")
    assert labels()[identity] == "Renamed"
    default.write_text("display_name: Alice\nui_meta: {hermes-bots: {title: 'Bad 123'}}\n")
    profile.write_text("display_name: Office\nui_meta: {hermes-bots: {title: 'aLiCe'}}\n")
    assert labels() == {"alice": "Profil A", identity: "aLiCe"}
    default.write_text("display_name: Jana\nui_meta: {hermes-bots: {title: 'ALICE'}}\n")
    assert labels() == {"alice": "Jana", identity: "aLiCe"}
    default.write_text("ui_meta: []\ndisplay_name: Alice\n")
    profile.write_text("ui_meta: {hermes-bots: {title: [private]}}\ndisplay_name: 'name@private'\n")
    assert labels() == {"alice": "Alice", identity: "Profil A"}
    profile.unlink()
    assert labels() == {"alice": "Alice", identity: "Profil A"}


def test_named_menu_override_is_label_only_and_clears_to_latest_title(clients, homes, incus, monkeypatch):
    reg, deployments = clients
    pbx.connect(S, reg, "alice", ALICE, menu_label="Alice-A")
    home = homes()
    (home.parent.parent / "profile.yaml").write_text("ui_meta: {hermes-bots: {title: Other}}\n")
    (home / "profile.yaml").write_text("ui_meta: {hermes-bots: {title: LocalLLM}}\n")
    tick()
    initial = deployments[-1]
    identity = pbx.route_id("alice", "qwen")
    before = instances.env_values("alice", profile="qwen")
    args = ["pbx", "connect", "alice", "--profile", "qwen"]
    saved = []
    monkeypatch.setattr(Registry, "save", lambda self: saved.append(
        self.get("alice").pbx_profiles.get("qwen", {}).get("label_override")))
    incus.calls.clear()
    incus.channels = 1
    assert cli.main([*args, "--menu-label", "Práce"]) == 1
    incus.channels = 0
    for invalid in ["aLiCe A", "Bad 123", "", "x" * 41]:
        assert cli.main([*args, "--menu-label", invalid]) == 1
    assert deployments[-1] == initial and not saved
    assert cli.main([*args, "--menu-label", "Práce"]) == 0
    assert saved == ["Práce"]
    assert deployments[-1]["instances"][identity]["menu_label"] == "Práce"
    (home / "profile.yaml").write_text("ui_meta: {hermes-bots: {title: Renamed}}\n")
    tick()
    assert deployments[-1]["instances"][identity]["menu_label"] == "Práce"
    assert saved[-1] == "Práce"
    assert cli.main([*args, "--clear-menu-label"]) == 0
    assert saved[-1] is None
    tick()
    assert deployments[-1]["instances"][identity]["menu_label"] == "Renamed"
    assert deployments[-1]["instances"]["alice"]["menu_label"] == "Alice-A"
    assert deployments[-1]["tokens"] == initial["tokens"]
    assert instances.env_values("alice", profile="qwen") == before
    assert not incus.ran("gateway restart") and not incus.ran("plugins install")
    assert cli.main(["pbx", "disconnect", "alice", "--profile", "qwen"]) == 0
    assert cli.main([*args, "--menu-label", "Work"]) == 1
    assert cli.main([*args, "--clear-menu-label"]) == 1
    tick()
    assert list(deployments[-1]["instances"]) == ["alice"]


def test_invalid_and_duplicate_display_names_and_menu_limit(clients, homes):
    reg, deployments = clients
    pbx.connect(S, reg, "alice", ALICE, menu_label="Alice")
    for i, label in enumerate(["Alice", "aLiCe", "Bad 123", "", "x" * 41, "Jana", "Jana", "Two Words", "Extra"]):
        homes(f"p{i}", label)
    tick()
    routes = deployments[-1]["instances"]
    labels = [r["menu_label"] for r in routes.values()]
    assert len(routes) == 9 and len({label.casefold().replace("-", " ") for label in labels}) == 9
    assert "Alice" in labels and "Jana" in labels and "Two Words" in labels
    for label in labels:
        pbx.route({}, ALICE, label)
    tick()
    assert deployments[-1]["instances"] == routes
    homes("p1", "Renamed")
    tick()
    assert deployments[-1]["instances"][pbx.route_id("alice", "p1")]["menu_label"] == "Renamed"


def test_preemptive_opt_out_and_disable_are_not_undone_by_timer(clients, homes):
    reg, deployments = clients
    pbx.connect(S, reg, "alice", ALICE)
    assert cli.main(["pbx", "disconnect", "alice", "--profile", "qwen"]) == 0
    homes()
    homes("other")
    tick()
    assert list(reg.get("alice").pbx_profiles) == ["other"]
    instances.disable(S, reg, "alice")
    tick()
    assert not deployments[-1]["instances"] and not reg.get("alice").pbx_profiles


@pytest.mark.parametrize("problem", ["symlink", "invalid", "plugin", "server", "collision"])
def test_unsafe_or_failed_discovery_never_replaces_service(clients, homes, incus, monkeypatch, problem):
    reg, deployments = clients
    pbx.connect(S, reg, "alice", ALICE, menu_label="Alice")
    home = homes()
    tick()
    before = deployments[-1]
    original = incus.answer
    homes("other", "Other")
    if problem == "symlink":
        home.parent.rename(home.parent.parent / "elsewhere")
        home.parent.symlink_to(home.parent.parent / "elsewhere")
    if problem == "collision":
        previous = pbx.route_id
        monkeypatch.setattr(pbx, "route_id", lambda n, p: "alice" if p == "other" else previous(n, p))

    def fail(cmd, input=None):
        if problem == "invalid" and "profile.yaml" in cmd[-2]:
            return '{"../default":"Invalid"}', 0
        if problem == "plugin" and "install" in cmd and "other" in cmd:
            return "guest-secret", 1
        if problem == "server" and cmd[-1] == pbx.INSTALLER:
            return "guest-secret", 1
        return original(cmd, input)

    monkeypatch.setattr(incus, "answer", fail)
    assert cli.main(["pbx-profiles"]) == 1
    assert deployments[-1] == before and list(reg.get("alice").pbx_profiles) == ["qwen"]
    assert "PHONE_PBX_TOKEN" not in instances.env_values("alice", profile="other")
    assert "guest-secret" not in system.LOG_FILE.read_text()
    assert "thinny-9120" in render.firewall("eth0", [], reg)
