import json
import os
import subprocess
import urllib.request

import pytest
from test_dashboard import dashboard_files
from test_mail import TOKEN, Purelymail

from thinny import cli, dashboard, host, instances, proxy, render, settings, system, telegram, uninstall, update
from thinny.registry import Instance, Registry
from thinny.system import CommandError

UNITS = ("thinny-update.service", "thinny-update.timer", "thinny-trace.service", "thinny-firewall.service",
         "thinny-firewall.timer", "thinny-pbx-profiles.service", "thinny-pbx-profiles.timer", "incus.service.d/thinny.conf")


def write(path, text="x"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def thinny_files():
    """thinny's files on the fake server that are still there."""
    paths = [settings.CONFIG_TOML.parent, host.MANAGED, system.STATE_DIR, system.LOG_FILE, host.SYSCTL_FILE,
             *(host.SYSTEMD / unit for unit in UNITS), host.SYSTEMD / "incus.service.d", host.CADDYFILE,
             uninstall.SUDOERS, uninstall.CLONE, uninstall.LIB, uninstall.COMMAND, uninstall.COMPLETION,
             update.SELF_UPDATE_LOCK, system.LOCK_FILE, telegram.LOCK]
    return [path for path in paths if os.path.lexists(path)]


class Server:
    """Plays Incus, Tailscale and nft; records every command and thinny's files that were there when it ran.
    A command starting with a key of `fails` gets its (output, exit code)."""

    def __init__(self):
        self.calls, self.files = [], []
        self.fails = {}
        self.containers = {"alice": "RUNNING", "bob": "STOPPED", "carol": "RUNNING"}
        self.profile = self.table = True
        # The admin's own, and each instance's: dave's add stopped after it.
        self.pools = {"default", "thinny-alice", "thinny-bob", "thinny-carol", "thinny-dave"}
        self.tailscale = {"BackendState": "Running"}
        self.served = {9120, 9121}
        self.answers = ["office-server"]

    def run(self, cmd, *, check=True, **kw):
        self.calls.append(" ".join(cmd))
        self.files.append(thinny_files())
        failing = [answer for prefix, answer in self.fails.items() if self.calls[-1].startswith(prefix)]
        out, code = failing[0] if failing else self.answer(cmd)
        if check and code:
            raise CommandError(f"{' '.join(cmd)} -> exit {code}")
        return subprocess.CompletedProcess(cmd, code, out, "")

    def answer(self, cmd):
        if cmd[:2] == ["incus", "list"]:
            state = self.containers.get(cmd[-1].strip("^$"))
            return (state + "\n" if state else ""), 0
        if cmd[:3] == ["incus", "delete", "--force"]:
            del self.containers[cmd[3]]
        elif cmd[:3] == ["incus", "profile", "list"]:
            assert cmd[3:] == ["--format", "json"]
            profiles = ["default", "thinny-instance-other"] + ["thinny-instance"] * self.profile
            return json.dumps([{"name": name} for name in profiles]), 0
        elif cmd[:3] == ["incus", "profile", "delete"]:
            self.profile = False
        elif cmd[:3] == ["incus", "storage", "list"]:   # as JSON
            return json.dumps([{"name": pool, "config": {"size": "30GiB"}} for pool in sorted(self.pools)]), 0
        elif cmd[:3] == ["incus", "storage", "delete"]:
            self.pools.remove(cmd[3])
        elif cmd[:3] == ["tailscale", "serve", "status"]:
            if not self.served:
                return "{}\n", 0
            return json.dumps({"TCP": {str(port): {"HTTPS": True} for port in self.served}}), 0
        elif cmd[:2] == ["tailscale", "serve"]:
            self.served.discard(int(cmd[2].removeprefix("--https=")))
        elif cmd[:3] == ["nft", "list", "tables"]:
            return "table inet filter\n" + "table inet thinny\n" * self.table, 0
        elif cmd[:2] == ["nft", "delete"]:
            self.table = False
        return "", 0

    def index(self, prefix):
        """Position of the first command starting with `prefix`."""
        return next(i for i, call in enumerate(self.calls) if call.startswith(prefix))

    def input(self, prompt=""):
        if not self.answers:
            raise EOFError
        return self.answers.pop(0)


@pytest.fixture
def server(tmp_path, monkeypatch):
    """thinny installed by bin/install on the server office-server, on a terminal, with an instance in each
    state: carol's add stopped after creating her container, dave's before."""
    srv = Server()
    for module in (system, instances, host, dashboard, proxy):
        monkeypatch.setattr(module, "run", srv.run)
    monkeypatch.setattr(host, "tailscale_status", lambda: srv.tailscale)
    monkeypatch.setattr(settings, "CONFIG_TOML", write(tmp_path / "etc/thinny/config.toml"))
    monkeypatch.setattr(settings, "SECRETS_ENV", settings.CONFIG_TOML.parent / "secrets.env")
    write(tmp_path / "etc/thinny/thinny.nft")
    monkeypatch.setattr(host, "MANAGED", write(tmp_path / "etc/hermes/config.yaml").parent)
    monkeypatch.setattr(system, "STATE_DIR", tmp_path / "var/lib/thinny")
    Registry({"alice": Instance("alice", 9120, "lan", state="active"),
              "bob": Instance("bob", 9121, "tailscale", state="disabled"),
              "carol": Instance("carol", 9122, "local"),
              "dave": Instance("dave", 9123, "local")}).save(system.STATE_DIR / "instances.json")
    load = Registry.load
    monkeypatch.setattr(Registry, "load", classmethod(lambda cls, path=None: load(system.STATE_DIR / "instances.json")))
    monkeypatch.setattr(system, "LOG_FILE", write(tmp_path / "var/log/thinny.log"))
    monkeypatch.setattr(host, "SYSCTL_FILE", write(tmp_path / "etc/sysctl.d/90-thinny.conf"))
    monkeypatch.setattr(host, "DASHBOARD_STATE", system.STATE_DIR / "dashboard")
    dashboard_files(tmp_path, monkeypatch)
    monkeypatch.setattr(host, "SYSTEMD", tmp_path / "etc/systemd/system")
    for unit in UNITS:
        write(host.SYSTEMD / unit)
    monkeypatch.setattr(host, "CADDYFILE", write(tmp_path / "etc/caddy/Caddyfile", f"# {render.HEADER}\n"))
    monkeypatch.setattr(uninstall, "SUDOERS", write(tmp_path / "etc/sudoers.d/thinny-checks"))
    monkeypatch.setattr(uninstall, "CLONE", write(tmp_path / "usr/local/src/thinny/install.sh").parent)
    monkeypatch.setattr(uninstall, "LIB", write(tmp_path / "usr/local/lib/thinny/bin/thinny").parent.parent)
    write(uninstall.LIB / "source", f"{uninstall.CLONE}\n")
    monkeypatch.setattr(uninstall, "COMMAND", tmp_path / "usr/local/sbin/thinny")
    uninstall.COMMAND.parent.mkdir(parents=True)
    uninstall.COMMAND.symlink_to(uninstall.LIB / "bin/thinny")
    monkeypatch.setattr(uninstall, "COMPLETION", tmp_path / "usr/share/bash-completion/completions/thinny")
    uninstall.COMPLETION.parent.mkdir(parents=True)
    uninstall.COMPLETION.symlink_to(write(uninstall.LIB / "bin/thinny-completion.bash"))
    monkeypatch.setattr(host, "LIB", write(tmp_path / "checkout/thinny/cli.py").parent.parent)  # this code
    monkeypatch.setattr(update, "SELF_UPDATE_LOCK", write(tmp_path / "run/thinny-self-update.lock"))
    monkeypatch.setattr(system, "LOCK_FILE", write(tmp_path / "run/thinny.lock"))
    monkeypatch.setattr(telegram, "LOCK", write(tmp_path / "run/thinny-telegram.lock"))
    monkeypatch.setattr(cli.os, "geteuid", lambda: 0)
    monkeypatch.setattr(cli.sys, "stdin", type("Terminal", (), {"isatty": lambda self: True})())
    monkeypatch.setattr(uninstall.socket, "gethostname", lambda: "office-server")
    monkeypatch.setattr("builtins.input", srv.input)
    return srv


def test_uninstall_removes_proxy_and_sign_ins(server, monkeypatch):
    monkeypatch.setattr(host.shutil, "which", lambda name: f"/usr/bin/{name}")
    write(proxy.HOME / 'auth' / 'account.json')
    write(proxy.BIN / 'v8.1.39')
    write(proxy.STATE / 'upstream')
    write(host.PROXY_PUBLICATION, '8317 tailscale\n')
    server.served.add(8317)
    for unit in (proxy.GATE, proxy.SERVICE):
        write(host.SYSTEMD / f'{unit}.service')
    assert cli.main(['uninstall']) == 0
    for unit in (proxy.GATE, proxy.SERVICE):
        assert f'systemctl disable --now {unit}' in server.calls
        assert not (host.SYSTEMD / f'{unit}.service').exists()
    assert not server.served and not any(p.exists() for p in (proxy.STATE, proxy.HOME, proxy.BIN))


def test_uninstall_deletes_every_instance_and_everything_thinny_set_up(server, capsys):
    srv = server
    assert cli.main(["uninstall"]) == 0
    out = capsys.readouterr().out
    assert all(f"{name} ({state})" in out for name, state in
               (("alice", "active"), ("bob", "disabled"), ("carol", "pending"), ("dave", "pending")))
    assert srv.calls[:5] == ["systemctl disable --now thinny-update.timer", "systemctl stop thinny-update.service",
                            "systemctl disable --now thinny-trace.service",
                            # its check, a running one too, would load the table again
                            "systemctl disable --now thinny-firewall.timer", "systemctl stop thinny-firewall.service"]
    assert [c for c in srv.calls if c.startswith("incus delete")] == \
        ["incus delete --force alice", "incus delete --force bob", "incus delete --force carol"]
    assert srv.index("incus delete --force carol") < srv.index("incus storage delete thinny-alice")
    assert not srv.containers and not srv.profile and not srv.table
    assert srv.pools == {"default"}   # thinny's go, dave's too; the admin's stays
    assert not srv.served
    assert "systemctl disable --now caddy" in srv.calls
    # incus.service no longer loads the table when it goes
    reload = srv.index("systemctl daemon-reload")
    assert host.SYSTEMD / "incus.service.d/thinny.conf" not in srv.files[reload]
    assert reload < srv.index("nft delete table inet thinny")
    assert thinny_files() == []
    assert all(uninstall.LIB in files and uninstall.COMMAND in files for files in srv.files)  # a rerun can continue
    assert (host.LIB / "thinny/cli.py").exists()
    assert "apt purge" in out and "until the next reboot" in out


@pytest.mark.parametrize("token", [True, False])
def test_uninstall_deletes_the_instances_mailboxes_or_names_those_left(server, monkeypatch, capsys, token):
    if token:   # config.toml is not needed: the registry names the mailboxes
        write(settings.SECRETS_ENV, f"THINNY_PURELYMAIL_API_TOKEN={TOKEN}\n")
    path = system.STATE_DIR / "instances.json"
    reg = Registry.load()
    reg.get("alice").mailbox, reg.get("bob").mailbox = "alice@example.org", "bob@example.org"
    reg.save(path)
    purelymail = Purelymail()
    purelymail.users = {"alice@example.org": "a", "bob@example.org": "b"}
    purelymail.broken["deleteUser"] = "Service unavailable"   # alice's
    monkeypatch.setattr(urllib.request, "urlopen", purelymail.urlopen)
    assert cli.main(["uninstall"]) == 0
    out = capsys.readouterr().out
    assert "alice (active, mailbox alice@example.org)" in out and "bob (disabled, mailbox bob@example.org)" in out
    assert not server.containers and thinny_files() == []   # whatever Purelymail did
    left = "alice@example.org" if token else "alice@example.org, bob@example.org"
    assert f"  Mailboxes it could not delete stay in Purelymail: {left}\n" in out
    assert list(purelymail.users) == left.split(", ")


def test_uninstall_leaves_the_admins_own_mailboxes(server, monkeypatch, capsys):
    write(settings.SECRETS_ENV, f"THINNY_PURELYMAIL_API_TOKEN={TOKEN}\n")
    path = system.STATE_DIR / "instances.json"
    reg = Registry.load()
    reg.get("alice").mailbox, reg.get("alice").own_mailbox = "alice@example.org", True
    reg.save(path)
    purelymail = Purelymail()
    purelymail.users = {"alice@example.org": "a"}   # even at Purelymail
    monkeypatch.setattr(urllib.request, "urlopen", purelymail.urlopen)
    assert cli.main(["uninstall"]) == 0
    out = capsys.readouterr().out
    assert "alice (active, own mailbox alice@example.org, which stays)" in out
    assert purelymail.calls == [] and "Mailboxes it could not delete" not in out


def test_uninstall_takes_the_dashboard_back_and_leaves_its_packages(server, monkeypatch, capsys):
    srv = server
    monkeypatch.setattr(dashboard.shutil, "which", lambda name: f"/usr/bin/{name}")
    write(host.DASHBOARD_STATE, "9200 tailscale\n")
    for path in (dashboard.GRAFANA_SOURCE, dashboard.DISK_METRICS, host.SYSTEMD / "grafana-server.service.d/thinny.conf"):
        write(path)
    srv.served.add(9200)
    assert cli.main(["uninstall"]) == 0
    assert 9200 not in srv.served
    assert "systemctl mask --now prometheus.service prometheus-node-exporter.service grafana-server.service" \
        in srv.calls
    assert not any(path.exists() for path in (dashboard.GRAFANA_SOURCE, dashboard.DISK_METRICS,
                                                host.SYSTEMD / "grafana-server.service.d"))
    assert "Prometheus and Grafana stay installed, masked" in capsys.readouterr().out
    assert thinny_files() == []


def test_uninstall_waits_for_private_pbx_cleanup_even_without_the_guest(server, monkeypatch):
    reg = Registry.load()
    reg.pbx_id, reg.pbx_ip = "owned", "100.80.1.5"
    reg.save(system.STATE_DIR / "instances.json")
    assert cli.main(["uninstall"]) == 1
    assert server.containers and Registry.load().pbx_ip
    server.answers.append("office-server")
    server.tailscale["Self"] = {"TailscaleIPs": [reg.pbx_ip]}
    original = server.answer
    server.served.clear()
    serve = {"TCP": {"9443": {"TCPForward": "127.0.0.1:9443"}}}

    def answer(cmd):
        if cmd[:3] == ["tailscale", "serve", "status"]:
            return json.dumps(serve), 0
        if cmd == ["tailscale", "serve", "--tcp=9443", "off"]:
            serve.clear()
            return "", 0
        return original(cmd)

    monkeypatch.setattr(server, "answer", answer)
    assert cli.main(["uninstall"]) == 0 and not serve


def test_tailscale_stops_serving_only_the_instances_ports(server):
    srv = server
    srv.served = {443, 9121, 9123, 9150}   # bob's (disabled), dave's (pending) and two of the admin's
    assert cli.main(["uninstall"]) == 0
    assert srv.served == {443, 9150}


def test_an_install_that_stopped_before_setup_is_removed(server):
    srv = server
    for path in (settings.CONFIG_TOML, system.STATE_DIR / "instances.json", host.CADDYFILE,
                 *(host.SYSTEMD / unit for unit in UNITS)):
        path.unlink()
    srv.containers, srv.served, srv.table, srv.profile, srv.pools = {}, set(), False, False, set()
    assert cli.main(["uninstall"]) == 0
    assert srv.calls == ["tailscale serve status --json", "incus profile list --format json",
                         "incus storage list --format json", "systemctl daemon-reload", "nft list tables"]
    assert thinny_files() == []


def test_what_thinny_did_not_set_up_stays(server):
    srv = server
    host.CADDYFILE.write_text("thinny.example.com {\n\treverse_proxy 127.0.0.1:3000\n}\n")
    write(host.SYSTEMD / "incus.service.d/admin.conf")
    srv.tailscale = None
    assert cli.main(["uninstall"]) == 0
    assert host.CADDYFILE.exists() and (host.SYSTEMD / "incus.service.d/admin.conf").exists()
    assert not any("caddy" in c or c.startswith("tailscale") for c in srv.calls)


def test_a_clone_in_another_place_is_kept(server, tmp_path, capsys):
    clone = write(tmp_path / "home/admin/thinny/install.sh").parent
    (uninstall.LIB / "source").write_text(f"{clone}\n")
    assert cli.main(["uninstall"]) == 0
    assert clone.exists() and uninstall.CLONE.exists()
    assert str(clone) in capsys.readouterr().out


@pytest.mark.parametrize("terminal, answers", [(False, ["office-server"]), (True, ["yes"]), (True, [""]), (True, [])])
def test_nothing_is_removed_without_the_hostname_typed_on_a_terminal(server, monkeypatch, capsys, terminal, answers):
    srv = server
    if not terminal:
        monkeypatch.setattr(cli.sys, "stdin", type("Pipe", (), {"isatty": lambda self: False})())
    srv.answers = answers
    files = thinny_files()
    assert cli.main(["uninstall"]) == 1
    assert "nothing removed" in capsys.readouterr().err
    assert srv.calls == []
    assert thinny_files() == files
    assert srv.answers == answers * (not terminal)   # not even asked


@pytest.mark.parametrize("lock", ["self-update", "thinny"])
def test_nothing_is_removed_while_another_thinny_runs(server, lock):
    srv = server
    with system.lock(update.SELF_UPDATE_LOCK if lock == "self-update" else None):
        assert cli.main(["uninstall"]) == 1
    assert srv.calls == [] and srv.answers == ["office-server"]


@pytest.mark.parametrize("failing, answer", [
    ("systemctl disable --now thinny-update.timer", ("", 1)),
    ("systemctl disable --now thinny-firewall.timer", ("", 1)),
    ("tailscale serve status --json", ("", 1)),
    ("tailscale serve status --json", ("<html>", 0)),           # not JSON
    ("incus profile list", ("", 1)),
    ("incus profile list", ("", 0)),
    ("incus profile list", ('[{"name": "thinny-instance"}, {}]', 0)),
    ("incus profile delete thinny-instance", ("", 1)),         # e.g. a container of the admin's uses it
    ("incus storage list", ("", 1)),
    ("nft list tables", ("", 1)),
    ("nft delete table inet thinny", ("", 1)),
])
def test_a_rerun_continues_where_a_failed_uninstall_stopped(server, capsys, failing, answer):
    srv = server
    srv.fails = {failing: answer}
    assert cli.main(["uninstall"]) == 1
    assert failing in capsys.readouterr().err
    assert {settings.CONFIG_TOML.parent, system.STATE_DIR, uninstall.LIB, uninstall.COMMAND} <= set(thinny_files())

    srv.fails, srv.answers = {}, ["office-server"]
    assert cli.main(["uninstall"]) == 0
    assert len([c for c in srv.calls if c.startswith("incus delete")]) == 3
    assert thinny_files() == []
