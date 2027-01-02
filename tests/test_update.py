import dataclasses
import datetime as dt
import json
import re
import subprocess
import threading

import pytest

from thinny import host, instances, render, system, update
from thinny.registry import Instance, Registry
from thinny.settings import Settings
from thinny.system import CommandError

S = Settings(model="m1", allowed_models=("m1",), lan_address="10.0.0.5")


class Server:
    """All instances run v1 (commit c1), out long ago; v2 (commit c2) came out `age` hours ago, and v3 (c3)
    `v3_age` hours ago, if set. The same for WebUI: w1 (d1), w2 (d2) `webui_age` hours ago, w3 (d3) `w3_age`.
    Installs and gateway restarts are recorded instead of run; `broken` instances fail theirs."""

    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.calls = []
        self.release = ("v1", "c1")
        self.commits = {"alice": "c1", "bob": "c1", "carol": "c1"}
        self.age, self.v3_age = 72, None
        self.webui_release, self.webui_commits, self.webui_age, self.w3_age = ("w1", "d1"), {"bob": "d1"}, 72, None
        self.broken = set()
        self.stops_after_checkout = set()   # their installer moves the checkout, then fails
        self.minimal = []   # Thinny Minimal installs
        self.claude, self.claude_broken = [], set()   # Claude Code updates
        self.pruned, self.prune_broken = [], set()   # deletions of old cron sessions

    def status(self):
        return json.loads((self.tmp / "status.json").read_text())

    def install_hermes(self, s, name, commit, enable):
        if name in self.broken:
            raise CommandError(f"{name}: installer -> exit 1")
        self.calls.append(f"install {name} {commit}" + (" enable" if enable else ""))
        self.commits[name] = commit
        if name in self.stops_after_checkout:
            raise CommandError(f"{name}: hermes webapp --build-only -> exit 1")

    def install_webui(self, name, commit):
        if name in self.broken:
            raise CommandError(f"{name}: git fetch -> exit 128")
        self.calls.append(f"webui {name} {commit}")
        self.webui_commits[name] = commit

    def restart(self, s, inst):
        if inst.name in self.broken:
            raise CommandError(f"{inst.name}: gateway not active, Webapp HTTP 000")
        self.calls.append(f"restart {inst.name}")
        return True

    def as_user(self, name, cmd, **kw):
        if "thinny-minimal" in cmd:
            self.minimal.append(name)
            return
        if cmd[0] == "hermes":
            assert cmd == ["hermes", "sessions", "prune", "--source", "cron", "--older-than", "30", "--yes"]
            done, broken = self.pruned, self.prune_broken
        else:
            assert cmd == ["claude", "update"]
            done, broken = self.claude, self.claude_broken
        if name in broken:
            raise CommandError(f"{name}: {cmd[0]} -> exit 1")
        done.append(name)


@pytest.fixture
def server(tmp_path, monkeypatch):
    srv = Server(tmp_path)
    monkeypatch.setattr(system, "LOG_FILE", tmp_path / "thinny.log")
    monkeypatch.setattr(update, "STATUS_FILE", tmp_path / "status.json")
    monkeypatch.setattr(update, "UNFINISHED", tmp_path / "update-unfinished")
    monkeypatch.setattr(update, "POOL_ACTIVE", tmp_path / "pool-active")
    monkeypatch.setattr(update, "UNFINISHED_WEBUI", tmp_path / "update-unfinished-webui")
    monkeypatch.setattr(update, "REBOOT_REQUIRED", tmp_path / "reboot-required")
    monkeypatch.setattr(instances, "RESTART_PENDING", tmp_path / "restart-pending")
    webui = host.WEBUI_RELEASE_FILE

    def stable_releases(repo):
        ages = ({"w3": srv.w3_age, "w2": srv.webui_age, "w1": 500} if repo == host.WEBUI_REPO
                else {"v3": srv.v3_age, "v2": srv.age, "v1": 500})
        return [(tag, dt.datetime.now(dt.UTC) - dt.timedelta(hours=age)) for tag, age in ages.items() if age is not None]
    monkeypatch.setattr(host, "stable_releases", stable_releases)
    monkeypatch.setattr(host, "commit_of", lambda tag, repo=None: {
        "v1": "c1", "v2": "c2", "v3": "c3", "w1": "d1", "w2": "d2", "w3": "d3"}[tag])
    monkeypatch.setattr(host, "release", lambda path=None: srv.webui_release if path == webui else srv.release)
    monkeypatch.setattr(host, "write_release", lambda tag, commit, path=None: setattr(
        srv, "webui_release" if path == webui else "release", (tag, commit)))
    monkeypatch.setattr(instances, "installed_commit",
                        lambda name, webui=False: (srv.webui_commits if webui else srv.commits)[name])
    monkeypatch.setattr(instances, "install_hermes", srv.install_hermes)
    monkeypatch.setattr(instances, "install_webui", srv.install_webui)
    monkeypatch.setattr(instances, "ensure_packages", lambda name, resume, packages: srv.calls.append(f"packages {name}"))
    monkeypatch.setattr(instances, "ensure_account", lambda name, docker: srv.calls.append(f"account {name}"))
    monkeypatch.setattr(instances, "_gateway_up", srv.restart)
    monkeypatch.setattr(update, "as_user", srv.as_user)
    monkeypatch.setattr(instances, "as_user", srv.as_user)
    monkeypatch.setattr(Registry, "save", lambda self, path=None: None)
    return srv


def registry():
    """Every instance has the built-ins of this thinny."""
    return Registry({"alice": Instance("alice", 9120, "lan", state="active", built_ins=render.BUILT_INS),
                     "bob": Instance("bob", 9121, "lan", state="active", built_ins=render.BUILT_INS),
                     "carol": Instance("carol", 9122, "lan", state="pending")})


# A manual update waits for the same age as the timer, but runs with automatic updates off; `now` waits for nothing.
@pytest.mark.parametrize("release, age, auto_update, kw, result, detail", [
    (("v2", "c2"), 72, True, {}, "up-to-date", "v2"),
    (("v1", "c1"), 1, True, {}, "waiting", "v2 is 1 h old, waiting for 48 h"),
    (("v1", "c1"), 1, True, {"manual": True}, "waiting", "v2 is 1 h old, waiting for 48 h"),
    (("v1", "c1"), 1, True, {"manual": True, "now": True}, "ok", "updated to v2"),
    (("v1", "c1"), 72, False, {}, "available", "v2; automatic updates are off"),
    (("v1", "c1"), 72, False, {"manual": True}, "ok", "updated to v2"),
])
def test_only_a_due_release_is_installed(server, release, age, auto_update, kw, result, detail):
    server.release, server.age = release, age
    assert update.run(dataclasses.replace(S, auto_update=auto_update), registry(), **kw) == 0
    status = server.status()
    assert (status["result"], status["detail"]) == (result, detail)
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d", status["time"])
    assert ("install alice c2" in server.calls) == (result == "ok")


@pytest.mark.parametrize("release", [("v1", "c1"), ("v2", "c2")])
def test_nightly_installs_minimal_only_on_active_webapps_even_without_a_new_release(server, release):
    server.release = release
    reg = registry()
    reg.get("bob").frontend = "webui"
    reg.instances["dave"] = Instance("dave", 9123, "lan", state="disabled")
    assert update.run(S, reg) == 0
    assert server.minimal == ["alice"]


def test_a_failed_minimal_install_does_not_block_the_other_webapps_or_fail_the_update(server, monkeypatch):
    def install(name, cmd, **kw):
        if name == "alice":
            raise CommandError("permission denied")
        server.as_user(name, cmd, **kw)

    monkeypatch.setattr(instances, "as_user", install)
    assert update.run(S, registry()) == 0
    assert server.minimal == ["bob"]
    assert "alice: Thinny Minimal not installed: permission denied" in system.LOG_FILE.read_text()


def test_minimal_respects_update_and_site_opt_outs(server):
    assert update.run(S, registry(), dry_run=True, manual=True) == 0
    off = dataclasses.replace(S, auto_update=False)
    assert update.run(off, registry()) == 0
    assert update.run(dataclasses.replace(S, minimal=False), registry()) == 0
    assert not server.minimal
    assert update.run(off, registry(), manual=True) == 0
    assert server.minimal == ["alice", "bob"]


@pytest.mark.parametrize("webui_age, auto_update, kw, result, detail", [
    (72, True, {}, "ok", "v2; WebUI updated to w2"),
    (1, True, {}, "up-to-date", "v2; WebUI w2 is 1 h old, waiting for 48 h"),
    (1, True, {"manual": True}, "up-to-date", "v2; WebUI w2 is 1 h old, waiting for 48 h"),
    (1, True, {"manual": True, "now": True}, "ok", "v2; WebUI updated to w2"),
    (72, False, {}, "available", "v2; WebUI w2; automatic updates are off"),
    (72, False, {"manual": True}, "ok", "v2; WebUI updated to w2"),
])
def test_instances_with_webui_get_its_latest_release_like_hermes(server, webui_age, auto_update, kw, result, detail):
    server.release, server.commits, server.webui_age = ("v2", "c2"), {"alice": "c2", "bob": "c2"}, webui_age
    reg = registry()
    reg.get("bob").frontend = "webui"
    assert update.run(dataclasses.replace(S, auto_update=auto_update), reg, **kw) == 0
    assert (server.status()["result"], server.status()["detail"]) == (result, detail)
    # only bob uses WebUI; its restart restarts WebUI too
    assert server.calls == (["webui bob d2", "restart bob"] if result == "ok" else [])
    assert server.webui_release == (("w2", "d2") if result == "ok" else ("w1", "d1"))


# WebUI often releases again within min_release_age_hours: a release too new yet does not hold back an older one that
# is old enough. One older than the release running (as after --now) is never installed.
@pytest.mark.parametrize("running, w2_age, kw, detail, installed", [
    (("w1", "d1"), 72, {}, "v2; WebUI updated to w2", "d2"),
    (("w1", "d1"), 72, {"manual": True, "now": True}, "v2; WebUI updated to w3", "d3"),
    (("w2", "d2"), 20, {}, "v2; WebUI w3 is 1 h old, waiting for 48 h", None),
])
def test_webui_gets_the_latest_release_that_is_old_enough(server, running, w2_age, kw, detail, installed):
    server.release, server.commits = ("v2", "c2"), {"alice": "c2", "bob": "c2"}
    server.webui_release, server.webui_commits["bob"] = running, running[1]
    server.webui_age, server.w3_age = w2_age, 1
    reg = registry()
    reg.get("bob").frontend = "webui"
    assert update.run(S, reg, **kw) == 0
    assert server.status()["detail"] == detail
    assert server.calls == ([f"webui bob {installed}", "restart bob"] if installed else [])


def test_hermes_too_gets_the_latest_release_that_is_old_enough(server):
    server.v3_age = 1
    assert update.run(S, registry()) == 0
    assert server.status()["detail"] == "updated to v2"
    assert server.release == ("v2", "c2")


def test_an_interrupted_webui_update_goes_on_the_next_night(server):
    server.release, server.commits = ("v2", "c2"), {"alice": "c2", "bob": "c2"}
    server.webui_commits["alice"] = "d1"
    reg = registry()
    for name in ("alice", "bob"):
        reg.get(name).frontend = "webui"
    server.broken.add("bob")
    assert update.run(S, reg) == 1
    assert server.webui_release == ("w1", "d1")   # new instances still get w1

    server.broken.clear()
    server.calls.clear()
    assert update.run(S, reg) == 0
    # alice is done; bob first gets the restart the failed run owes him
    assert server.calls == ["restart bob", "webui bob d2", "restart bob"]
    assert server.webui_release == ("w2", "d2")


def test_an_interrupted_webui_update_is_finished_at_its_release_even_one_too_new_for_the_night(server):
    server.release, server.commits = ("v2", "c2"), {"alice": "c2", "bob": "c2"}
    server.webui_commits["alice"], server.w3_age = "d1", 1
    reg = registry()
    for name in ("alice", "bob"):
        reg.get(name).frontend = "webui"
    server.broken.add("bob")
    assert update.run(S, reg, manual=True, now=True) == 1
    assert server.webui_commits == {"alice": "d3", "bob": "d1"}

    server.broken.clear()
    assert update.run(S, reg) == 0   # w2 is due, but alice is not taken back to it
    assert server.webui_commits == {"alice": "d3", "bob": "d3"}
    assert server.webui_release == ("w3", "d3")


def test_a_webui_restart_that_failed_comes_before_any_other_instance(server, monkeypatch):
    server.release, server.commits = ("v2", "c2"), {"alice": "c2", "bob": "c2"}
    server.webui_commits["alice"] = "d1"
    reg = registry()
    for name in ("alice", "bob"):
        reg.get(name).frontend = "webui"

    def broken(s, inst):
        if inst.name == "alice":
            raise CommandError("alice: gateway not active")
        server.restart(s, inst)
    monkeypatch.setattr(instances, "_gateway_up", broken)
    assert update.run(S, reg) == 1
    assert update.run(S, reg) == 1   # alice's checkout is at d2, her restart still fails
    assert server.calls == ["webui alice d2"] and server.webui_release == ("w1", "d1")   # bob untouched

    monkeypatch.setattr(instances, "_gateway_up", server.restart)
    server.calls.clear()
    assert update.run(S, reg) == 0
    assert server.calls == ["restart alice", "webui bob d2", "restart bob"]
    assert server.webui_release == ("w2", "d2")


def test_instances_with_webui_restart_it_after_a_hermes_update(server):
    reg = registry()
    reg.get("bob").frontend = "webui"
    server.webui_release = ("w2", "d2")
    assert update.run(S, reg) == 0
    assert server.status()["detail"] == "updated to v2; WebUI w2"
    assert "restart bob" in server.calls   # the gateway and WebUI, which a new Hermes needs


def test_check_only_reports(server):
    assert update.run(S, registry(), dry_run=True) == 0
    assert server.calls == [] and server.claude == [] and server.pruned == []
    assert not (server.tmp / "status.json").exists()


def test_every_instance_moves_to_the_exact_release_one_at_a_time(server):
    (server.tmp / "reboot-required").touch()
    assert update.run(S, registry()) == 0
    assert server.status()["detail"] == "updated to v2; the OS needs a reboot"
    # each instance is restarted before the next one is touched; pending instances are left alone
    assert server.calls == ["packages alice", "account alice", "install alice c2", "restart alice",
                            "packages bob", "account bob", "install bob c2", "restart bob"]
    assert server.release == ("v2", "c2")
    assert not (server.tmp / "update-unfinished").exists()


@pytest.fixture
def fleet(server, monkeypatch):
    monkeypatch.setattr(update.os, "sched_getaffinity", lambda pid: set(range(8)), raising=False)
    monkeypatch.setattr(update, "MEMINFO", server.tmp / "meminfo")
    update.MEMINFO.write_text(f"MemAvailable:  {16 * 2**20} kB\n")
    reg = registry()
    reg.get("carol").state = "active"
    reg.instances["dave"] = Instance("dave", 9123, "lan", state="active")
    for name in reg.instances:
        server.commits[name] = "c1"
        group = instances.CGROUPS / f"lxc.payload.{name}"
        group.mkdir(parents=True)
        (group / "memory.max").write_text(str(4 * 2**30))
        (group / "memory.current").write_text(str(2**30))
    return dataclasses.replace(S, parallel_updates=True), reg


@pytest.mark.parametrize("cpus, expected", [("missing", 1), ("error", 1), (7, 1), (8, 2), (12, 3), (16, 4)])
def test_update_limit_uses_four_available_cpus_per_worker(monkeypatch, cpus, expected):
    def affinity(pid):
        assert pid == 0
        if cpus == "error":
            raise OSError
        return set(range(cpus))

    if cpus == "missing":
        monkeypatch.delattr(update.os, "sched_getaffinity", raising=False)
    else:
        monkeypatch.setattr(update.os, "sched_getaffinity", affinity, raising=False)
    assert update.worker_limit() == expected


def test_memory_budget_covers_all_live_limits_or_boosts_and_the_host(fleet):
    s, _ = fleet
    s = dataclasses.replace(s, container_update_memory_mb=5120)
    (instances.CGROUPS / "lxc.payload.carol/memory.max").write_text(str(8 * 2**30))
    (instances.CGROUPS / "lxc.payload.dave/memory.max").write_text(str(7 * 2**30))
    needed = (2 + 5 + 8 + 7) * 2**20
    update.MEMINFO.write_text(f"MemAvailable: {needed} kB\n")
    assert update.room_for_updates(s, ["bob", "carol", "dave"])
    update.MEMINFO.write_text(f"MemAvailable: {needed - 1} kB\n")
    assert not update.room_for_updates(s, ["bob", "carol", "dave"])


@pytest.mark.parametrize("value", [None, "max", "", "bad", "-1", "0", "1_2"])
def test_unknown_peer_limit_prevents_overlap(fleet, value):
    s, _ = fleet
    limit = instances.CGROUPS / "lxc.payload.carol/memory.max"
    if value is None:
        limit.unlink()
    else:
        limit.write_text(value)
    update.MEMINFO.write_text(f"MemAvailable: {32 * 2**20} kB\n")
    assert not update.room_for_updates(s, ["bob", "carol", "dave"])


@pytest.mark.parametrize("value", ["MemFree: 99999999 kB", "MemAvailable:", "MemAvailable: bad kB",
                                   "MemAvailable: 99999999", "MemAvailable: 99999999 B"])
def test_bad_available_memory_prevents_overlap(fleet, value):
    s, _ = fleet
    update.MEMINFO.write_text(value)
    assert not update.room_for_updates(s, ["bob", "carol"])


def test_a_free_slot_refills_while_the_other_gateway_drains(server, fleet, monkeypatch):
    s, reg = fleet
    reg.get("bob").frontend = "webui"
    canary, draining, refilled = threading.Event(), threading.Event(), threading.Event()
    coordinator = threading.current_thread()
    saved = []

    def save(self):
        assert threading.current_thread() is coordinator
        saved.append(update.pool_repairs())

    def packages(name, resume, packages):
        assert name in update.pool_repairs()
        assert name == "alice" or canary.is_set()
        assert not instances.RESTART_PENDING.exists()
        if name == "dave":
            assert update.pool_repairs() == ["bob", "dave"]
            assert reg.get("carol").built_ins == render.BUILT_INS
            refilled.set()

    def restart(s, inst):
        if inst.name == "alice":
            assert update.pool_repairs() == ["alice"]
            canary.set()
        elif inst.name == "bob" and not draining.is_set():
            draining.set()
            assert refilled.wait(5)
        elif inst.name == "carol":
            assert draining.wait(5)
        return server.restart(s, inst)

    monkeypatch.setattr(Registry, "save", save)
    monkeypatch.setattr(instances, "ensure_packages", packages)
    monkeypatch.setattr(instances, "_gateway_up", restart)
    assert update.run(s, reg) == 0
    assert refilled.is_set() and len(saved) == 4
    assert server.calls[-2:] == ["webui bob d2", "restart bob"]
    assert not update.UNFINISHED.exists()


@pytest.fixture
def large_fleet(server, fleet, monkeypatch):
    s, reg = fleet
    monkeypatch.setattr(update.os, "sched_getaffinity", lambda pid: set(range(12)))
    update.MEMINFO.write_text(f"MemAvailable: {32 * 2**20} kB\n")
    for port, name in enumerate(("erin", "fred", "gina"), 9124):
        reg.instances[name] = Instance(name, port, "lan", state="active")
        server.commits[name] = "c1"
        group = instances.CGROUPS / f"lxc.payload.{name}"
        group.mkdir()
        (group / "memory.max").write_text(str(4 * 2**30))
    return s, reg


@pytest.mark.parametrize("scenario, waves", [
    ("refill", ["bob", "carol dave erin", "carol dave fred", "carol dave gina", "carol dave", "carol"]),
    ("pressure", ["bob", "carol dave erin", "carol dave", "carol fred gina", "carol fred", "carol"]),
    ("unknown", ["bob", "carol dave", "carol", "erin", "fred gina", "fred"]),
    ("leftover", ["bob", "carol dave erin", "carol dave", "carol", "fred", "gina"]),
])
def test_refill_in_port_order_only_as_resources_allow(server, large_fleet, monkeypatch, scenario, waves):
    s, reg = large_fleet
    server.commits["alice"] = "c2"  # bob is the canary
    instances.MEMORY_PENDING.mkdir()
    if scenario == "unknown":
        (instances.CGROUPS / "lxc.payload.erin/memory.max").write_text("max")
    started = {name: threading.Event() for name in reg.instances}
    finish = {name: threading.Event() for name in reg.instances}
    wait = update.wait
    observed = []

    def install(s, name, commit, enable):
        assert name in update.pool_repairs()
        assert name == "bob" or "restart bob" in server.calls
        marker = instances.MEMORY_PENDING / name
        marker.touch()
        started[name].set()
        assert finish[name].wait(5)
        if scenario != "leftover" or name != "erin":
            marker.unlink()
        if scenario == "pressure" and name in ("erin", "dave"):
            gib = 14 if name == "erin" else 20
            update.MEMINFO.write_text(f"MemAvailable: {gib * 2**20} kB\n")
        server.install_hermes(s, name, commit, enable)

    def finish_last(running, return_when):
        # Freeze the whole wave at installation until the coordinator waits for a slot.
        names = update.pool_repairs()
        assert server.release == ("v1", "c1") and update.POOL_ACTIVE.exists()
        assert len(names) == len(running) and all(started[name].wait(5) for name in names)
        observed.append(" ".join(names))
        finish[names[-1]].set()
        return wait(running, return_when=return_when)

    monkeypatch.setattr(update, "wait", finish_last)
    monkeypatch.setattr(instances, "install_hermes", install)
    assert update.run(s, reg) == 0
    assert observed == waves
    assert server.release == ("v2", "c2") and not update.UNFINISHED.exists()


@pytest.mark.parametrize("failures", [{"alice"}, {"bob"}, {"bob", "carol"}])
def test_failure_stops_admissions_but_does_not_cancel_a_peer(server, fleet, monkeypatch, failures):
    s, reg = fleet
    pair = threading.Barrier(2, timeout=5)
    server.stops_after_checkout = failures
    failed = threading.Event()

    def log(message):
        system.log(message)
        if "update failed" in message:
            failed.set()

    monkeypatch.setattr(update, "log", log)

    def install(s, name, commit, enable):
        if name in ("bob", "carol"):
            pair.wait()
        if name == "carol" and name not in failures:
            assert failed.wait(5)
        server.install_hermes(s, name, commit, enable)

    monkeypatch.setattr(instances, "install_hermes", install)
    assert update.run(s, reg) == 1
    assert set(update.pool_repairs()) == failures
    assert all(name in server.status()["detail"] for name in failures)
    assert server.release == ("v1", "c1") and server.commits["dave"] == "c1"
    if "alice" in failures:
        assert server.commits["bob"] == "c1"
    elif "carol" not in failures:
        assert "restart carol" in server.calls and reg.get("carol").built_ins == render.BUILT_INS


@pytest.mark.parametrize("interrupt", [False, True])
def test_three_in_flight_are_drained_or_repaired_before_publication(server, large_fleet, monkeypatch, interrupt):
    s, reg = large_fleet
    wave = ["bob", "carol", "dave"]
    together = threading.Barrier(3, timeout=5)
    failed = threading.Event()
    wait = update.wait

    def install(s, name, commit, enable):
        if name in wave:
            together.wait()
            assert update.pool_repairs() == wave
            if name == "carol" and not interrupt:
                assert failed.wait(5)
        server.install_hermes(s, name, commit, enable)

    def log(message):
        system.log(message)
        if "update failed" in message:
            failed.set()

    def stop_before_collecting(running, return_when):
        if len(running) == 3:
            wait(running)
            raise KeyboardInterrupt
        return wait(running, return_when=return_when)

    with monkeypatch.context() as m:
        m.setattr(instances, "install_hermes", install)
        m.setattr(update, "log", log)
        if interrupt:
            m.setattr(update, "wait", stop_before_collecting)
            with pytest.raises(KeyboardInterrupt):
                update.run(s, reg)
            assert update.POOL_ACTIVE.exists() and update.run(s, reg) == 1
            update.POOL_ACTIVE.unlink()  # reboot
            repairs = wave
        else:
            server.stops_after_checkout = {"bob", "dave"}
            assert update.run(s, reg) == 1
            assert not update.POOL_ACTIVE.exists() and "restart carol" in server.calls
            assert all(name in server.status()["detail"] for name in server.stops_after_checkout)
            server.stops_after_checkout.clear()
            repairs = ["bob", "dave"]
    assert update.unfinished() == ["v2", "c2", "@pool", *repairs]
    assert server.release == ("v1", "c1") and "packages erin" not in server.calls
    assert all(server.commits[name] == "c2" for name in wave)

    server.v3_age = 80
    server.calls.clear()
    monkeypatch.setattr(update, "parallel_rollout", lambda *args: pytest.fail("parallel repair"))
    assert update.run(s, reg) == 0
    assert [c for c in server.calls if c.startswith("restart")] == [
        f"restart {name}" for name in [*repairs, "erin", "fred", "gina"]]
    assert server.release == ("v2", "c2") and not update.UNFINISHED.exists() and not update.POOL_ACTIVE.exists()


@pytest.mark.parametrize("outcome", ["prompt", "boost"])
def test_peer_finishing_during_checkpoint_can_veto_the_third_start(server, large_fleet, monkeypatch, outcome):
    s, reg = large_fleet
    checkpoint = update.checkpoint
    submit = update.ThreadPoolExecutor.submit
    futures = {}
    checkpointing = threading.Event()

    def track(self, fn, *args):
        future = submit(self, fn, *args)
        futures[args[-1].name] = future
        return future

    def record(tag, commit, names):
        checkpoint(tag, commit, names)
        if names == ["bob", "carol", "dave"]:
            checkpointing.set()
            futures["bob"].result(timeout=5)

    def restart(s, inst):
        if inst.name == "bob":
            assert checkpointing.wait(5)
            if outcome == "prompt":
                return False
            instances.MEMORY_PENDING.mkdir()
            (instances.MEMORY_PENDING / inst.name).touch()
        if inst.name == "dave":
            assert update.pool_repairs() == ["dave"]
        return server.restart(s, inst)

    monkeypatch.setattr(update.ThreadPoolExecutor, "submit", track)
    monkeypatch.setattr(update, "checkpoint", record)
    monkeypatch.setattr(instances, "_gateway_up", restart)
    if outcome == "prompt":
        assert update.run(s, reg) == 1
        assert update.unfinished() == ["v2", "c2", "@pool"]
        assert list(futures) == ["alice", "bob", "carol"] and server.release == ("v1", "c1")
    else:
        assert update.run(s, reg) == 0
        assert list(futures) == list(reg.instances)


def test_prompt_refresh_failure_keeps_a_healthy_canary_but_stops_admission(server, fleet, monkeypatch):
    s, reg = fleet
    monkeypatch.setattr(instances, "_gateway_up", lambda s, inst: False)
    assert update.run(s, reg) == 1
    assert update.UNFINISHED.read_text().split() == ["v2", "c2", "@pool"]
    assert "alice" in server.status()["detail"] and "prompt" in server.status()["detail"]
    assert server.commits["bob"] == "c1"
    monkeypatch.setattr(instances, "_gateway_up", server.restart)
    server.calls.clear()
    assert update.run(s, reg) == 0
    assert "packages alice" not in server.calls


@pytest.mark.parametrize("reason", ["manual", "disabled", "resume", "low", "unlimited", "missing", "override", "boost"])
def test_only_fresh_nights_with_room_for_both_boosts_overlap(server, fleet, monkeypatch, reason):
    s, reg = fleet
    if reason == "disabled":
        s = S
    if reason == "resume":
        update.UNFINISHED.write_text("v2 c2 @pool bob\n")
    if reason == "low":
        # MemAvailable can include both instances' file cache. Don't count those bytes twice.
        update.MEMINFO.write_text(f"MemAvailable: {14 * 2**20 - 1} kB\n")
    if reason == "missing":
        update.MEMINFO.unlink()
    if reason in ("unlimited", "override"):
        (instances.CGROUPS / "lxc.payload.carol/memory.max").write_text(
            "max" if reason == "unlimited" else str(12 * 2**30))
    if reason == "boost":
        instances.MEMORY_PENDING.mkdir()
        (instances.MEMORY_PENDING / "alice").write_text("unresolved")
    coordinator = threading.current_thread()

    def packages(name, resume, packages):
        if reason in ("manual", "disabled", "resume"):
            assert threading.current_thread() is coordinator
        assert len(update.pool_repairs()) <= 1
        server.calls.append(f"packages {name}")

    monkeypatch.setattr(instances, "ensure_packages", packages)
    assert update.run(s, reg, manual=reason == "manual") == 0
    assert [c.split()[0] for c in server.calls] == ["packages", "account", "install", "restart"] * 4


def test_a_failed_preflight_still_checkpoints_the_in_flight_update(server, fleet, monkeypatch):
    s, reg = fleet
    reg.get("carol").built_ins = render.BUILT_INS
    server.commits["bob"] = "c2"
    reg.get("bob").built_ins = "old"

    def installed(name):
        if name == "carol":
            raise CommandError("carol: no checkout")
        return server.commits[name]

    monkeypatch.setattr(instances, "installed_commit", installed)
    assert update.run(s, reg) == 1
    assert "carol: no checkout" in server.status()["detail"]
    assert "restart bob" in server.calls and "packages dave" not in server.calls
    assert reg.get("bob").built_ins == render.BUILT_INS and not update.pool_repairs()


def test_a_builtin_only_rollout_skips_current_instances_and_checks_the_first_needed_one(server, fleet):
    s, reg = fleet
    server.release = "v2", "c2"
    server.commits = dict.fromkeys(reg.instances, "c2")
    server.broken = {"carol"}
    instances.mark_restart(["bob"])
    assert update.run(s, reg) == 1
    assert server.calls == ["restart bob", "packages carol", "account carol"]
    assert update.pool_repairs() == ["carol"]


@pytest.mark.parametrize("outcome", ["timeout", "lost", "too_large", "failure"])
def test_only_confirmed_command_exits_allow_same_boot_repair(server, fleet, monkeypatch, outcome):
    s, reg = fleet
    original = system.run_bytes

    def execute(cmd, **kw):
        assert cmd[:3] == ["incus", "exec", "bob"]
        if outcome == "lost":
            return 1, b"", b"connection closed"
        # Run the real guest command locally, not Incus. Check the trace prefix stays intact.
        start = cmd.index("--") + 1
        assert cmd[start:start + 2] == system.INTERNAL
        return original(cmd[start:], **kw)

    def install(s, name, commit, enable):
        assert update.POOL_ACTIVE.exists()
        if name == "bob":
            if outcome == "timeout":
                system.in_container(name, ["sleep", "1"], timeout=0.01)
            elif outcome == "too_large":
                system.in_container(name, ["yes"])
            else:
                system.in_container(name, ["sh", "-c", "echo ordinary >&2; exit 1"])
        server.install_hermes(s, name, commit, enable)

    monkeypatch.setattr(system, "run_bytes", execute)
    monkeypatch.setattr(instances, "install_hermes", install)
    assert update.run(s, reg) == 1
    assert update.pool_repairs() == ["bob"]
    assert "printf" not in server.status()["detail"]  # report the original command, not the exit probe
    if outcome == "failure":
        assert "ordinary" in server.status()["detail"]
        assert not update.POOL_ACTIVE.exists()
    else:
        assert update.POOL_ACTIVE.exists()
        server.calls.clear()
        assert update.run(s, reg, manual=True) == 1
        assert not server.calls and "reboot" in server.status()["detail"]
        update.POOL_ACTIVE.unlink()  # reboot
    monkeypatch.setattr(instances, "install_hermes", server.install_hermes)
    assert update.run(s, reg) == 0
    assert not update.POOL_ACTIVE.exists()


def test_even_a_swallowed_lost_guest_exit_prevents_publication(server, fleet, monkeypatch):
    s, reg = fleet
    server.commits.update(dict.fromkeys(reg.instances, "c2"))
    for inst in reg.current():
        inst.built_ins = render.BUILT_INS
    update.UNFINISHED.write_text("v2 c2 @pool bob\n")
    monkeypatch.setattr(system, "run_bytes", lambda *a, **kw: (1, b"", b"connection lost"))

    def refresh(s, inst):
        try:
            system.as_user(inst.name, ["hermes", "sessions", "refresh-prompts"])
        except CommandError:  # normally best effort
            return False
        return True

    monkeypatch.setattr(instances, "_gateway_up", refresh)
    assert update.run(s, reg) == 1
    assert update.POOL_ACTIVE.exists() and not update.pool_repairs()
    assert update.UNFINISHED.exists() and server.release == ("v1", "c1")
    assert not server.pruned and not server.claude


def test_a_boost_left_after_the_canary_keeps_the_rest_serial(server, fleet, monkeypatch):
    s, reg = fleet
    instances.MEMORY_PENDING.mkdir()

    def install(s, name, commit, enable):
        if name == "alice":
            (instances.MEMORY_PENDING / name).touch()
        assert update.pool_repairs() == [name]
        server.install_hermes(s, name, commit, enable)

    monkeypatch.setattr(instances, "install_hermes", install)
    assert update.run(s, reg) == 0


def test_a_failed_registry_write_does_not_forget_either_slot(server, fleet, monkeypatch):
    s, reg = fleet
    ready = threading.Barrier(2, timeout=5)

    def restart(s, inst):
        if inst.name in ("bob", "carol"):
            ready.wait()
        return server.restart(s, inst)

    def save(self):
        if "restart bob" in server.calls or "restart carol" in server.calls:
            raise OSError("disk full")

    monkeypatch.setattr(instances, "_gateway_up", restart)
    monkeypatch.setattr(Registry, "save", save)
    assert update.run(s, reg) == 1
    assert update.pool_repairs() == ["bob", "carol"]
    assert "restart bob" in server.calls and "restart carol" in server.calls
    assert server.commits["dave"] == "c1" and server.release == ("v1", "c1")


def test_a_hard_stop_during_serial_repair_keeps_the_retry_guard(server, fleet, monkeypatch):
    s, reg = fleet
    update.UNFINISHED.write_text("v2 c2 @pool bob alice\n")

    def killed(*args, **kw):
        raise KeyboardInterrupt

    monkeypatch.setattr(instances, "install_hermes", killed)
    with pytest.raises(KeyboardInterrupt):
        update.run(s, reg, manual=True)
    assert update.pool_repairs() == ["bob", "alice"]
    assert update.POOL_ACTIVE.exists()


def test_nothing_to_update_before_the_first_instance(server):
    server.release = None
    assert update.run(S, Registry()) == 0
    assert server.status()["detail"] == "no instance has Hermes yet"


def test_even_an_up_to_date_run_recovers_memory_after_a_hard_stop_but_not_a_dry_run(server, monkeypatch):
    server.release = "v2", "c2"
    group = instances.CGROUPS / "lxc.payload.alice"
    group.mkdir(parents=True)
    limit = group / "memory.max"
    limit.write_text(str(4 * 2**30))
    (group / "memory.current").write_text("0")
    monkeypatch.setattr(instances, "run", lambda cmd: subprocess.CompletedProcess(cmd, 0, "4096MiB"))
    instances._boost_memory("alice", 6144)
    assert update.run(S, registry(), dry_run=True) == 0
    assert int(limit.read_text()) == 6 * 2**30
    assert update.run(S, registry()) == 0
    assert int(limit.read_text()) == 4 * 2**30


def test_an_interrupted_update_is_finished_without_github(server, monkeypatch):
    server.broken.add("bob")
    assert update.run(S, registry()) == 1
    assert server.status() | {"time": ""} == {
        "time": "", "result": "FAILED", "detail": "bob: installer -> exit 1"}
    assert server.release == ("v1", "c1")   # new instances still get v1 meanwhile

    def offline():
        raise OSError("GitHub is down")
    monkeypatch.setattr(host, "stable_releases", offline)
    server.broken.clear()
    server.calls.clear()
    assert update.run(dataclasses.replace(S, auto_update=False), registry()) == 0
    assert server.status()["detail"] == "finished the interrupted update to v2"
    assert server.calls == ["packages bob", "account bob", "install bob c2", "restart bob"]   # alice is done
    assert server.release == ("v2", "c2")


@pytest.mark.parametrize("manual", [True, False])
def test_a_pool_repair_keeps_both_names_until_each_is_healthy(server, manual):
    reg = registry()
    reg.get("carol").state = "active"
    server.commits.update(alice="c2", bob="c2")  # moved before the interruption
    update.UNFINISHED.write_text("v2 c2 @pool bob alice removed\n")
    instances.mark_restart(["alice", "bob"])
    server.broken.add("bob")
    s = dataclasses.replace(S, auto_update=False)
    assert update.run(s, reg, manual=manual) == 1
    assert server.calls == ["packages bob", "account bob"]
    assert update.UNFINISHED.read_text().split() == ["v2", "c2", "@pool", "bob", "alice"]
    assert server.pruned == server.claude == ["carol"]

    server.broken = {"alice"}
    server.calls.clear()
    assert update.run(s, reg, manual=manual) == 1
    assert server.calls == ["packages bob", "account bob", "install bob c2", "restart bob",
                            "packages alice", "account alice"]
    assert update.UNFINISHED.read_text().split() == ["v2", "c2", "@pool", "alice"]
    assert server.release == ("v1", "c1")

    server.broken.clear()
    server.calls.clear()
    server.v3_age = 100
    assert update.run(s, reg, manual=manual) == 0
    assert server.calls == ["packages alice", "account alice", "install alice c2", "restart alice",
                            "packages carol", "account carol", "install carol c2 enable", "restart carol"]
    assert server.release == ("v2", "c2")
    assert not update.UNFINISHED.exists() and not instances.RESTART_PENDING.exists()


def test_a_resume_redoes_the_instance_it_stopped_at_although_its_checkout_moved(server):
    server.stops_after_checkout.add("alice")
    assert update.run(S, registry()) == 1
    assert server.commits["alice"] == "c2"   # the checkout moved, the Webapp build failed

    server.stops_after_checkout.clear()
    server.calls.clear()
    assert update.run(S, registry()) == 0
    assert server.calls == ["packages alice", "account alice", "install alice c2", "restart alice",
                            "packages bob", "account bob", "install bob c2", "restart bob"]


def test_the_instance_it_stopped_at_comes_first_even_when_others_changed_their_hermes(server):
    server.stops_after_checkout.add("bob")
    assert update.run(S, registry()) == 1
    server.stops_after_checkout.clear()
    server.commits["alice"] = "own"   # alice's users moved its Hermes meanwhile
    server.broken.add("alice")
    server.calls.clear()
    assert update.run(S, registry()) == 1
    assert server.calls == ["packages bob", "account bob", "install bob c2", "restart bob",
                            "packages alice", "account alice"]

    server.broken.clear()
    server.calls.clear()
    assert update.run(S, registry()) == 0
    assert server.calls == ["packages alice", "account alice", "install alice c2", "restart alice"]


def test_no_other_instance_is_touched_while_a_restart_keeps_failing(server, monkeypatch):
    def broken(s, inst):
        raise CommandError(f"{inst.name}: gateway not active")
    monkeypatch.setattr(instances, "_gateway_up", broken)
    assert update.run(S, registry()) == 1
    assert update.run(S, registry()) == 1
    assert server.commits["bob"] == "c1"

    monkeypatch.setattr(instances, "_gateway_up", server.restart)
    server.calls.clear()
    assert update.run(S, registry()) == 0
    assert server.calls == ["packages alice", "account alice", "install alice c2", "restart alice",
                            "packages bob", "account bob", "install bob c2", "restart bob"]


@pytest.mark.parametrize("release, age", [(("v2", "c2"), 72), (("v1", "c1"), 1)],
                         ids=["up-to-date", "a newer release waits"])
def test_new_built_ins_reach_every_instance_at_the_release_it_runs(server, release, age):
    server.release, server.age = release, age
    tag, commit = release
    server.commits = {"alice": commit, "bob": commit, "carol": commit}
    reg = registry()
    reg.get("alice").built_ins = "3b9420e5f425"   # before hermes-mailthreads
    assert update.run(S, reg) == 0
    assert server.status()["detail"] == f"new built-ins at {tag}"
    # turning the plugins on again only now: a plain Hermes update keeps what users turned off
    assert server.calls == ["packages alice", "account alice", f"install alice {commit} enable", "restart alice"]
    assert reg.get("alice").built_ins == render.BUILT_INS
    assert server.release == release
    server.calls.clear()
    assert update.run(S, reg) == 0
    assert server.calls == []


def test_new_built_ins_are_only_reported_without_automatic_updates(server):
    server.release = ("v2", "c2")
    reg = registry()
    reg.get("alice").built_ins = ""   # added by an older thinny
    assert update.run(dataclasses.replace(S, auto_update=False), reg, now=False) == 0
    assert (server.status()["result"], server.status()["detail"]) == (
        "available", "new built-ins; automatic updates are off")
    assert server.calls == []


def test_an_instance_keeps_its_old_built_ins_until_its_gateway_is_back(server):
    server.release = ("v2", "c2")
    server.commits = {"alice": "c2", "bob": "c2", "carol": "c2"}
    reg = registry()
    reg.get("alice").built_ins = "older"
    server.broken.add("alice")
    assert update.run(S, reg) == 1
    assert reg.get("alice").built_ins == "older"


def test_claude_code_is_updated_every_night_whatever_happens_to_hermes(server):
    server.broken.add("bob")
    server.claude_broken.add("alice")
    assert update.run(S, registry()) == 1
    assert server.status()["detail"] == "bob: installer -> exit 1"   # a failed Claude update is only logged
    assert server.claude == ["bob"]   # active instances only, alice's failed

    server.release, server.broken = ("v2", "c2"), set()
    server.commits = {"alice": "c2", "bob": "c2", "carol": "c2"}
    server.claude.clear()
    assert update.run(S, registry()) == 0
    assert server.claude == ["bob"]


def test_cron_sessions_older_than_a_month_are_deleted_every_night_whatever_happens_to_hermes(server):
    server.broken.add("bob")
    assert update.run(S, registry()) == 1
    assert server.pruned == ["alice", "bob"]   # active instances only

    server.release, server.broken, server.pruned = ("v2", "c2"), set(), []
    server.commits = {"alice": "c2", "bob": "c2", "carol": "c2"}
    server.prune_broken.add("alice")
    assert update.run(S, registry()) == 0   # a failed deletion is only logged
    assert server.status()["result"] == "ok"
    assert server.pruned == ["bob"]
    assert "alice: old cron sessions not deleted: alice: hermes -> exit 1" in (server.tmp / "thinny.log").read_text()


def git(*args, cwd):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
                   cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def clone(tmp_path, monkeypatch):
    """thinny's origin and the clone install.sh ran from. Its install.sh counts its runs, fails while
    `fail` exists, and records the commit it installed."""
    origin, src = tmp_path / "origin", tmp_path / "src"
    monkeypatch.setattr(system, "LOG_FILE", tmp_path / "thinny.log")
    monkeypatch.setattr(update, "STATUS_FILE", tmp_path / "status.json")
    monkeypatch.setattr(update, "SOURCE", tmp_path / "source")
    monkeypatch.setattr(update, "INSTALLED", tmp_path / "commit")
    monkeypatch.setattr(update, "SELF_UPDATE_LOCK", tmp_path / "self-update.lock")
    origin.mkdir()
    git("init", "-q", "-b", "main", cwd=origin)
    (origin / "install.sh").write_text(f"""echo run >> {tmp_path}/runs
[ ! -e {tmp_path}/fail ] || exit 1
git -C "$(dirname "$0")" rev-parse HEAD > {tmp_path}/commit
""")
    git("add", ".", cwd=origin)
    git("commit", "-qm", "v1", cwd=origin)
    git("clone", "-q", str(origin), str(src), cwd=tmp_path)
    (tmp_path / "source").write_text(f"{src}\n")
    subprocess.run(["sh", src / "install.sh"], check=True)
    return origin


def runs(tmp_path):
    return len((tmp_path / "runs").read_text().splitlines())


def head(repo):
    return subprocess.run(["git", "-C", repo, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()


def test_thinny_installs_each_new_commit_of_its_clone_once(clone, tmp_path, capsys):
    assert update.update_thinny() is False
    git("commit", "-qm", "v2", "--allow-empty", cwd=clone)
    assert update.update_thinny() is True
    assert (tmp_path / "commit").read_text().strip() == head(clone)
    capsys.readouterr()
    assert update.update_thinny() is False
    assert capsys.readouterr().err == f"thinny {head(clone)[:12]} is up to date\n"
    assert runs(tmp_path) == 2   # the first install, then v2


def test_a_failed_install_fails_the_update_and_is_retried_without_a_new_commit(clone, tmp_path):
    (tmp_path / "fail").touch()
    git("commit", "-qm", "v2", "--allow-empty", cwd=clone)
    with pytest.raises(CommandError):
        update.update_thinny()
    status = json.loads((tmp_path / "status.json").read_text())
    assert status["result"] == "FAILED" and status["detail"].startswith("thinny: sh ")

    (tmp_path / "fail").unlink()
    assert update.update_thinny() is True
    assert (tmp_path / "commit").read_text().strip() == head(clone)


def test_a_clone_that_cannot_pull_fails_the_update_without_installing(clone, tmp_path):
    clone.rename(tmp_path / "gone")
    with pytest.raises(CommandError):
        update.update_thinny()
    status = json.loads((tmp_path / "status.json").read_text())
    assert status["result"] == "FAILED" and status["detail"].startswith("thinny: git ")
    assert runs(tmp_path) == 1


def test_without_a_recorded_clone_the_update_says_what_to_do(clone, tmp_path):
    (tmp_path / "source").unlink()
    with pytest.raises(CommandError, match="run install.sh from the thinny clone"):
        update.update_thinny()


def test_any_failure_fails_the_update(clone, tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path / "nothing"))   # no git
    with pytest.raises(CommandError):
        update.update_thinny()
    assert json.loads((tmp_path / "status.json").read_text())["result"] == "FAILED"


def test_one_thinny_update_at_a_time(clone, tmp_path):
    git("commit", "-qm", "v2", "--allow-empty", cwd=clone)
    with system.lock(tmp_path / "self-update.lock"), pytest.raises(CommandError, match="in progress"):
        update.update_thinny()
    assert runs(tmp_path) == 1
    assert not (tmp_path / "status.json").exists()   # the other run reports
