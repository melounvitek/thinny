"""thinny update: thinny itself from its clone. With --all (nightly with --scheduled), then every instance's
Hermes to exactly the same release, then the same for WebUI."""

from __future__ import annotations

import contextlib
import contextvars
import datetime as dt
import json
import os
import threading
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

from . import host, instances, proxy, render, system
from .registry import Instance, Registry
from .settings import Settings
from .system import STATE_DIR, CommandError, as_user, lock, log, write_file

SOURCE = host.LIB / "source"      # the clone install.sh ran from
INSTALLED = host.LIB / "commit"   # its commit, once install.sh set it up
# Not the thinny lock: install.sh runs `thinny setup`, which takes that.
SELF_UPDATE_LOCK = Path("/run/thinny-self-update.lock")
STATUS_FILE = STATE_DIR / "update-status.json"
# First two fields are also used by backup/restore. Then one instance, or @pool and all outstanding names.
UNFINISHED = STATE_DIR / "update-unfinished"
# "<tag> <commit>" while a WebUI update runs: a later run finishes it, not one to an older release that is due.
UNFINISHED_WEBUI = STATE_DIR / "update-unfinished-webui"
REBOOT_REQUIRED = Path("/run/reboot-required")
MEMINFO = Path("/proc/meminfo")
POOL_ACTIVE = Path("/run/thinny-update-pool")
POOL_WARNING = f"{POOL_ACTIVE}: a guest command may still be running; verify it has stopped or reboot before retrying"
# Hermes's own pruning keeps every kind of session 90 days; scheduled jobs pile up gigabytes by then.
CRON_SESSION_DAYS = 30


def check_pool_idle() -> None:
    if POOL_ACTIVE.exists():
        raise CommandError(POOL_WARNING)


def unfinished() -> list[str]:
    try:
        return UNFINISHED.read_text().split()
    except FileNotFoundError:
        return []


def pool_repairs() -> list[str]:
    fields = unfinished()
    return fields[3:] if fields[2:3] == ["@pool"] else []


def run(s: Settings, reg: Registry, *, dry_run: bool = False, manual: bool = False, now: bool = False) -> int:
    """Update to the latest stable release that is old enough, or with `now` the latest; with automatic updates off
    only when `manual`. `dry_run` only reports: no changes and no status file, so the last nightly result stays visible."""
    log(f"=== thinny update{' --all' if manual else ' --scheduled'}{' --now' if now else ''}"
        f"{' --dry-run' if dry_run else ''}")
    try:
        if not dry_run:
            check_pool_idle()
            for name in reg.instances:
                instances.restore_memory(name)   # even when no release is due
        interrupted = unfinished()
        if interrupted and not dry_run:  # whatever its age, and without asking GitHub
            tag, commit, *current = interrupted
            log(f"finishing the interrupted update to {tag}")
            rollout(s, reg, tag, commit, current)
            result, detail = "ok", f"finished the interrupted update to {tag}"
        else:
            result, detail, tag = due(s, dry_run=dry_run, manual=manual, now=now)
            if result == "due":
                commit = host.commit_of(tag)
                write_file(UNFINISHED, f"{tag} {commit}\n", 0o600)
                rollout(s, reg, tag, commit, parallel=s.parallel_updates and not manual)
                result, detail = "ok", f"updated to {tag}"
            elif result in ("up-to-date", "waiting") and \
                    any(inst.built_ins != render.BUILT_INS for inst in reg.current() if inst.state == "active"):
                if dry_run or not (s.auto_update or manual):
                    result, detail = "available", "new built-ins" + ("" if s.auto_update else "; automatic updates are off")
                else:  # at the release all instances run
                    tag, commit = host.release()
                    write_file(UNFINISHED, f"{tag} {commit}\n", 0o600)
                    rollout(s, reg, tag, commit, parallel=s.parallel_updates and not manual)
                    result, detail = "ok", f"new built-ins at {tag}"
        webui_result, webui_detail = update_webui(s, reg, dry_run=dry_run, manual=manual, now=now)
        if webui_result:
            detail += f"; WebUI {webui_detail}"
            if webui_result in ("ok", "available") and result in ("up-to-date", "waiting"):
                result = webui_result
        if s.proxy_access != "off" and not s.proxy_url and (proxy.STATE / "release").exists():
            outcome, message, tag = due(s, dry_run=dry_run, manual=manual, now=now, repo=proxy.REPO,
                                        path=proxy.STATE / "release")
            if outcome == "due":
                proxy.local(s, tag)
                outcome, message = "ok", f"updated to {tag}"
            detail += f"; CLIProxyAPI {message}"
            if outcome in ("ok", "available") and result in ("up-to-date", "waiting"):
                result = outcome
        if not dry_run and (s.auto_update or manual):   # even when no new thinny ran setup
            for inst in reg.current():
                if inst.state == "active":
                    instances.install_minimal(s, inst)
        if result == "ok" and REBOOT_REQUIRED.exists():
            detail += "; the OS needs a reboot"
    except Exception as e:  # noqa: BLE001 - any failure must end as FAILED
        result, detail = "FAILED", str(e) or type(e).__name__
    if not dry_run and POOL_ACTIVE.exists():
        if POOL_WARNING not in detail:
            detail += f"; {POOL_WARNING}"
        result = "FAILED"
    elif not dry_run:
        # Don't start Hermes (it can rebuild its own environment) on an incomplete pool installation.
        skip = pool_repairs()
        names = [i.name for i in reg.current() if i.state == "active" and i.name not in skip]
        update_claude(names)
        prune_cron_sessions(names)
    log(f"{result}: {detail}")
    if not dry_run:
        save_status(result, detail)
    return 1 if result == "FAILED" else 0


def save_status(result: str, detail: str) -> None:
    status = {"time": dt.datetime.now().isoformat(timespec="seconds"), "result": result, "detail": detail}
    write_file(STATUS_FILE, json.dumps(status, ensure_ascii=False, indent=1) + "\n")


def update_thinny() -> bool:
    """Pull the clone install.sh ran from and install a new commit with its install.sh, which also runs
    `thinny setup`. True when it did: the rest of the update must run the new code. A commit pulled
    but not installed (a failed install.sh) is installed by the next run."""
    def installed() -> str:
        return INSTALLED.read_text().strip() if INSTALLED.exists() else ""
    with lock(SELF_UPDATE_LOCK):
        try:
            if not SOURCE.exists():
                raise CommandError(f"{SOURCE} is missing; run install.sh from the thinny clone")
            src = SOURCE.read_text().strip()
            # Nobody answers a password prompt at night.
            env = os.environ | {"GIT_TERMINAL_PROMPT": "0", "GIT_SSH_COMMAND": "ssh -o BatchMode=yes"}
            system.run(["git", "-C", src, "pull", "--ff-only", "-q"], env=env, timeout=300)
            head = system.run(["git", "-C", src, "rev-parse", "HEAD"]).stdout.strip()
            if installed() == head:
                log(f"thinny {head[:12]} is up to date")
                return False
            log(f"installing thinny {head[:12]}")
            system.run(["sh", f"{src}/install.sh"], timeout=3600)
            if installed() != head:  # the new thinny would install it again, and again
                raise CommandError(f"install.sh did not record {INSTALLED}")
            return True
        except Exception as e:  # noqa: BLE001 - any failure must end as FAILED
            detail = str(e) or type(e).__name__
            log(f"FAILED: thinny: {detail}")
            save_status("FAILED", f"thinny: {detail}")
            raise CommandError(detail) from e


def due(s: Settings, *, dry_run: bool, manual: bool, now: bool, repo: str = host.HERMES_REPO,
        path: Path | None = None) -> tuple[str, str, str]:
    """(result, detail, tag) for the latest stable release (of Hermes, or of `repo` with its release in `path`) that is
    old enough, or with `now` the latest: up-to-date, waiting, available or due."""
    releases = host.stable_releases(repo)
    if repo == proxy.REPO:
        releases = [(tag, date) for tag, date in releases if proxy.STABLE.fullmatch(tag)]
        if not releases:
            return "waiting", "no supported stable v8 release listed", ""
    running = (host.release(path) or ("nothing",))[0]
    clock = dt.datetime.now(dt.UTC)
    latest, published = releases[0]
    age = (clock - published).total_seconds() / 3600
    log(f"{repo}: running: {running}; latest stable: {latest}, out {age:.0f} h")
    if running == "nothing":
        return "up-to-date", "no instance has Hermes yet", latest
    since = dict(releases).get(running)   # None when GitHub lists it no longer
    newer = [(tag, out) for tag, out in releases if since is None or out > since]
    if not newer:
        return "up-to-date", running, running
    # One too new yet does not hold back an older one that is old enough: WebUI often releases again within
    # min_release_age_hours.
    old_enough = clock - dt.timedelta(hours=s.min_release_age_hours)
    tag = next((tag for tag, out in newer if now or out <= old_enough), None)
    if tag is None:
        return "waiting", f"{latest} is {age:.0f} h old, waiting for {s.min_release_age_hours:.0f} h", latest
    if dry_run or not (s.auto_update or manual):
        return "available", tag + ("" if s.auto_update else "; automatic updates are off"), tag
    return "due", "", tag


def install(s: Settings, inst: Instance, tag: str, commit: str) -> None:
    log(f"{inst.name}: Hermes {tag}")
    instances.ensure_system(inst, "thinny update --all")
    # Only new built-ins turn plugins on again: keep what users turned off.
    instances.install_hermes(instances.settings_for(s, inst), inst.name, commit,
                             enable=inst.built_ins != render.BUILT_INS)
    if inst.pbx or inst.remote_pbx:
        instances.ensure_phone_client(inst.name, remote=bool(inst.remote_pbx))


def checkpoint(tag: str, commit: str, names: list[str]) -> None:
    write_file(UNFINISHED, " ".join([tag, commit, "@pool", *names]) + "\n", 0o600)


def worker_limit() -> int:
    try:
        return max(1, len(os.sched_getaffinity(0)) // 4)
    except (AttributeError, OSError):
        return 1


def room_for_updates(s: Settings, names: list[str]) -> bool:
    """Budget every live limit including overrides and possible boosts, with 2 GiB left for the host."""
    try:
        needed = 2 * 2**30
        for name in names:
            limit = (instances.CGROUPS / f"lxc.payload.{name}/memory.max").read_text().strip()
            if not limit.isdecimal() or int(limit) == 0:  # includes unlimited ('max')
                return False
            # Don't subtract memory.current: its file cache may already count towards MemAvailable.
            needed += max(int(limit), s.container_update_memory_mb * 2**20)
        for line in MEMINFO.read_text().splitlines():
            if line.startswith("MemAvailable:"):
                _, available, unit = line.split()
                return unit == "kB" and available.isdecimal() and int(available) * 1024 >= needed
    except (OSError, ValueError):
        pass
    return False


def parallel_rollout(s: Settings, reg: Registry, tag: str, commit: str, active: list[Instance]) -> None:
    """Only the coordinator admits work and checkpoints it. Never queue beyond the free slots."""
    instances.restart_all(s, [], reg)  # inherited obligations before the canary, never sweep a busy peer
    stop = threading.Event()
    failures = []
    outstanding = []
    running = {}
    canary = True
    limit = worker_limit()
    log(f"CPU limit: up to {limit} simultaneous Hermes updates after the first healthy instance")
    serial = threading.Event()
    if any(instances.MEMORY_PENDING.glob("*")):
        log("pending memory override; updating one at a time")
        serial.set()
    warned = False

    def update_one(inst: Instance) -> bool:
        try:
            install(s, inst, tag, commit)
            log(f"restarting {inst.name} (port {inst.port})")
            refreshed = instances._gateway_up(s, inst)
            if not refreshed:
                stop.set()
            if (instances.MEMORY_PENDING / inst.name).exists():
                serial.set()
                log(f"{inst.name}: memory still raised; remaining updates one at a time")
            return refreshed
        except BaseException:
            stop.set()
            raise

    todo = (inst for inst in active if inst.built_ins != render.BUILT_INS
            or instances.installed_commit(inst.name) != commit)
    with ThreadPoolExecutor(limit) as workers:
        candidate = None
        while True:
            while not stop.is_set() and len(running) < (1 if canary or serial.is_set() else limit):
                try:
                    candidate = candidate or next(todo, None)
                except Exception as e:  # probing a checkout failed; still collect running updates
                    failures.append(str(e) or type(e).__name__)
                    stop.set()
                    break
                if candidate is None or stop.is_set():
                    break
                names = [*outstanding, candidate.name]
                if running and not room_for_updates(s, names):
                    if not warned:
                        log(f"{candidate.name}: can't confirm memory for {len(names)} updates; rechecking after completion")
                        warned = True
                    break
                checkpoint(tag, commit, names)
                if stop.is_set() or (running and serial.is_set()):  # a peer finished during admission
                    checkpoint(tag, commit, outstanding)
                    break
                outstanding.append(candidate.name)
                running[workers.submit(contextvars.copy_context().run, update_one, candidate)] = candidate
                candidate = None
            if not running:
                break
            done, _ = wait(running, return_when=FIRST_COMPLETED)
            for future in done:
                inst = running.pop(future)
                try:
                    refreshed = future.result()
                except Exception as e:
                    failures.append(f"{inst.name}: {e}")
                    log(f"{inst.name}: update failed: {e}")
                    continue
                inst.built_ins = render.BUILT_INS
                reg.save()
                outstanding.remove(inst.name)
                checkpoint(tag, commit, outstanding)
                log(f"  ok {inst.name}")
                if not refreshed:
                    failures.append(f"{inst.name}: prompt refresh failed")
                canary = False
    if failures:
        raise CommandError("; ".join(failures))


@contextlib.contextmanager
def guard_pool():
    """Leave a same-boot interlock on a hard stop, Ctrl+C or a lost guest command, including on repair."""
    write_file(POOL_ACTIVE, "", 0o600)
    unknown = threading.Event()
    token = system.guest_exit_unknown.set(unknown)
    try:
        yield
    except Exception:
        if not unknown.is_set():
            POOL_ACTIVE.unlink()
        raise
    else:
        if unknown.is_set():
            raise CommandError(POOL_WARNING)
        POOL_ACTIVE.unlink()
    finally:
        system.guest_exit_unknown.reset(token)


def rollout(s: Settings, reg: Registry, tag: str, commit: str, current: list[str] | None = None,
            *, parallel: bool = False) -> None:
    """Repair interrupted installations first, even if the checkout already moved. Only publish the
    release once every active instance is healthy and all owed restarts have finished."""
    active = {i.name: i for i in reg.current() if i.state == "active"}
    guarded = parallel or (current or [])[:1] == ["@pool"]
    with guard_pool() if guarded else contextlib.nullcontext():
        if parallel:
            parallel_rollout(s, reg, tag, commit, list(active.values()))
        else:
            serial_rollout(s, reg, tag, commit, active, current or [])
        instances.restart_all(s, [], reg)
    host.write_release(tag, commit)
    UNFINISHED.unlink(missing_ok=True)


def serial_rollout(s: Settings, reg: Registry, tag: str, commit: str, active: dict[str, Instance],
                   current: list[str]) -> None:
    pool = current[:1] == ["@pool"]
    repairs = [name for name in current if name in active]
    for name in [*repairs, *(n for n in active if n not in repairs)]:
        inst = active[name]
        if name not in repairs and inst.built_ins == render.BUILT_INS and instances.installed_commit(name) == commit:
            continue
        if pool:
            if name not in repairs:
                repairs.append(name)
            checkpoint(tag, commit, repairs)
        else:
            write_file(UNFINISHED, f"{tag} {commit} {name}\n", 0o600)
            instances.mark_restart([name])
        install(s, inst, tag, commit)
        if pool:   # restart_all could start an unfinished peer
            instances.start_or_restart_gateway(s, inst)
        else:
            instances.restart_all(s, [inst], reg)
        inst.built_ins = render.BUILT_INS
        reg.save()
        if pool:
            repairs.remove(name)
            checkpoint(tag, commit, repairs)


def update_webui(s: Settings, reg: Registry, *, dry_run: bool, manual: bool, now: bool) -> tuple[str, str]:
    """The instances that use WebUI to its latest stable release that is old enough, like Hermes, one at a time,
    each followed by a checked restart; stops at the first failure, and the next run goes on. ("", "") when no
    instance uses WebUI."""
    users = [inst for inst in reg.current() if inst.state == "active" and inst.frontend == "webui"]
    if not users:
        return "", ""
    if UNFINISHED_WEBUI.exists() and not dry_run:   # whatever its age, and without asking GitHub
        tag, commit = UNFINISHED_WEBUI.read_text().split()
        log(f"finishing the interrupted WebUI update to {tag}")
    else:
        result, detail, tag = due(s, dry_run=dry_run, manual=manual, now=now, repo=host.WEBUI_REPO,
                                  path=host.WEBUI_RELEASE_FILE)
        if result != "due":
            return result, detail
        commit = host.commit_of(tag, host.WEBUI_REPO)
        write_file(UNFINISHED_WEBUI, f"{tag} {commit}\n", 0o600)
    instances.restart_all(s, [], reg)   # first the one a failed run left at the commit
    for inst in users:
        if instances.installed_commit(inst.name, webui=True) != commit:
            log(f"{inst.name}: WebUI {tag}")
            instances.mark_restart([inst.name])
            instances.install_webui(inst.name, commit)
            instances.restart_all(s, [inst], reg)
    host.write_release(tag, commit, host.WEBUI_RELEASE_FILE)
    UNFINISHED_WEBUI.unlink(missing_ok=True)
    return "ok", f"updated to {tag}"


def update_claude(names: list[str]) -> None:
    """The Claude subscription plugin turns Claude Code's self-update off. A failure is only logged."""
    for name in names:
        try:
            as_user(name, ["claude", "update"], timeout=600)
        except CommandError as e:
            log(f"{name}: Claude Code not updated: {e}")


def prune_cron_sessions(names: list[str]) -> None:
    """Delete ended scheduled-job sessions older than CRON_SESSION_DAYS. A failure is only logged."""
    for name in names:
        try:
            as_user(name, ["hermes", "sessions", "prune", "--source", "cron",
                           "--older-than", str(CRON_SESSION_DAYS), "--yes"], timeout=1800)
        except CommandError as e:
            log(f"{name}: old cron sessions not deleted: {e}")
