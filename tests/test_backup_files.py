import os
import shutil
import socket
import types

import pytest

from thinny import backup_files as files
from thinny.system import CommandError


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
