"""thinny update: thinny itself from its clone. With --all (nightly with --scheduled), then every instance's
Hermes, one container at a time, to exactly the same release, then the same for WebUI."""

from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path

from . import host, instances, render, system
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
# Hermes's own pruning keeps every kind of session 90 days; scheduled jobs pile up gigabytes by then.
CRON_SESSION_DAYS = 30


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
                rollout(s, reg, tag, commit)
                result, detail = "ok", f"updated to {tag}"
            elif result in ("up-to-date", "waiting") and \
                    any(inst.built_ins != render.BUILT_INS for inst in reg.current() if inst.state == "active"):
                if dry_run or not (s.auto_update or manual):
                    result, detail = "available", "new built-ins" + ("" if s.auto_update else "; automatic updates are off")
                else:  # at the release all instances run
                    tag, commit = host.release()
                    write_file(UNFINISHED, f"{tag} {commit}\n", 0o600)
                    rollout(s, reg, tag, commit)
                    result, detail = "ok", f"new built-ins at {tag}"
        webui_result, webui_detail = update_webui(s, reg, dry_run=dry_run, manual=manual, now=now)
        if webui_result:
            detail += f"; WebUI {webui_detail}"
            if webui_result in ("ok", "available") and result in ("up-to-date", "waiting"):
                result = webui_result
        if result == "ok" and REBOOT_REQUIRED.exists():
            detail += "; the OS needs a reboot"
    except Exception as e:  # noqa: BLE001 - any failure must end as FAILED
        result, detail = "FAILED", str(e) or type(e).__name__
    if not dry_run:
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
    instances.ensure_packages(inst.name, "thinny update --all")
    instances.ensure_account(inst.name)
    # Only new built-ins turn plugins on again: keep what users turned off.
    instances.install_hermes(s, inst.name, commit, enable=inst.built_ins != render.BUILT_INS)


def checkpoint(tag: str, commit: str, names: list[str]) -> None:
    write_file(UNFINISHED, " ".join([tag, commit, "@pool", *names]) + "\n", 0o600)


def rollout(s: Settings, reg: Registry, tag: str, commit: str, current: list[str] | None = None) -> None:
    """Repair interrupted installations first, even if the checkout already moved. Only publish the
    release once every active instance is healthy and all owed restarts have finished."""
    active = {i.name: i for i in reg.current() if i.state == "active"}
    pool = current and current[0] == "@pool"
    repairs = [name for name in current or [] if name in active]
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
    instances.restart_all(s, [], reg)
    host.write_release(tag, commit)
    UNFINISHED.unlink(missing_ok=True)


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
