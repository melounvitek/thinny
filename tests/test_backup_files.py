import os
import shutil
import socket
import types

import pytest

from thinny import backup_files as files
from thinny.system import CommandError


@pytest.mark.parametrize("os_id, release, borg, incus, supported", [
    ("debian", "13", "1.4.0", "6.0.4", True),
    ("debian", "13", "1.4.5", "6.0.6", True),
    ("debian", "13", "1.2.8", "6.0.0", False),
    ("debian", "12", "1.4.0", "6.0.4", False),
    ("ubuntu", "24.04", "1.2.8", "6.0.0", True),
    ("ubuntu", "26.04", "1.4.4", "6.0.5", True),
    ("ubuntu", "24.04", "1.2.9", "6.0.0", True),
    ("ubuntu", "24.04", "1.2.10", "6.0.10", True),
    ("ubuntu", "26.04", "1.4.4", "6.0.50", True),
    ("ubuntu", "26.04", "1.4.40", "6.0.5", True),
    ("ubuntu", "24.04", "1.2.7", "6.0.0", False),
    ("ubuntu", "26.04", "1.4.3", "6.0.5", False),
    ("ubuntu", "24.04", "1.4.4", "6.0.5", False),
    ("ubuntu", "26.04", "1.2.10", "6.0.5", False),
    ("ubuntu", "26.04", "2.0.0", "6.0.5", False),
    ("ubuntu", "24.04", "1.2.9rc1", "6.0.0", False),
    ("ubuntu", "26.04", "1.4.5.dev1", "6.0.5", False),
    ("ubuntu", "24.04", "1.2", "6.0.0", False),
    ("ubuntu", "24.04", "1.2.8 extra", "6.0.0", False),
    ("ubuntu", "22.04", "1.2.8", "6.0.0", False),
])
def test_files_support_depends_on_the_host_and_package_combination(monkeypatch, os_id, release, borg, incus, supported):
    monkeypatch.setattr(files.platform, "freedesktop_os_release", lambda: {"ID": os_id, "VERSION_ID": release})
    versions = {"borg": f"borg {borg}\n", "incus": f"Client version: {incus}\nServer version: {incus}\n"}
    monkeypatch.setattr(files, "run", lambda cmd: types.SimpleNamespace(stdout=versions[cmd[0]]))
    monkeypatch.setattr(files.importlib.util, "find_spec", lambda name: name == "yaml")
    if not supported:
        with pytest.raises(CommandError, match="files-v1"):
            files.require_support()
        return
    files.require_support()
    monkeypatch.setattr(files.importlib.util, "find_spec", lambda name: None)
    with pytest.raises(CommandError, match="python3-yaml"):
        files.require_support()


@pytest.mark.parametrize("client, server, supported", [
    ("6.0.5", "6.0.12", True), ("6.0.12", "6.0.5", True),
    ("6.0.4", "6.0.12", False), ("6.0.12", "6.0.4", False),
    ("6.1.0", "6.0.5", False), ("6.0.5", "6.1.0", False),
    ("6.0.6~rc1", "6.0.5", False), ("6.0.5", "6.0.6-rc.1", False),
    ("6.0.5", "unreachable", False), ("6.0.5", "6.0.5\nServer version: 6.0.6", False),
])
def test_ubuntu_checks_both_incus_versions_independently(monkeypatch, client, server, supported):
    monkeypatch.setattr(files.platform, "freedesktop_os_release", lambda: {"ID": "ubuntu", "VERSION_ID": "26.04"})
    versions = {"borg": "borg 1.4.4\n", "incus": f"Client version: {client}\nServer version: {server}\n"}
    monkeypatch.setattr(files, "run", lambda cmd: types.SimpleNamespace(stdout=versions[cmd[0]]))
    monkeypatch.setattr(files.importlib.util, "find_spec", lambda name: name == "yaml")
    if supported:
        files.require_support()
    else:
        with pytest.raises(CommandError, match="files-v1"):
            files.require_support()


def tree(path):
    root = path / 'rootfs'
    root.mkdir(parents=True)
    (root / 'file').write_bytes(b'data')
    (root / 'link').hardlink_to(root / 'file')
    (root / 'symlink').symlink_to('/outside')
    (path / 'backup.yaml').write_text('managed by Incus')
    return root


def test_manifest_checks_the_whole_tree_without_reading_payloads(tmp_path):
    root = tree(tmp_path)
    (root / 'file').chmod(0o644)
    (tmp_path / 'templates').mkdir()
    os.setxattr(root / 'file', 'user.note', b'private')
    stamp = root.stat().st_mtime_ns
    manifest = files.manifest(tmp_path)
    assert manifest['entries'] == 5 and manifest['bytes'] == 4
    (tmp_path / 'backup.yaml').write_text('changed on import')
    assert files.manifest(tmp_path) == manifest
    (root / 'file').chmod(0o600)
    assert files.manifest(tmp_path) != manifest
    (root / 'file').chmod(0o644)
    os.setxattr(root / 'file', 'user.note', b'changed')
    assert files.manifest(tmp_path) != manifest
    os.setxattr(root / 'file', 'user.note', b'private')
    assert files.manifest(tmp_path) == manifest
    (root / 'link').unlink()
    shutil.copy2(root / 'file', root / 'link')
    os.utime(root, ns=(stamp, stamp))
    assert files.manifest(tmp_path) != manifest


@pytest.mark.parametrize('kind', ['socket', 'fifo', 'large xattr', 'path', 'deep'])
def test_an_unsupported_tree_needs_a_native_export(tmp_path, kind):
    root = tree(tmp_path)
    if kind == 'socket':
        with socket.socket(socket.AF_UNIX) as sock:
            sock.bind(str(root / 's'))
    elif kind == 'fifo':
        os.mkfifo(root / 'pipe')
    elif kind == 'large xattr':
        os.setxattr(root / 'file', 'user.large', b'x' * 3100)
    else:
        for _ in range(481 if kind == 'deep' else 16):
            root /= 'd' if kind == 'deep' else 'p' * 230
            root.mkdir()
    with pytest.raises(files.Native):
        files.manifest(tmp_path)


def test_only_the_snapshot_may_have_the_gateways_transient_sockets(tmp_path, monkeypatch):
    home = tree(tmp_path) / "home/alice/.hermes"
    (home / "state").mkdir(parents=True)
    monkeypatch.chdir(home)   # AF_UNIX limits the length of the path passed to bind
    sockets = [home / "gateway.sock", home / "state/gateway.loop-tick.7238.sock"]
    for path in sockets:
        with socket.socket(socket.AF_UNIX) as sock:
            sock.bind(str(path.relative_to(home)))
    snapshot = files.manifest(tmp_path, instance="alice")
    with pytest.raises(files.Native, match="special files"):
        files.manifest(tmp_path)   # unexpected on extraction or import
    with pytest.raises(files.Native):
        files.manifest(tmp_path, instance="bob")

    for path in sockets:   # borg skips sockets but restores their parent directories' timestamps
        stamp = path.parent.stat().st_mtime_ns
        path.unlink()
        os.utime(path.parent, ns=(stamp, stamp))
    assert files.manifest(tmp_path) == snapshot


@pytest.mark.parametrize("relative", [
    "home/bob/.hermes/gateway.sock", "root/.hermes/gateway.sock", "home/alice/tmp/.hermes/gateway.sock",
    "home/alice/.hermes/gateway.sock\n", "home/alice/.hermes/gatewayXsock", "home/alice/.hermes/private.sock",
    "home/alice/.hermes/state/gateway.sock", "home/alice/.hermes/gateway.loop-tick.123.sock",
    *(f"home/alice/.hermes/state/gateway.loop-tick.{pid}.sock" for pid in ("", "0", "01", "-2", "1a", "１")),
])
def test_other_sockets_still_need_native_export(tmp_path, monkeypatch, relative):
    path = tree(tmp_path) / relative
    path.parent.mkdir(parents=True)
    monkeypatch.chdir(path.parent)
    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind(path.name)
        with pytest.raises(files.Native, match="special files"):
            files.manifest(tmp_path, instance="alice")


def test_two_names_for_one_socket_are_not_the_gateways_two_endpoints(tmp_path, monkeypatch):
    home = tree(tmp_path) / "home/alice/.hermes"
    (home / "state").mkdir(parents=True)
    monkeypatch.chdir(home)
    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind("gateway.sock")
        (home / "state/gateway.loop-tick.7.sock").hardlink_to(home / "gateway.sock")
        with pytest.raises(files.Native):
            files.manifest(tmp_path, instance="alice")


@pytest.mark.parametrize("relative", ["gateway.sock", "state/gateway.loop-tick.1.sock"])
@pytest.mark.parametrize("kind", ["file", "symlink", "directory", "fifo"])
def test_non_sockets_at_gateway_paths_keep_the_usual_rules(tmp_path, relative, kind):
    path = tree(tmp_path) / "home/alice/.hermes" / relative
    path.parent.mkdir(parents=True)
    before = files.manifest(tmp_path)
    if kind == "fifo":
        os.mkfifo(path)
        with pytest.raises(files.Native):
            files.manifest(tmp_path, instance="alice")
        return
    if kind == "file":
        path.write_bytes(b"data")
    elif kind == "symlink":
        path.symlink_to("elsewhere")
    else:
        path.mkdir()
        (path / "child").write_bytes(b"nested data")
    recorded = files.manifest(tmp_path, instance="alice")
    assert recorded == files.manifest(tmp_path)
    assert recorded["entries"] == before["entries"] + (2 if kind == "directory" else 1)


def test_unsupported_path_encodings_fall_back_before_tar_has_to_translate_them(tmp_path):
    root = tree(tmp_path)
    (root / os.fsdecode(b'bad\xff')).touch()
    with pytest.raises(files.Native):
        files.manifest(tmp_path)


@pytest.mark.parametrize("inode, other_device, supported", [(256, False, True), (256, True, False), (2, False, False)])
def test_a_subvolume_is_not_just_inode_256_on_the_staging_disk(tmp_path, monkeypatch, inode, other_device, supported):
    root = tree(tmp_path)
    expected = files.manifest(tmp_path)
    original = os.lstat

    def lstat(path, **kw):
        st = original(path, **kw)
        if path == os.fsencode(root):
            return types.SimpleNamespace(st_ino=inode, st_dev=st.st_dev + other_device, st_mode=st.st_mode,
                                         st_uid=st.st_uid, st_gid=st.st_gid, st_size=st.st_size,
                                         st_mtime=st.st_mtime, st_mtime_ns=st.st_mtime_ns)
        return st

    monkeypatch.setattr(os, "lstat", lstat)
    if supported:
        assert files.manifest(tmp_path) == expected
    else:
        with pytest.raises(files.Native):
            files.manifest(tmp_path)


def test_read_errors_are_not_a_fallback(tmp_path, monkeypatch):
    tree(tmp_path)
    def failure(*args, **kw):
        raise OSError('input/output error')
    monkeypatch.setattr(os, 'listxattr', failure)
    with pytest.raises(OSError):
        files.manifest(tmp_path)


def test_the_index_keeps_incuses_timestamps_and_only_the_instance(tmp_path):
    yaml = pytest.importorskip('yaml')
    path = tmp_path / 'backup.yaml'
    path.write_text('''container:
  name: alice
  profiles: [thinny-instance]
  config: {volatile.uuid: original}
  created_at: 2026-12-15T13:46:40.300070502Z
pool: {name: p, driver: btrfs}
snapshots: [{name: nightly}]
volume_snapshots: [{name: nightly}]
''')
    index = yaml.safe_load(files.index(path, 'alice', 'original'))
    assert index['name'] == 'alice' and index['optimized'] is False
    assert index['config']['container']['created_at'] == '2026-12-15T13:46:40.300070502Z'
    assert set(index['config']) == {'container', 'pool'}
    with pytest.raises(CommandError):
        files.index(path, 'alice', 'other')
    path.write_text(path.read_text().replace('volatile.uuid:', 'boot.autostart: "true", volatile.uuid:'))
    with pytest.raises(CommandError, match='autostart'):
        files.index(path, 'alice', 'original')
