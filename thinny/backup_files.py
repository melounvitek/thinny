"""File archives: a read-only Incus snapshot and its portable import index."""

import contextlib
import hashlib
import importlib.util
import os
import platform
import re
import stat
import tarfile
from pathlib import Path

from . import render
from .system import CommandError, run

# Borg creates special files before we can verify extraction. Linux exempts only character 0:0
# among device nodes from CAP_MKNOD. Never retry unrestricted.
EXTRACT_POLICY = ["setpriv", "--no-new-privs", "--bounding-set=-mknod", "--inh-caps=-mknod", "--ambient-caps=-mknod"]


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
    try:
        version = run([*EXTRACT_POLICY, "tar", "--version"]).stdout
    except (OSError, CommandError) as e:
        raise CommandError("file backups need setpriv with capability support and GNU tar") from e
    if not version.startswith("tar (GNU tar)"):
        raise CommandError("file backups require GNU tar")


class Native(CommandError):
    """An unsupported tree, never a read error. Decide before starting borg."""


def portable_xattr(key: str, value: bytes, st: os.stat_result) -> bool:
    # Only the tested userxattr shapes. In particular a nonempty origin can encode a file handle
    # into the old filesystem. Matching its bytes doesn't mean that copied layers will still work.
    if key.startswith("trusted."):
        return False
    if not key.startswith("user.overlay."):
        return True
    if stat.S_ISDIR(st.st_mode):
        return (key == "user.overlay.opaque" and value in (b"y", b"x") or
                key == "user.overlay.impure" and value == b"y" or
                key == "user.overlay.uuid" and len(value) == 16 or
                key == "user.overlay.origin" and not value)
    return stat.S_ISREG(st.st_mode) and not value and (
        key == "user.overlay.origin" or key == "user.overlay.whiteout" and not st.st_size)


Whiteouts = dict[int, list[tuple[bytes, os.stat_result]]]


def manifest(folder: Path, *, snapshot: bool = False, whiteouts: Whiteouts | None = None) -> dict:
    """Compare a snapshot and the stopped import, without reading regular file contents on backup nights.
    Incus manages the volume directory itself and rewrites backup.yaml. Include templates and metadata too.
    An empty dict allows v2 whiteouts and collects the linked groups for tar. Without any whiteouts
    keep the exact v1 digest."""
    digest = hashlib.sha256()
    links = {}
    entries = size = devices = linked = 0
    portable = True

    def visit(path: bytes, relative: bytes, depth: int):
        nonlocal entries, size, devices, linked, portable
        st = os.lstat(path)
        # A nested btrfs subvolume has its own device, or leaves an empty placeholder in the snapshot.
        # Inode 256 alone can be an ordinary directory when checking extraction on ext4.
        if st.st_dev != device or (stat.S_ISDIR(st.st_mode) and st.st_ino == 2):
            raise Native("nested subvolume")
        if snapshot and stat.S_ISSOCK(st.st_mode):
            return   # borg skips sockets by type. Any socket on extraction or import is unexpected.
        if depth >= 480 or len(relative) > 3500:   # borg recursion, PATH_MAX including staging prefixes
            raise Native("deep or long paths")
        if stat.S_ISCHR(st.st_mode):
            if whiteouts is None or st.st_rdev != 0 or not relative.startswith(b"rootfs/"):
                raise Native("special files")
            if st.st_nlink > 1:
                linked += 1
                if linked > 4096:   # bound the retained paths, stats and extra pax headers
                    raise Native("too many linked whiteouts")
                whiteouts.setdefault(st.st_ino, []).append((relative, st))
        elif not (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode)):
            raise Native("special files")
        if not 0 <= st.st_mtime < 2**33 or st.st_size >= 2**44:
            raise Native("outside staging filesystem limits")
        attrs = []
        for key in sorted(os.listxattr(path, follow_symlinks=False)):
            if not key.isascii() or not key.isprintable() or "=" in key:
                raise Native("non-portable extended attribute name")
            value = os.getxattr(path, key, follow_symlinks=False)
            if whiteouts is not None and not portable_xattr(key, value, st):
                portable = False
            attrs.append((key, value))
        if sum(32 + len(k) + len(v) for k, v in attrs) > 3000:
            raise Native("large extended attributes")
        link = None
        length = 0
        if stat.S_ISCHR(st.st_mode):
            if attrs:
                raise Native("whiteout attributes")
            devices += 1
            if st.st_nlink > 1:
                link = links.setdefault(st.st_ino, relative)
            digest.update(repr((st.st_rdev, st.st_nlink)).encode())
        elif stat.S_ISLNK(st.st_mode):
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
        elif not stat.S_ISREG(os.lstat(base + b"/backup.yaml").st_mode):
            raise Native("unexpected Incus metadata")
    tree = {"entries": entries, "bytes": size, "sha256": digest.hexdigest()}
    if devices:
        if not portable:
            raise Native("unsupported overlay metadata")
        if whiteouts and any(len(group) != group[0][1].st_nlink for group in whiteouts.values()):
            raise Native("incomplete whiteout links")
        tree["whiteouts"] = devices
    return tree


@contextlib.contextmanager
def parent_fd(container: Path, parent: bytes):
    """Stay inside private staging even if a directory is replaced with a symlink."""
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
    fd = os.open(container, flags)
    try:
        for part in parent.split(b"/"):
            if part in (b"", b".", b".."):
                raise CommandError("unsafe whiteout path")
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def prefix(root: Path, groups: Whiteouts) -> None:
    """GNU tar 1.35 writes linked character devices as independent nodes. Emit just these groups
    first, without end blocks, then let tar handle the rest including the real parent directories.
    Only consume verified staging, never the source or Incus's volume."""
    with (root / "whiteouts").open("xb") as stream:
        os.fchmod(stream.fileno(), 0o600)
        for group in groups.values():
            first = ""
            for path, st in group:
                header = tarfile.TarInfo("backup/container/" + path.decode())
                header.type = tarfile.LNKTYPE if first else tarfile.CHRTYPE
                header.linkname = first
                header.devmajor = header.devminor = 0
                header.mode, header.uid, header.gid = stat.S_IMODE(st.st_mode), st.st_uid, st.st_gid
                header.mtime, ns = divmod(st.st_mtime_ns, 10**9)
                header.pax_headers["mtime"] = f"{header.mtime}.{ns:09d}"
                stream.write(header.tobuf(tarfile.PAX_FORMAT, "utf-8"))
                first = first or header.name

    def identity(st):
        return st.st_dev, st.st_ino, st.st_mode, st.st_rdev, st.st_uid, st.st_gid, st.st_mtime_ns

    container = root / "backup/container"
    parents = {}
    for group in groups.values():
        for i, (path, st) in enumerate(group):
            parent, name = path.rsplit(b"/", 1)
            with parent_fd(container, parent) as fd:
                current = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if identity(current) != identity(st) or current.st_nlink != len(group) - i:
                    raise CommandError("staged whiteout changed")
                parents.setdefault(parent, os.fstat(fd))
                os.unlink(name, dir_fd=fd)
    for parent, st in parents.items():
        with parent_fd(container, parent) as fd:
            os.utime(fd, ns=(st.st_atime_ns, st.st_mtime_ns))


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
