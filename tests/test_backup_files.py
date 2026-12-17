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
    versions = {"borg": f"borg {borg}\n", "incus": f"Client version: {incus}\nServer version: {incus}\n",
                "setpriv": "tar (GNU tar) 1.35\n"}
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
    versions = {"borg": "borg 1.4.4\n", "incus": f"Client version: {client}\nServer version: {server}\n",
                "setpriv": "tar (GNU tar) 1.35\n"}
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


def test_large_attributes_need_a_native_export(tmp_path):
    root = tree(tmp_path)
    os.setxattr(root / 'file', 'user.large', b'x' * 3100)
    with pytest.raises(files.Native):
        files.manifest(tmp_path, snapshot=True)


def test_only_the_snapshot_omits_sockets_and_their_aliases(tmp_path, monkeypatch):
    root = tree(tmp_path)
    (root / 'scratch').mkdir()
    monkeypatch.chdir(root)   # AF_UNIX limits the length of the path passed to bind
    with socket.socket(socket.AF_UNIX) as stale:
        stale.bind('scratch/SingletonSocket')
    with socket.socket(socket.AF_UNIX) as live:
        live.bind('rfb.sock')
        live.listen()
        alias = tmp_path / os.fsdecode(b'alias\xff')
        alias.hardlink_to(root / 'rfb.sock')
        (root / 'endpoint').symlink_to('rfb.sock')
        snapshot = files.manifest(tmp_path, snapshot=True)
        assert snapshot['entries'] == 6   # original tree, scratch and the symlink
        for path in (alias, root / 'rfb.sock', root / 'scratch/SingletonSocket'):
            with pytest.raises(files.Native, match='special files'):
                files.manifest(tmp_path)   # unexpected on extraction or stopped import
            stamp = path.parent.stat().st_mtime_ns
            path.unlink()
            os.utime(path.parent, ns=(stamp, stamp))   # borg restores directory timestamps
        assert files.manifest(tmp_path) == snapshot


@pytest.mark.parametrize('depth, width', [(478, 1), (15, 230)])
def test_path_limits_apply_to_retained_entries_only(tmp_path, monkeypatch, depth, width):
    parent = tree(tmp_path)
    for _ in range(depth):
        parent /= 'd' * width
        parent.mkdir()
    monkeypatch.chdir(parent)
    path = parent / ('s' * 32)
    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind(path.name)
    files.manifest(tmp_path, snapshot=True)
    path.unlink()
    path.touch()
    with pytest.raises(files.Native, match='deep or long paths'):
        files.manifest(tmp_path, snapshot=True)


@pytest.mark.parametrize("kind", ["file", "symlink", "directory", "fifo"])
def test_non_sockets_with_socket_names_keep_the_usual_rules(tmp_path, kind):
    path = tree(tmp_path) / "home/alice/.hermes/gateway.sock"
    path.parent.mkdir(parents=True)
    before = files.manifest(tmp_path)
    if kind == "fifo":
        os.mkfifo(path)
        with pytest.raises(files.Native):
            files.manifest(tmp_path, snapshot=True)
        return
    if kind == "file":
        path.write_bytes(b"data")
    elif kind == "symlink":
        path.symlink_to("elsewhere")
    else:
        path.mkdir()
        (path / "child").write_bytes(b"nested data")
    recorded = files.manifest(tmp_path, snapshot=True)
    assert recorded == files.manifest(tmp_path)
    assert recorded["entries"] == before["entries"] + (2 if kind == "directory" else 1)


def test_unsupported_path_encodings_fall_back_before_tar_has_to_translate_them(tmp_path):
    root = tree(tmp_path)
    (root / os.fsdecode(b'bad\xff')).touch()
    with pytest.raises(files.Native):
        files.manifest(tmp_path, snapshot=True)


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
        assert files.manifest(tmp_path, snapshot=True) == expected
    else:
        with pytest.raises(files.Native):
            files.manifest(tmp_path, snapshot=True)


def test_read_errors_are_not_a_fallback(tmp_path, monkeypatch):
    tree(tmp_path)
    def failure(*args, **kw):
        raise OSError('input/output error')
    monkeypatch.setattr(os, 'listxattr', failure)
    with pytest.raises(OSError):
        files.manifest(tmp_path, snapshot=True)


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
