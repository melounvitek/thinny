"""The files-v1 instance archive: a read-only Incus snapshot and its portable import index."""

import hashlib
import importlib.util
import os
import platform
import re
import stat
from pathlib import Path

from . import render
from .system import CommandError, run


def require_support() -> None:
    os_info = platform.freedesktop_os_release()
    host = os_info.get("ID"), os_info.get("VERSION_ID")
    # Tested borg series, minimum borg patch and minimum Incus 6.0 patch (client and server).
    ubuntu = {("ubuntu", "24.04"): ("1.2", 8, 0), ("ubuntu", "26.04"): ("1.4", 4, 5)}
    supported = False
    if host == ("debian", "13"):
        supported = (run(["borg", "--version"]).stdout.startswith("borg 1.4.") and
                     "Server version: 6.0." in run(["incus", "version"]).stdout)
    elif host in ubuntu:
        series, min_borg, min_incus = ubuntu[host]
        borg = re.fullmatch(rf"borg {re.escape(series)}\.([0-9]+)", run(["borg", "--version"]).stdout.strip())
        incus = re.fullmatch(r"Client version: 6\.0\.([0-9]+)\nServer version: 6\.0\.([0-9]+)",
                             run(["incus", "version"]).stdout.strip())
        supported = (borg is not None and incus is not None and int(borg[1]) >= min_borg and
                     min(map(int, incus.groups())) >= min_incus)
    if not supported:
        raise CommandError("files-v1 requires Debian 13 (borg 1.4, Incus 6.0), Ubuntu 24.04 (borg 1.2.8, Incus 6.0.0) "
                           "or Ubuntu 26.04 (borg 1.4.4, Incus 6.0.5). Ubuntu accepts these tested versions or later "
                           "stable patches in the same series for borg and both Incus client and server.")
    if not importlib.util.find_spec("yaml"):
        raise CommandError("incremental backups require python3-yaml")


class Native(CommandError):
    """An unsupported tree, never a read error. Decide before starting borg."""


def manifest(folder: Path, *, instance: str | None = None) -> dict:
    """Compare a snapshot and the stopped import, without reading regular file contents on backup nights.
    Incus manages the volume directory itself and rewrites backup.yaml. Include templates and metadata too."""
    # Only the read-only snapshot may have these sockets. Borg skips sockets by type and the gateway
    # recreates them on start. On extraction and before publication, every socket is unexpected.
    gateway = None
    if instance:
        gateway = re.compile(rb"rootfs/home/" + re.escape(instance.encode()) +
                             rb"/\.hermes/(?:gateway|state/gateway\.loop-tick\.[1-9][0-9]*)\.sock")
    digest = hashlib.sha256()
    links = {}
    entries = size = 0

    def visit(path: bytes, relative: bytes, depth: int):
        nonlocal entries, size
        if depth >= 480 or len(relative) > 3500:   # borg recursion, PATH_MAX including staging prefixes
            raise Native("deep or long paths")
        st = os.lstat(path)
        # A nested btrfs subvolume has its own device, or leaves an empty placeholder in the snapshot.
        # Inode 256 alone can be an ordinary directory when checking extraction on ext4.
        if st.st_dev != device or (stat.S_ISDIR(st.st_mode) and st.st_ino == 2):
            raise Native("nested subvolume")
        if stat.S_ISSOCK(st.st_mode) and gateway and st.st_nlink == 1 and gateway.fullmatch(relative):
            return
        if not (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode)):
            raise Native("special files")
        if not 0 <= st.st_mtime < 2**33 or st.st_size >= 2**44:
            raise Native("outside staging filesystem limits")
        attrs = []
        for key in sorted(os.listxattr(path, follow_symlinks=False)):
            if not key.isascii() or not key.isprintable() or "=" in key:
                raise Native("non-portable extended attribute name")
            attrs.append((key, os.getxattr(path, key, follow_symlinks=False)))
        if sum(32 + len(k) + len(v) for k, v in attrs) > 3000:
            raise Native("large extended attributes")
        link = None
        length = 0
        if stat.S_ISLNK(st.st_mode):
            if st.st_nlink != 1:
                raise Native("hardlinked symlink")
            link = os.readlink(path)
        elif stat.S_ISREG(st.st_mode):
            if st.st_nlink > 1:
                link = links.setdefault(st.st_ino, relative)
            length = st.st_size
            if link is None or link == relative:
                size += length
        try:
            relative.decode()
            if link:
                link.decode()
        except UnicodeDecodeError:
            raise Native("non-UTF-8 paths") from None
        entries += 1
        digest.update(repr((relative, st.st_mode, st.st_uid, st.st_gid, st.st_mtime_ns, length, link, attrs)).encode())
        if stat.S_ISDIR(st.st_mode):
            for child in sorted(os.listdir(path)):
                visit(path + b"/" + child, relative + b"/" + child, depth + 1)

    base = os.fsencode(folder)
    device = os.lstat(base).st_dev
    if not stat.S_ISDIR(os.lstat(base + b"/rootfs").st_mode):
        raise CommandError("missing snapshot rootfs")
    for child in sorted(os.listdir(base)):
        if child != b"backup.yaml":
            visit(base + b"/" + child, child, 1)
    return {"entries": entries, "bytes": size, "sha256": digest.hexdigest()}


def index(path: Path, name: str, uuid: str) -> str:
    """Incus updates backup.yaml on the live volume *after* taking the snapshot. Its timestamps must keep
    their original spelling and nanoseconds. Like --instance-only, omit snapshots of the instance and volume."""
    import yaml

    class Loader(yaml.SafeLoader):
        pass

    Loader.add_constructor("tag:yaml.org,2002:timestamp", Loader.construct_scalar)
    config = yaml.load(path.read_bytes(), Loader)
    container, pool = config["container"], config["pool"]
    local = container["config"]
    if (container["name"] != name or not uuid or local.get("volatile.uuid") != uuid or
            container["profiles"] != [render.PROFILE] or pool["driver"] != "btrfs"):
        raise CommandError(f"{name}: unexpected Incus backup metadata")
    if local.get("boot.autostart", "") not in ("", "false"):
        raise CommandError(f"{name}: boot.autostart overrides the restore profile")
    config.pop("snapshots", None)
    config.pop("volume_snapshots", None)
    return yaml.safe_dump(dict(name=name, backend="btrfs", pool=pool["name"], optimized=False,
                               optimized_header=False, type="container", config=config))
