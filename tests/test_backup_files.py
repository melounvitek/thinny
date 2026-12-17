import os
import shutil
import socket
import stat
import tarfile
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


def test_v1_checksum_is_unchanged_when_checking_for_whiteouts(tmp_path, monkeypatch):
    root = tmp_path / 'rootfs'
    root.mkdir()
    original = os.lstat

    def fixed(path, **kw):
        st = original(path, **kw)
        if path == os.fsencode(root):
            return types.SimpleNamespace(st_mode=0o40755, st_dev=st.st_dev, st_ino=st.st_ino, st_uid=1000, st_gid=1000,
                                         st_mtime_ns=1234567890123456789, st_mtime=1234567890, st_size=0)
        return st

    monkeypatch.setattr(os, 'lstat', fixed)
    monkeypatch.setattr(os, 'listxattr', lambda *args, **kw: [])
    assert files.manifest(tmp_path, snapshot=True, whiteouts={}) == {
        'entries': 1, 'bytes': 0, 'sha256': 'ea0a94ea09825156035518238207a2513c27c564d13fa938874edd4da22f4318'}


@pytest.fixture
def devices(monkeypatch):
    # Model device metadata on ordinary files. No privileges or real device nodes on the test host.
    nodes = {}
    original = os.lstat
    real_stat = os.stat

    def lstat(path, **kw):
        st = original(path, **kw)
        if st.st_ino not in nodes:
            return st
        mode, dev = nodes[st.st_ino]
        fields = {k: getattr(st, k) for k in ('st_dev', 'st_ino', 'st_nlink', 'st_uid', 'st_gid', 'st_mtime',
                                              'st_mtime_ns', 'st_size')}
        return types.SimpleNamespace(**fields, st_mode=mode, st_rdev=dev)
    def metadata(path, **kw):
        if 'dir_fd' in kw and not kw.get('follow_symlinks', True):
            return lstat(path, dir_fd=kw['dir_fd'])
        return real_stat(path, **kw)
    monkeypatch.setattr(os, 'lstat', lstat)
    monkeypatch.setattr(os, 'stat', metadata)

    def make(path, mode=stat.S_IFCHR, dev=0):
        path.touch()
        nodes[path.stat().st_ino] = mode, dev
        return path
    return make


def test_exact_whiteouts_are_bound_to_the_tree_and_strictly_v2(tmp_path, devices):
    root = tree(tmp_path)
    node = devices(root / 'gone')
    before = files.manifest(tmp_path, snapshot=True, whiteouts={})
    assert before['whiteouts'] == 1 and before['bytes'] == 4
    assert files.manifest(tmp_path, whiteouts={}) == before
    with pytest.raises(files.Native):
        files.manifest(tmp_path)
    os.setxattr(node, 'user.note', b'x')
    with pytest.raises(files.Native):
        files.manifest(tmp_path, snapshot=True, whiteouts={})


@pytest.mark.parametrize('path, mode, dev', [('rootfs/node', stat.S_IFCHR, 1), ('rootfs/node', stat.S_IFBLK, 0),
                                             ('templates', stat.S_IFCHR, 0), ('backup.yaml', stat.S_IFCHR, 0)])
def test_no_other_devices_are_allowed(tmp_path, devices, path, mode, dev):
    tree(tmp_path)
    devices(tmp_path / path, mode, dev)
    for snapshot in (True, False):
        with pytest.raises(files.Native):
            files.manifest(tmp_path, snapshot=snapshot, whiteouts={})


@pytest.mark.parametrize('attr, value, directory, accepted', [
    ('impure', b'y', True, True), ('uuid', bytes(range(16)), True, True), ('origin', b'', True, True),
    ('origin', b'', False, True), ('opaque', b'y', True, True), ('opaque', b'x', True, True),
    ('whiteout', b'', False, True), ('origin', b'handle', False, False), ('upper', b'x', True, False),
    ('metacopy', b'', False, False), ('redirect', b'/elsewhere', True, False), ('opaque', b'y', False, False),
    ('uuid', b'short', True, False), ('whiteout', b'value', False, False), ('opaque', b'z', True, False),
])
def test_overlay_metadata_only_limits_v2(tmp_path, devices, attr, value, directory, accepted):
    root = tree(tmp_path)
    target = root if directory else root / 'a'
    if not directory:
        target.touch()
    os.setxattr(target, 'user.overlay.' + attr, value)
    assert files.manifest(tmp_path, snapshot=True, whiteouts={}) == files.manifest(tmp_path)
    devices(root / 'z')
    if accepted:
        expected = files.manifest(tmp_path, snapshot=True, whiteouts={})
        assert expected == files.manifest(tmp_path, whiteouts={})
        os.removexattr(target, 'user.overlay.' + attr)
        assert files.manifest(tmp_path, whiteouts={}) != expected
    else:
        with pytest.raises(files.Native):
            files.manifest(tmp_path, snapshot=True, whiteouts={})


def test_linked_whiteouts_keep_exact_pax_headers_and_directory_times(tmp_path, devices):
    container = tmp_path / 'backup/container'
    root = tree(container)
    first = devices(root / '#1')
    second = root / ('d' * 180) / ('d' * 90) / 'gone\nř'
    second.parent.mkdir(parents=True)
    second.hardlink_to(first)
    os.utime(first, ns=(1234567890123456789,) * 2)
    singleton = devices(root / 'other')
    times = {p: p.stat().st_mtime_ns for p in (root, second.parent)}
    groups = {}
    snapshot = files.manifest(container, snapshot=True, whiteouts={})
    assert snapshot['whiteouts'] == 3 and files.manifest(container, whiteouts=groups) == snapshot
    files.prefix(tmp_path, groups)
    prefix = tmp_path / 'whiteouts'
    assert prefix.stat().st_mode & 0o777 == 0o600
    with tarfile.open(prefix, 'r:') as tar:
        master, alias = tar.getmembers()
        assert tar.offset == prefix.stat().st_size   # no end blocks before GNU tar's stream
    assert master.ischr() and master.devmajor == master.devminor == master.size == master.mode == 0
    assert master.name == str(first.relative_to(tmp_path))
    assert (master.uid, master.gid, master.pax_headers['mtime']) == (os.getuid(), os.getgid(), '1234567890.123456789')
    assert alias.islnk() and alias.linkname == master.name and alias.name == str(second.relative_to(tmp_path))
    assert not first.exists() and not second.exists() and singleton.exists()
    assert all(path.stat().st_mtime_ns == stamp for path, stamp in times.items())
    assert (root / 'file').samefile(root / 'link')


def test_link_groups_must_be_complete_and_stay_inside_staging(tmp_path, devices):
    container = tmp_path / 'backup/container'
    root = tree(container)
    folder = root / 'folder'
    folder.mkdir()
    first = devices(folder / 'one')
    outside = tmp_path / 'outside'
    outside.hardlink_to(first)
    with pytest.raises(files.Native):
        files.manifest(container, snapshot=True, whiteouts={})
    outside.rename(folder / 'two')
    groups = {}
    linked = files.manifest(container, whiteouts=groups)
    folder.rename(outside)
    folder.symlink_to(outside)
    with pytest.raises(OSError):
        files.prefix(tmp_path, groups)
    assert first.samefile(outside / 'two')
    folder.unlink()
    outside.rename(folder)
    (folder / 'two').unlink()
    devices(folder / 'two')
    assert files.manifest(container, whiteouts={}) != linked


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
