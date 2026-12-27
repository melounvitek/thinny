"""Backups with borg over SSH, to the machine and folder in [backup] target: every instance's container and the
server's own state, nightly before the update, and restores from them (README, Backups).

thinny's own SSH key there runs only `borg serve --append-only`, so a server broken into cannot delete the backups
for good: they come back until the backup machine's monthly cleanup (its crontab) compacts the repository. The
repository's key is encrypted with one passphrase, which the admin keeps; init leaves a copy of that key beside the
repository, out of the restricted key's reach, in case a server broken into replaces the one in it.

A nightly run makes one archive per container, `<run>.instance.<name>`, and then `<run>.server` with the server's
settings and state: a run without it is incomplete, and the next one deletes what it left. `<run>` is its local
time, ISO 8601."""

from __future__ import annotations

import contextlib
import dataclasses
import datetime as dt
import getpass
import hashlib
import json
import os
import posixpath
import re
import secrets
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

from . import apply, backup_files, export, host, instances, pbx, proxy, render, settings, trace, update
from .registry import NAME_RE, Instance, Registry
from .settings import Settings, secret
from .system import STATE_DIR, CommandError, log, printable, run, step, write_file

KEY = settings.CONFIG_TOML.parent / "backup-key"   # thinny's SSH key on the backup machine, with KEY.pub beside it
KNOWN_HOSTS = settings.CONFIG_TOML.parent / "backup-known-hosts"   # the backup machine's host key, confirmed at init
PASSPHRASE = "THINNY_BACKUP_PASSPHRASE"
LOCK_WAIT = "600"   # seconds a borg command waits for another's lock, such as the monthly cleanup's
NO_BORG = 3   # the exit code of a remote step that lacks a command there
STATUS_FILE = STATE_DIR / "backup-status.json"   # the last run's; any account may read it (extras/nightly-watch)
SNAPSHOT = "thinny-backup"   # the stable absolute path is part of borg's files cache key
SNAPSHOT_MARKER = STATE_DIR / "backup-snapshot.json"
RESTORE = STATE_DIR / "restore.json"   # an unfinished restore: what it restores, from which archive, how far it got
KEEP = ["--keep-daily", "7", "--keep-weekly", "4", "--keep-monthly", "6"]
ARCHIVE_TIMEOUT = 6 * 3600   # a large container's
RUN_GLOB = "????-??-??T??:??:??"   # a run's name
NETWORK_INTERFACES = Path("/sys/class/net")


def target(s: Settings) -> tuple[str, str]:
    """(user@host, path) of the backups."""
    if not s.backup_target:
        raise CommandError("backups are off: set [backup] target in config.toml first (thinny config edit)")
    account, _, path = s.backup_target.partition(":")
    return account, path


def ssh_options() -> list[str]:
    """thinny's key only, never asking, never through another connection: the backup machine runs borg serve for
    it, which may only add backups."""
    return ["-i", str(KEY), "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
            "-o", f"UserKnownHostsFile={KNOWN_HOSTS}", "-o", "ControlMaster=no", "-o", "ControlPath=none",
            "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=4"]


def borg_env(s: Settings, passphrase: str | None = None) -> dict[str, str]:
    """borg's environment for the backups, through thinny's key."""
    return {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/root", "LANG": "C.UTF-8",
            "BORG_REPO": s.backup_target, "BORG_RSH": shlex.join(["ssh", *ssh_options()]),
            "BORG_PASSPHRASE": secret(PASSPHRASE) if passphrase is None else passphrase}


def borg(s: Settings, *args: str, passphrase: str | None = None, cache: str = "", restrict: bool = False,
         **kw) -> subprocess.CompletedProcess:
    env = borg_env(s, passphrase)
    if cache:
        env["BORG_FILES_CACHE_SUFFIX"] = cache
    policy = backup_files.EXTRACT_POLICY if restrict else []
    return run([*policy, "borg", args[0], "--lock-wait", LOCK_WAIT, *args[1:]], env=env, **kw)


def init(s: Settings) -> None:
    """Set up the backups, once per server: thinny's key on the backup machine, restricted to adding backups, the
    repository and its passphrase (a new one, or the one the admin kept), the copy of its key and the monthly
    cleanup there. The admin logs in to the backup machine once, as the account in [backup] target; thinny keeps
    nothing of that login. Repeatable."""
    account, path = target(s)
    if not sys.stdin.isatty():
        raise CommandError("no terminal to ask on")
    if not shutil.which("borg"):
        log("installing borg")
        run(["apt-get", "install", "-y", "-q", "borgbackup"], env={"DEBIAN_FRONTEND": "noninteractive",
                                                                  "PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}, timeout=900)
    if not KEY.exists():
        run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", f"thinny-backup@{socket.gethostname()}",
             "-f", str(KEY)])
    public = Path(f"{KEY}.pub").read_text().strip()
    with tempfile.TemporaryDirectory() as private:   # root's only
        master = Path(private) / "ssh"
        print(f"Logging in to {account} to set it up; thinny keeps nothing of this login.")
        login(account, master)
        try:
            remote = Remote(account, master)
            found = remote.run('borg=$(command -v borg) || exit 3; cd && printf "%s\\n%s\\n" "$borg" "$PWD"',
                               check=False)
            if found.returncode == NO_BORG:
                raise CommandError(f"borg is not installed on {account.partition('@')[2]}: install it there "
                                   "(e.g. apt install borgbackup), then run thinny backup init again")
            if found.returncode:
                raise CommandError(f"{account}: {found.stdout}{found.stderr}".strip())
            remote_borg, home = found.stdout.splitlines()[:2]
            repo = posixpath.normpath(posixpath.join(home, path))
            authorize(remote, public, f'command="{remote_borg} serve --append-only --restrict-to-repository {repo}",'
                                      f"restrict {public}")
            check_restricted(account)
            passphrase = secret(PASSPHRASE)
            if remote.run('test -f "$1/config"', repo, check=False).returncode:
                passphrase = passphrase or secrets.token_urlsafe(24)
                save_passphrase(passphrase)   # first: an init that fails later reuses it
                borg(s, "init", "--encryption", "repokey-blake2", passphrase=passphrase, timeout=300)
                print(f"\nThe backups' passphrase, shown only now:\n\n  {passphrase}\n\n"   # before what may fail
                      "Keep it off this server, e.g. in your password manager: without it, nothing can be restored.")
                input("Press Enter once it is saved. ")
            else:
                passphrase = ask_passphrase(s, passphrase)
            # Only when missing: the repository's key may be a broken-in server's by now.
            remote.run('[ -e "$2" ] || "$3" key export "$1" "$2"', repo, f"{repo}.key-copy", remote_borg)
            cleanup = (f"0 12 1 * * {remote_borg} check --repository-only --lock-wait {LOCK_WAIT} {repo} && "
                       f"{remote_borg} compact --lock-wait {LOCK_WAIT} {repo}")
            scheduled = remote.run('command -v crontab >/dev/null || exit 3; crontab -l 2>/dev/null | grep -qF -- "$1" '
                                   '|| { crontab -l 2>/dev/null; printf "%s\\n" "$2"; } | crontab -',
                                   f"compact --lock-wait {LOCK_WAIT} {repo}", cleanup, check=False)
            if scheduled.returncode == NO_BORG:
                print(f"{account.partition('@')[2]} has no crontab: schedule this monthly in its task scheduler, as "
                      f"{account.partition('@')[0]}:\n  {cleanup.split(' ', 5)[5]}")
            elif scheduled.returncode:
                raise CommandError(f"{account}: crontab: {scheduled.stdout}{scheduled.stderr}".strip())
        finally:
            run(["ssh", "-o", f"ControlPath={master}", "-O", "exit", account], check=False, timeout=30)
    log(f"backups set up on {s.backup_target}")
    print("Backups run every night before the update; thinny backup takes one now.")


def login(account: str, master: Path) -> None:
    """Log in as the admin, who confirms the backup machine's host key and types a password or uses their SSH key,
    for a connection the next steps share. It closes when init closes it, or 15 minutes after its last use: long
    enough to save the passphrase in between."""
    code = subprocess.run(["ssh", "-o", "ControlMaster=yes", "-o", f"ControlPath={master}", "-o", "ControlPersist=900",
                           "-o", f"UserKnownHostsFile={KNOWN_HOSTS}", "-o", "StrictHostKeyChecking=ask",
                           account, "true"]).returncode
    if code:
        raise CommandError(f"could not log in to {account} (sudo hides your SSH agent: use a password, or run "
                           "sudo --preserve-env=SSH_AUTH_SOCK thinny backup init)")


class Remote:
    """Commands on the backup machine through the admin's login."""

    def __init__(self, account: str, master: Path):
        self.account, self.master = account, master

    def run(self, script: str, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        return run(["ssh", "-o", f"ControlPath={self.master}", "-o", "ControlMaster=no", "-o", "BatchMode=yes",
                    self.account, shlex.join(["sh", "-c", script, "sh", *args])], check=check, timeout=300)


def authorize(remote: Remote, public: str, line: str) -> None:
    """thinny's key in the account's authorized_keys there with `line`, its options, besides the other keys."""
    current = remote.run("cat ~/.ssh/authorized_keys 2>/dev/null || true").stdout.splitlines()
    mine = [entry for entry in current if public.split()[1] in entry.split()]
    if mine == [line]:
        return
    if mine:
        raise CommandError(f"thinny's key is in ~/.ssh/authorized_keys on {remote.account} already, with other "
                           f"options: delete its line there (ending in {public.split()[2]}), then run init again")
    remote.run('umask 077 && mkdir -p ~/.ssh && f=~/.ssh/authorized_keys && '
               '{ [ ! -s "$f" ] || [ -z "$(tail -c 1 "$f")" ] || echo >> "$f"; } && printf "%s\\n" "$1" >> "$f"', line)


def check_restricted(account: str) -> None:
    """Refuse a key that runs more than borg serve there: another entry for it could allow a shell."""
    res = run(["ssh", *ssh_options(), account, "echo", "thinny-unrestricted"], check=False, timeout=120)
    if res.returncode == 255:
        raise CommandError(f"thinny's key cannot log in to {account}: {res.stderr.strip()}")
    if "thinny-unrestricted" in res.stdout:
        raise CommandError(f"thinny's key runs any command on {account}, not only borg serve: check "
                           "~/.ssh/authorized_keys and sshd_config there")


def ask_passphrase(s: Settings, passphrase: str) -> str:
    """The passphrase of the repository there, the one in secrets.env or else asked for until it opens it."""
    while True:
        if not passphrase:
            passphrase = getpass.getpass("The backups' passphrase: ").strip()
            if not passphrase:
                continue
        res = borg(s, "info", passphrase=passphrase, check=False, timeout=300)
        if res.returncode == 0:
            save_passphrase(passphrase)
            return passphrase
        if "passphrase" not in (res.stdout + res.stderr).lower():
            raise CommandError(f"borg info: {(res.stdout + res.stderr).strip()}")
        print("That passphrase does not open the backups.")
        passphrase = ""


def save_passphrase(passphrase: str) -> None:
    path = settings.SECRETS_ENV
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    lines = [line for line in lines if line.partition("=")[0].strip() != PASSPHRASE] + [f"{PASSPHRASE}={passphrase}"]
    write_file(path, "\n".join(lines) + "\n", 0o600)


def create(s: Settings, reg: Registry, scheduled: bool = False) -> int:
    """Back up every container (without stopping it: Incus exports a snapshot) and then the server, then delete
    what earlier failed runs left and old backups. 1 when it failed: thinny-update.service runs it before the nightly
    update, which then waits for a run that worked."""
    if not s.backup_target and scheduled:
        return 0
    target(s)
    started = dt.datetime.now().replace(microsecond=0)
    run_name = started.isoformat()
    timestamp = started.astimezone(dt.UTC).replace(tzinfo=None).isoformat()   # borg takes UTC: buckets per run
    log(f"=== thinny backup {run_name}")
    try:
        unfinished()   # a container may be missing, or the one from before the restore
        cleanup_snapshot()
        if s.backup_incremental:
            backup_files.require_support()
        states, sizes = instances.container_states(), instances.pool_sizes()
        if missing := [inst.name for inst in reg.instances.values()
                       if inst.state in ("active", "disabled") and inst.name not in states]:
            raise CommandError(f"no container for {', '.join(missing)} (see thinny doctor)")
        # Also disabled ones, which keep their data, and pending ones with a container.
        containers = sorted((inst for inst in reg.instances.values() if inst.name in states), key=lambda i: i.port)
        if any(a.startswith(f"{run_name}.") for a in archives(s)):
            raise CommandError(f"backup {run_name} already exists; check the clock")
        try:
            for inst in containers:
                archive(s, inst, f"{run_name}.instance.{inst.name}", timestamp, sizes[instances.pool_of(inst.name)])
            ca = host.caddy_root_ca().parent   # the office PCs trust it
            # Not the new server's own key there, nor exports, which are their users'.
            excluded = [KEY, f"{KEY}.pub", KNOWN_HOSTS, export.EXPORTS]
            borg(s, "create", "--timestamp", timestamp, *[f"--exclude=pp:{path}" for path in excluded],
                 f"::pending.{run_name}.server", str(settings.CONFIG_TOML.parent), str(STATE_DIR),
                 *([str(ca)] if ca.exists() else []), timeout=3600)
            # Even a warning can leave an archive, and a disconnected client cannot delete it.
            borg(s, "rename", f"::pending.{run_name}.server", f"{run_name}.server", timeout=600)
        except BaseException:
            borg(s, "delete", "--glob-archives", f"{run_name}.*", check=False, timeout=3600)
            raise
        tidy(s)
        result, detail = "ok", f"{len(containers)} instances and the server"
    except Exception as e:  # noqa: BLE001 - any failure must end as FAILED
        result, detail = "FAILED", str(e) or type(e).__name__
    log(f"{result}: {detail}")
    last = started if result == "ok" else last_success()
    status = {"time": started.isoformat(), "result": result, "detail": detail,
              "last_success": last.isoformat() if last else None}
    write_file(STATUS_FILE, json.dumps(status, ensure_ascii=False, indent=1) + "\n")
    return 1 if result == "FAILED" else 0


def has_snapshot(name: str) -> bool:
    return SNAPSHOT in instances.names("snapshot", "list", name)


def cleanup_snapshot() -> None:
    if SNAPSHOT_MARKER.exists():
        pending = json.loads(SNAPSHOT_MARKER.read_text())
        name = pending["name"]
        if not NAME_RE.fullmatch(name) or not pending["uuid"] or \
                container_config(name, instances.pool_of(name)).get("volatile.uuid") != pending["uuid"]:
            raise CommandError(f"cannot identify the instance of the interrupted snapshot; check {SNAPSHOT_MARKER}")
        if has_snapshot(name):
            run(["incus", "snapshot", "delete", name, SNAPSHOT])
        SNAPSHOT_MARKER.unlink()


def archive_files(s: Settings, name: str, archive_name: str, timestamp: str, folder: Path, details: dict) -> None:
    pool = instances.pool_of(name)
    uuid = container_config(name, pool)["volatile.uuid"]
    if has_snapshot(name):
        raise CommandError(f"{name}: reserved snapshot {SNAPSHOT} already exists")
    checkpoint({"name": name, "uuid": uuid}, SNAPSHOT_MARKER)
    try:
        run(["incus", "snapshot", "create", name, SNAPSHOT, "--no-expiry"])
        snapshot = folder.parents[1] / "containers-snapshots" / name / SNAPSHOT
        if run(["btrfs", "property", "get", "-ts", str(snapshot), "ro"]).stdout.strip() != "ro=true":
            raise CommandError(f"{name}: snapshot isn't read-only")
        action = "reading the Incus index"
        try:
            index = backup_files.index(folder / "backup.yaml", name, uuid)
            action = "checking the snapshot"
            tree = backup_files.manifest(snapshot, snapshot=True, whiteouts={})
            action = "running borg create"
            version = "files-v2" if "whiteouts" in tree else "files-v1"
            details = details | {"format": version, "tree": tree, "index": hashlib.sha256(index.encode()).hexdigest()}
            result = borg(s, "create", "--timestamp", timestamp, "--comment", comment(details), "--numeric-ids",
                          "--files-cache", "ctime,size,inode", "--stdin-name", "thinny-index.yaml", f"::{archive_name}",
                          ".", "-", cwd=snapshot, input=index, cache=pool, timeout=ARCHIVE_TIMEOUT, check=False)
        except backup_files.Native:
            raise
        except Exception as e:
            # File names and YAML excerpts must not end up in the world-readable backup status.
            raise CommandError(f"{name}: incremental backup failed while {action} ({type(e).__name__})") from e
        if result.returncode:
            raise CommandError(f"{name}: borg create of snapshot -> exit {result.returncode}")
    finally:
        cleanup_snapshot()


def comment(details: dict) -> str:
    return json.dumps(details).replace("{", "{{").replace("}", "}}")   # borg fills in its {placeholders} there


def archive(s: Settings, inst: Instance, name: str, timestamp: str, disk: int) -> None:
    """Record the release, built-ins and disk size in either archive's comment. The default and pre-restore
    safety copy are optimized btrfs streams (faster than Incus's portable tar), uncompressed for borg dedup."""
    if run(["incus", "config", "get", inst.name, "boot.autostart"]).stdout.strip() not in ("", "false"):
        raise CommandError(f"{inst.name}: a local boot.autostart overrides the restore profile; "
                           f"run incus config unset {inst.name} boot.autostart")
    folder = Path(instances.SERVER_DISK) / "storage-pools" / instances.pool_of(inst.name) / "containers" / inst.name
    tag, commit = (update.UNFINISHED.read_text().split()[:2] if update.UNFINISHED.exists() else
                   host.release() or ("", ""))
    details = {"release": [tag, commit], "built_ins": inst.built_ins, "disk_gb": disk // 2**30}
    if inst.remote_pbx:
        details["remote_pbx"] = inst.remote_pbx   # public ownership only; single restores lack the old registry
    with step(f"{inst.name}: backup"):
        if s.backup_incremental and not name.startswith("pending.before-restore."):
            try:
                return archive_files(s, inst.name, name, timestamp, folder, details)
            except backup_files.Native as reason:
                log(f"{inst.name}: native export ({reason})")
        check_room(inst.name, container_size(folder), "back up")
        borg(s, "create", "--timestamp", timestamp, "--comment", comment(details), "--content-from-command",
             "--stdin-name", f"{inst.name}.tar", f"::{name}", "--",
             "incus", "export", inst.name, "-", "--instance-only", "--optimized-storage", "--compression", "none",
             "--quiet",
             timeout=ARCHIVE_TIMEOUT)


def container_size(folder: Path) -> int:
    """du measures a live container: a file may disappear between listing its directory and measuring it."""
    res = run(["du", "-sb", str(folder)], check=False, env={"LC_ALL": "C"}, timeout=3600)
    if res.returncode:
        errors = res.stderr.splitlines()
        missing = re.compile(rf"""du: cannot (?:access|read directory) \$?(['"]){re.escape(str(folder))}/"""
                             r".+\1: No such file or directory")
        if res.returncode != 1 or not errors or not all(map(missing.fullmatch, errors)):
            tail = "\n".join(map(printable, errors[-15:]))
            raise CommandError(f"du -sb {folder} -> exit {res.returncode}\n{tail}")
    size, _, path = res.stdout.partition("\t")
    if not size.isdecimal() or path.rstrip("\n") != str(folder):
        raise CommandError(f"du -sb {folder} did not report a valid size")
    return int(size)


def check_room(name: str, size: int, doing: str) -> None:
    """Refuse an archive of `size` bytes Incus has no room for: it writes the whole of it to the server's disk before
    borg reads it or before unpacking it, and never into the last tenth of that disk, where the instances' pools
    grow."""
    disk = shutil.disk_usage(instances.SERVER_DISK)
    room = max(0, disk.free - disk.total * export.KEEP_FREE)
    if room < size:
        raise CommandError(f"the server needs {size / 2**30:.1f} GiB free on top of 10% of its disk to {doing} {name}, "
                           f"for the archive Incus writes first; it has {room / 2**30:.1f} GiB")


def archives(s: Settings) -> list[str]:
    return [a["name"] for a in json.loads(borg(s, "list", "--json", timeout=600).stdout)["archives"]]


def tidy(s: Settings) -> None:
    """Delete what failed runs left, then old backups: KEEP of each instance's and the server's, and the state
    before a restore for 30 days. Their space comes free at the backup machine's monthly cleanup (at once where
    nothing restricts thinny's key)."""
    listed = json.loads(borg(s, "list", "--consider-checkpoints", "--json", timeout=600).stdout)
    names = []
    for item in listed["archives"]:
        name = item["name"]
        if name.startswith("pending.") or re.fullmatch(r"[^.]+\.(?:instance\.[^.]+|server)\.checkpoint(?:\.\d+)?", name):
            borg(s, "delete", f"::{name}", timeout=3600)
        else:
            names.append(name)
    complete, members = runs(names)
    for unfinished in sorted(set(members) - set(complete)):
        borg(s, "delete", "--glob-archives", f"{unfinished}.instance.*", timeout=3600)
    # The server's first: cut short after them, what is left of a run is incomplete, and the next run deletes it.
    borg(s, "prune", *KEEP, "--glob-archives", f"{RUN_GLOB}.server", timeout=3600)
    for name in sorted({name for names in members.values() for name in names}):
        borg(s, "prune", *KEEP, "--glob-archives", f"*.instance.{name}", timeout=3600)
    borg(s, "prune", "--keep-within", "30d", "--glob-archives", "before-restore.*", timeout=3600)
    borg(s, "compact", timeout=6 * 3600)   # with --append-only it frees nothing, and says nothing


def runs(names: list[str]) -> tuple[list[str], dict[str, list[str]]]:
    """The complete runs among these archives, and each run's instances. A run's name has no dot; an instance named
    server is `<run>.instance.server`."""
    complete, members = [], {}
    for name in names:
        run_name, _, rest = name.partition(".")
        if rest == "server":
            complete.append(run_name)
        elif rest.startswith("instance."):
            members.setdefault(run_name, []).append(rest.removeprefix("instance."))
    return sorted(complete), members


def last_success() -> dt.datetime | None:
    try:
        last = json.loads(STATUS_FILE.read_text(encoding="utf-8")).get("last_success")
    except FileNotFoundError:
        return None
    return dt.datetime.fromisoformat(last) if last else None


def list_backups(s: Settings) -> None:
    """Each complete run with its instances, and the instances' states before a restore: what restore takes."""
    target(s)
    names = archives(s)
    complete, members = runs(names)
    for run_name in complete:
        print(f"{run_name}  {', '.join(sorted(members.get(run_name, []))) or 'no instances'}")
    for name in sorted(name for name in names if name.startswith("before-restore.")):
        print(f"{name}  {name.split('.')[1]} as it was before a restore")


def restore_info(s: Settings, archive_name: str, name: str, *, check_space: bool = True) -> dict:
    info = json.loads(borg(s, "info", "--json", f"::{archive_name}", timeout=600).stdout)["archives"][0]
    details = json.loads(info["comment"])
    size = info["stats"]["original_size"]
    if not isinstance(details, dict):
        raise CommandError(f"{archive_name}: invalid backup metadata")
    if "format" not in details:
        if "tree" in details or "index" in details:
            raise CommandError(f"{archive_name}: missing backup format")
        if check_space:
            check_room(name, size, "restore")
    elif details["format"] in ("files-v1", "files-v2"):
        backup_files.require_support()
        tree = details.get("tree")
        release = details.get("release")
        v2 = details["format"] == "files-v2"
        fields = {"entries", "bytes", "sha256"} | ({"whiteouts"} if v2 else set())
        if (not isinstance(tree, dict) or set(tree) != fields or
                type(tree["entries"]) is not int or tree["entries"] < 1 or
                type(tree["bytes"]) is not int or tree["bytes"] < 0 or
                v2 and (type(tree["whiteouts"]) is not int or not 0 < tree["whiteouts"] < tree["entries"]) or
                not all(isinstance(h, str) and re.fullmatch("[0-9a-f]{64}", h)
                        for h in (tree["sha256"], details.get("index"))) or
                type(details.get("disk_gb")) is not int or details["disk_gb"] < 1 or
                not isinstance(details.get("built_ins"), str) or not isinstance(release, list) or
                len(release) != 2 or not all(isinstance(part, str) for part in release)):
            raise CommandError(f"{archive_name}: invalid {details['format']} metadata")
        if not check_space:
            return details
        # Don't count on compression, sparse extraction or tar freeing files as it goes. Budget directory
        # blocks, xattrs and pax headers, and room for the instance's sparse pool file to grow on import.
        tree_size = max(size, tree["bytes"]) + 16384 * tree["entries"] + 2**24
        growth = min(details["disk_gb"] * 2**30, tree_size + 2**30)
        check_room(name, 2 * tree_size + growth, "restore and stage the uncompressed files of")
        if os.statvfs(instances.SERVER_DISK).f_favail < tree["entries"] + 100:
            raise CommandError(f"{name}: not enough free inodes to stage the restore")
    else:
        raise CommandError(f"{archive_name}: unsupported backup format")
    return details


def restore(s: Settings, reg: Registry, name: str, source: str | None = None) -> None:
    """Put the instance back as it was in a backup (by default, the newest): stop it, back up its state now (the way
    back), replace its container with the backup's, then finish it like a moved instance, at this server's Hermes
    release. RESTORE records each step, so a run again goes on where one stopped."""
    inst = reg.get(name)
    marker = unfinished(name)
    if not marker and (inst.pbx or inst.remote_pbx):   # a replacement must not inherit a live route
        raise CommandError(f"disconnect the shared line first: thinny pbx disconnect {name}")
    target(s)
    cleanup_snapshot()
    if marker:
        if source and marker["archive"] not in (source, f"{source}.instance.{name}"):
            if source != marker.get("fallback") or marker["step"] != "replace" or marker["verified"]:
                raise CommandError(f"{name}: an unfinished restore from {marker['archive']}; cannot switch to {source}")
            details = restore_info(s, source, name)
            marker.update(archive=source, built_ins=details["built_ins"], disk_gb=details["disk_gb"])
            checkpoint(marker)
        if marker["step"] == "stop":
            restore_info(s, marker["archive"], name)
        log(f"{name}: going on with its restore from {marker['archive']}")
    else:
        if inst.state != "active":
            raise CommandError(f"{name} is {inst.state}; only an active instance is restored")
        if update.UNFINISHED.exists():
            raise CommandError("an update is unfinished: run thinny update --all first")
        source_name = pick(archives(s), name, source)
        details = restore_info(s, source_name, name)
        check_release(details["release"])
        original = container_config(name, instances.pool_of(name)).get("volatile.uuid")
        if not original:
            raise CommandError(f"{name}: cannot identify its container")
        marker = {"name": name, "archive": source_name, "built_ins": details["built_ins"], "original": original,
                  "disk_gb": details["disk_gb"], "step": "stop", "verified": {}}
        checkpoint(marker)
    if marker["step"] == "stop":
        check_original(marker)
        instances.stop(name)
        now = dt.datetime.now().replace(microsecond=0)
        fallback = f"before-restore.{name}.{now.isoformat()}"
        archive(s, inst, f"pending.{fallback}", now.astimezone(dt.UTC).replace(tzinfo=None).isoformat(),
                instances.pool_sizes()[instances.pool_of(name)])
        borg(s, "rename", f"::pending.{fallback}", fallback, timeout=600)
        # An archive can carry the original UUID. Mark only the original, after taking its backup.
        run(["incus", "config", "set", name, f"user.thinny.restore={fallback}"])
        marker |= {"fallback": fallback, "step": "delete"}
        checkpoint(marker)
    if marker["step"] == "delete":
        if instances.container_state(name) is not None:
            if marker["fallback"] not in archives(s):
                raise CommandError(f"{name}: missing fallback {marker['fallback']}; not deleting its container")
            restore_info(s, marker["archive"], name)   # recheck space after fallback, including on resume
            check_original(marker)
            run(["incus", "delete", name])   # only the stopped original; its pool stays, for the backup's
        marker["step"] = "replace"
        checkpoint(marker)
    if marker["step"] == "replace":
        if not marker["verified"] and instances.container_state(name) is not None:
            raise CommandError(f"{name}: an unexpected container is in the way of the restore")
        if instances.pool_sizes()[instances.pool_of(name)] < marker["disk_gb"] * 2**30:   # a purged name's new disk
            instances.set_limits(name, None, None, marker["disk_gb"])
        import_container(s, marker, marker["archive"], name)
        if inst.proxy_key:
            proxy.revoke(reg, [inst])
        inst.state, inst.moved, inst.built_ins = "pending", True, marker["built_ins"]
        if remote := marker.get("remote_pbx"):
            inst.shared_pbx = True
            inst.remote_pbx = remote | {"pending": "join"}
        reg.save()
        marker["step"] = "finish"
        checkpoint(marker)
    check_import(name, marker["verified"][name], instances.pool_of(name))
    if inst.state != "active":   # else instance add finished it
        instances.add(s, reg, name, inst.access, inst.url if inst.access == "url" else "")
    RESTORE.unlink()
    print(f"{name} is back as it was in {marker['archive']}. As it was just before, it is in the backup "
          f"{marker['fallback']}: thinny backup restore {name} --from {marker['fallback']}")


def check_original(marker: dict) -> None:
    name = marker["name"]
    config = container_config(name, instances.pool_of(name))
    if config.get("volatile.uuid") != marker["original"] or (
            marker["step"] == "delete" and config.get("user.thinny.restore") != marker["fallback"]):
        raise CommandError(f"{name}: no longer the original container; check Incus and {RESTORE}")


def restore_marker() -> dict | None:
    """Older restores have no proof of which container can be deleted or started. Don't guess."""
    try:
        marker = json.loads(RESTORE.read_text())
        name, phase, verified = marker["name"], marker["step"], marker["verified"]
        # These names become targets of Incus moves and deletes, not just progress messages.
        stages = list(verified.values())
        if "stage" in marker:
            stages.append(marker["stage"])
        if not all(re.fullmatch(r"thinny-restore-[0-9a-f]{32}", value) for value in stages):
            raise ValueError
        if name is None:
            if phase in ("files", "instances") and marker["run"] and isinstance(marker["members"], dict):
                return marker
        elif NAME_RE.fullmatch(name) and phase in ("stop", "delete", "replace", "finish"):
            required = {"archive", "disk_gb", "built_ins", "original"}
            if phase != "stop":
                required.add("fallback")
            if required <= marker.keys() and marker["original"] and (phase != "finish" or name in verified):
                return marker
    except FileNotFoundError:
        return None
    except (ValueError, KeyError, TypeError, AttributeError):
        pass
    raise CommandError(f"unknown restore state in {RESTORE}: check it and Incus manually; "
                       "do not start or delete containers")


def unfinished(name: str | None = "") -> dict | None:
    """Refuse any unfinished restore except the one we're resuming (None: everything, empty: not resuming)."""
    marker = restore_marker()
    if marker and marker["name"] != name:
        raise CommandError(f"the restore of {marker['name'] or 'everything'} is unfinished: run thinny backup restore "
                           f"{marker['name'] or '--all'} again")
    return marker


def pick(names: list[str], name: str, source: str | None) -> str:
    """The archive of the instance: of the run `source`, the state before a restore `source`, or the newest."""
    if source is None:
        complete, members = runs(names)
        found = [run_name for run_name in complete if name in members.get(run_name, [])]
        if not found:
            raise CommandError(f"no backup of {name} (see thinny backup list)")
        return f"{found[-1]}.instance.{name}"
    if f"{source}.server" in names and f"{source}.instance.{name}" in names:
        return f"{source}.instance.{name}"
    if source.startswith(f"before-restore.{name}.") and source in names:
        return source
    raise CommandError(f"no backup {source} of {name} (see thinny backup list)")


def check_release(release: list[str]) -> None:
    """Refuse a backup from a newer Hermes release than this server's (or one it cannot tell): Hermes databases
    cannot be downgraded. An older one's moves on to this server's."""
    def version(tag: str) -> tuple[int, ...] | None:
        return tuple(map(int, m[1].split("."))) if (m := re.fullmatch(r"v?(\d+(?:\.\d+)*)", tag)) else None
    here = (host.release() or ("",))[0]
    if release[0] != here and not (version(release[0]) and version(here) and version(release[0]) < version(here)):
        raise CommandError(f"the backup is of Hermes {release[0] or 'unknown'}, this server runs {here or 'none'}: "
                           "Hermes databases cannot be downgraded")


def checkpoint(marker: dict, path: Path | None = None) -> None:
    """Persist the decision before letting Incus act on it, even across a reboot."""
    path = path or RESTORE
    tmp = path.with_name(f".{path.name}.tmp")
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        f.write(json.dumps(marker) + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    fd = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def container_config(name: str, pool: str) -> dict:
    data = json.loads(run(["incus", "query", f"/1.0/instances/{name}"]).stdout)
    if data["devices"].get("root", {}).get("pool") != pool:
        raise CommandError(f"{name}: not in its expected pool {pool}")
    return data["config"]


def check_import(name: str, stage: str, pool: str) -> None:
    if container_config(name, pool).get("user.thinny.restore") != stage:
        raise CommandError(f"{name}: not the container from this restore; check Incus and {RESTORE}")


def discard_stage(stage: str, pool: str) -> None:
    """Only this attempt's private project and stopped scratch container. Never reuse their names: a client
    killed during upload doesn't necessarily stop Incus working on its behalf."""
    project = ["--project", stage]
    if stage in instances.names("project", "list"):
        containers = instances.names("list", *project)
        profiles = instances.names("profile", "list", *project)
        if stage in containers:
            run(["incus", "delete", stage, *project])
        if render.PROFILE in profiles:
            run(["incus", "profile", "delete", render.PROFILE, *project])
        run(["incus", "project", "delete", stage])
    if instances.container_state(stage) is not None:
        check_import(stage, stage, pool)
        run(["incus", "delete", stage])


def scratch(stage: str) -> Path:
    return Path(instances.SERVER_DISK) / stage


def import_files(s: Settings, archive_name: str, stage: str, pool: str, details: dict) -> None:
    # Never extract into the private outer directory: borg may change the mode and owner of its cwd.
    root = scratch(stage)
    root.mkdir(mode=0o700)
    try:
        container = root / "backup/container"
        container.mkdir(parents=True)
        borg(s, "extract", "--numeric-ids", "--sparse", "--noflags", f"::{archive_name}", cwd=container,
             restrict=True, timeout=ARCHIVE_TIMEOUT)
        index = container / "thinny-index.yaml"
        # Don't open a device, block on a FIFO or follow a link out of staging.
        if not stat.S_ISREG(index.lstat().st_mode):
            raise CommandError(f"{archive_name}: wrong Incus index")
        with os.fdopen(os.open(index, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or \
                    hashlib.file_digest(f, "sha256").hexdigest() != details["index"]:
                raise CommandError(f"{archive_name}: wrong Incus index")
        index.rename(root / "backup/index.yaml")
        groups = {} if details["format"] == "files-v2" else None
        if backup_files.manifest(container, whiteouts=groups) != details["tree"]:
            raise CommandError(f"{archive_name}: incomplete extraction")
        if groups:
            backup_files.prefix(root, groups)
        # --remove-files only consumes disposable staging; every retry extracts from scratch.
        result = run(["bash", "-o", "pipefail", "-c",
                      ('{ cat whiteouts && ' if groups else '{ ') +
                      'tar --format=pax --numeric-owner --sparse --xattrs --xattrs-include="*" --acls '
                      '--remove-files -cf - backup/index.yaml backup/container; } | '
                      'incus import - "$1" --project "$1" --storage "$2" --quiet', "bash", stage, pool],
                     env={"PATH": borg_env(s)["PATH"], "HOME": "/root", "LANG": "C.UTF-8"}, cwd=root,
                     timeout=ARCHIVE_TIMEOUT)
        if result.stderr:
            raise CommandError(f"{archive_name}: warning during import: {printable(result.stderr[-500:])}")
    finally:
        shutil.rmtree(root)


def import_container(s: Settings, marker: dict, archive_name: str, name: str) -> None:
    """Import out of reach of both instance add and the normal autostart profile. Incus 6.0 import has no
    config override, and setting one after the pipeline leaves a window where a reboot starts the import."""
    pool = instances.pool_of(name)
    if name not in marker["verified"]:
        if stage := marker.get("stage"):
            if scratch(stage).exists():
                shutil.rmtree(scratch(stage))
            discard_stage(stage, pool)
        details = restore_info(s, archive_name, name)
        stage = marker["stage"] = "thinny-restore-" + secrets.token_hex(16)
        checkpoint(marker)
        project = ["--project", stage]
        with step(f"{name}: importing its container"):
            run(["incus", "project", "create", stage])
            run(["incus", "profile", "create", render.PROFILE, *project])
            run(["incus", "profile", "set", render.PROFILE, "boot.autostart=false", *project])
            if "format" in details:
                import_files(s, archive_name, stage, pool, details)
            else:
                run(["bash", "-o", "pipefail", "-c", 'borg extract --lock-wait "$1" --stdout "::$2" | '
                     'incus import - "$3" --project "$3" --storage "$4" --quiet', "bash", LOCK_WAIT, archive_name,
                     stage, pool], env=borg_env(s), timeout=ARCHIVE_TIMEOUT)
            run(["incus", "config", "set", stage, "boot.autostart=false", f"user.thinny.restore={stage}", *project])
            run(["incus", "move", stage, *project, "--target-project", "default"], timeout=ARCHIVE_TIMEOUT)
            run(["incus", "profile", "delete", render.PROFILE, *project])
            run(["incus", "project", "delete", stage])
            check_import(stage, stage, pool)
            if "format" in details:
                folder = Path(instances.SERVER_DISK) / "storage-pools" / pool / "containers" / stage
                if instances.container_state(stage) != "STOPPED":
                    raise CommandError(f"{name}: import isn't stopped")
                groups = {} if details["format"] == "files-v2" else None
                if backup_files.manifest(folder, whiteouts=groups) != details["tree"]:
                    raise CommandError(f"{name}: the imported files do not match the backup")
            # An archive can predate disconnection or come from a different tailnet. Never boot its proxy.
            remote = details.get("remote_pbx")
            if device := instances.devices(stage).get(pbx.CLIENT_DEVICE):
                if not remote or device != pbx.client_proxy(remote["server_ip"]):
                    raise CommandError(f"{name}: unexpected {pbx.CLIENT_DEVICE} device in backup")
                run(["incus", "config", "device", "remove", stage, pbx.CLIENT_DEVICE])
            if remote and marker["name"]:
                marker["remote_pbx"] = remote
            marker["verified"][name] = marker.pop("stage")
            checkpoint(marker)
    publish(name, marker["verified"][name])


def publish(name: str, stage: str) -> None:
    """The verification checkpoint precedes the rename. On either side of it, require that exact import."""
    pool = instances.pool_of(name)
    if instances.container_state(name) is None:
        if instances.container_state(stage) is None:
            raise CommandError(f"{name}: the verified container is missing; check Incus and {RESTORE}")
        check_import(stage, stage, pool)
        run(["incus", "move", stage, name])
    check_import(name, stage, pool)


def restore_all(s: Settings, reg: Registry, source: str | None = None) -> None:
    """On a new server, once init connected it to the backups: this server's settings, tokens and instances as they
    were in a run (by default the newest), each instance at the port and address it had, at the Hermes release its
    server ran or was going to; then its certificate authority. RESTORE records how far it got; run again, it goes
    on."""
    target(s)
    marker = unfinished(None)
    if marker and source and source != marker["run"]:
        raise CommandError(f"an unfinished restore from {marker['run']}; cannot switch to {source}")
    fresh = marker is None
    if fresh:
        if reg.instances or reg.pbx_id:
            raise CommandError("this server has instances; restore --all is for a new one (restore them one by one)")
        names = archives(s)
        complete, _ = runs(names)
        run_name = source or (complete[-1] if complete else "")
        if run_name not in complete:
            raise CommandError(f"no complete backup {source} (see thinny backup list)" if source else "no backup yet")
        marker = {"name": None, "run": run_name, "step": "files", "verified": {}}
    if marker["step"] == "files":
        with server_files(s, marker["run"]) as root:
            if fresh:
                marker["members"] = check_run(root, marker["run"], names)   # before anything changes
            for name, backed_up in marker["members"].items():
                if backed_up:
                    restore_info(s, f"{marker['run']}.instance.{name}", name)
            if fresh:
                checkpoint(marker)
            restore_files(root)
        marker["step"] = "instances"
        checkpoint(marker)
    run_name = marker["run"]
    s, reg = settings.load(settings.CONFIG_TOML), Registry.load()   # the old server's
    fix = "in the restored config.toml): correct it with thinny config edit, then run thinny backup restore --all again"
    if not (NETWORK_INTERFACES / s.network_interface).exists():
        raise CommandError(f"this server has no network interface {s.network_interface} (network.interface {fix}")
    # Caddy binds the LAN address, which a new server may not have.
    if any(inst.access == "lan" for inst in reg.current()) and \
            not run(["ip", "-o", "addr", "show", "to", s.lan_address], check=False, timeout=10).stdout.strip():
        raise CommandError(f"this server does not have the address {s.lan_address} (access.lan_address {fix}")
    members = marker["members"]
    if set(members) != {i.name for i in reg.instances.values() if i.state != "removed"}:
        raise CommandError(f"the registry no longer matches {RESTORE}; check both manually")
    names = archives(s)
    for name, backed_up in members.items():   # apply itself works on existing containers
        if stage := marker["verified"].get(name):
            publish(name, stage)
        elif instances.container_state(name) is not None or reg.get(name).state == "active":
            raise CommandError(f"{name}: no verified import; check Incus and {RESTORE}")
        elif backed_up and f"{run_name}.instance.{name}" not in names:
            raise CommandError(f"{run_name} now lacks {name}'s backup")
        elif backed_up and not fresh:
            # Recheck tools and formats before apply. With a leftover stage, only import_container
            # can measure space accurately, after removing both the extraction and the Incus import.
            restore_info(s, f"{run_name}.instance.{name}", name, check_space="stage" not in marker)
    if s.proxy_access != "off":
        # A fresh host has neither the previous host's OAuth sessions nor its Tailscale identity.
        log("CLIProxyAPI deferred: join the tailnet and set this host's key if remote, then run thinny config apply "
            "and sign in again if local")
        s = dataclasses.replace(s, proxy_access="off")
    apply.apply(s)   # firewall, profile and units as the restored config.toml says, before any container starts
    for inst in sorted(reg.instances.values(), key=lambda inst: inst.port):
        if not members.get(inst.name):
            continue
        source_name = f"{run_name}.instance.{inst.name}"
        if inst.name not in marker["verified"]:
            host.write_policy(s, inst.name)   # Incus refuses the container while its policy's folder is missing
            if instances.pool_of(inst.name) not in instances.pool_sizes():
                details = restore_info(s, source_name, inst.name)
                instances.create_pool(inst.name, details["disk_gb"])
            import_container(s, marker, source_name, inst.name)
        proxy.remove_device(inst.name)
        if inst.moved and inst.state == "pending":
            instances.add(s, reg, inst.name, inst.access, inst.url if inst.access == "url" else "")
    with server_files(s, run_name) as root:
        restore_ca(s, reg, root)
    RESTORE.unlink()
    print(f"This server is back as it was in {run_name}. On the backup machine, delete the old server's line in "
          "~/.ssh/authorized_keys.")


def check_run(root: Path, run_name: str, names: list[str]) -> dict[str, bool]:
    """Refuse a run that lacks an active or disabled instance's backup, or whose instances' names this server uses
    for its own containers, pools or accounts."""
    members = {}
    for inst in Registry.load(root / str(STATE_DIR / "instances.json").lstrip("/")).instances.values():
        backed_up = f"{run_name}.instance.{inst.name}" in names
        if inst.state in ("active", "disabled") and not backed_up:
            raise CommandError(f"{run_name} lacks {inst.name}'s backup: restore --all --from another run")
        if inst.state != "removed":
            instances.check_free_name(inst.name)
            members[inst.name] = backed_up
    return members


@contextlib.contextmanager
def server_files(s: Settings, run_name: str):
    """The folder the run's server archive is unpacked in, as it was under /."""
    with tempfile.TemporaryDirectory(dir=STATE_DIR) as root:   # root's only, with tokens
        borg(s, "extract", f"::{run_name}.server", cwd=root, timeout=3600)
        yield Path(root)


def restore_files(root: Path) -> None:
    """Settings, tokens, groups, instances, releases and access traces from the old server; this server keeps its
    own key to the backups. Instances that were active become pending, moved: imported, they finish like moved ones.
    An unfinished update's release is the release, so that every instance only moves forward."""
    def old(path: Path) -> Path:
        return root / str(path).lstrip("/")
    if old(settings.CONFIG_TOML).exists():
        shutil.copy2(old(settings.CONFIG_TOML), settings.CONFIG_TOML)
    if old(settings.SECRETS_ENV).exists():
        path = settings.SECRETS_ENV
        # Like the SSH key to the backups, the remote inference credential belongs to one host.
        lines = [line for line in old(path).read_text().splitlines() if line.partition("=")[0].strip() != proxy.REMOTE_KEY]
        if path.exists():
            lines.extend(line for line in path.read_text().splitlines() if line.partition("=")[0].strip() == proxy.REMOTE_KEY)
        write_file(path, "\n".join(lines) + "\n", 0o600)
    for folder in (settings.CONFIG_TOML.parent / "groups", settings.CONFIG_TOML.parent / "instances", trace.DIR):
        if old(folder).exists():
            shutil.copytree(old(folder), folder, dirs_exist_ok=True)
    for path, into in ((host.RELEASE_FILE, host.RELEASE_FILE), (host.WEBUI_RELEASE_FILE, host.WEBUI_RELEASE_FILE),
                       (update.UNFINISHED, host.RELEASE_FILE),   # its "<tag> <commit> [<instance>]"
                       (update.UNFINISHED_WEBUI, host.WEBUI_RELEASE_FILE)):
        if old(path).exists():
            host.write_release(*old(path).read_text().split()[:2], into)
    reg = Registry.load(old(STATE_DIR / "instances.json"))
    reg.pbx_ip = ""   # the new server does not own the original's Serve listener or ACL
    for inst in reg.instances.values():
        inst.proxy_key = ""
        if inst.state == "active":
            inst.state, inst.moved = "pending", True
            if inst.remote_pbx:
                inst.remote_pbx["pending"] = "join"
    reg.save()


def restore_ca(s: Settings, reg: Registry, root: Path) -> None:
    """The old server's certificate authority, which office PCs trust, in place of the one Caddy made here; Caddy then
    issues the sites' certificates afresh."""
    ca = host.caddy_root_ca().parent
    old = root / str(ca).lstrip("/")
    if not (old.exists() and shutil.which("caddy")):
        return
    run(["systemctl", "stop", "caddy"])
    shutil.rmtree(ca, ignore_errors=True)
    shutil.rmtree(ca.parents[2] / "certificates" / "local", ignore_errors=True)
    shutil.copytree(old, ca)
    run(["chown", "-R", "caddy:caddy", str(ca)])
    run(["systemctl", "start", "caddy"])
    host.reconcile_access(s, reg)   # the office's copy of it
