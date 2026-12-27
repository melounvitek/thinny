import json
import os
import subprocess

import pytest

from thinny import pbx
from thinny.system import CommandError

IP = "100.80.1.5"
TOKEN = "ab" * 32
ROUTE = {"allowed_callers": ["420777000111"], "menu_label": "Jana"}


def leaf(addresses="IP:10.78.1.1,IP:127.0.0.1", ca="FALSE"):
    return subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "365",
                           "-subj", "/CN=thinny-pbx", "-addext", f"subjectAltName={addresses}", "-addext",
                           f"basicConstraints=critical,CA:{ca}", "-keyout", os.devnull],
                          capture_output=True, text=True, check=True).stdout


@pytest.fixture(scope="module")
def cert():
    return leaf()


@pytest.fixture
def invite(tmp_path, cert):
    path = tmp_path / "jb.json"
    path.write_text(json.dumps({"version": 1, "id": "jb-hermes", "token": TOKEN, "server_ip": IP,
                                "certificate": cert, "revision": pbx.PIN, "route": ROUTE}))
    path.chmod(0o600)
    return path


def test_read_only_one_private_server_export(invite):
    assert pbx.invitation(invite) == json.loads(invite.read_text())


@pytest.mark.parametrize("problem", ["world", "owner", "link", "fifo", "huge", "duplicate", "syntax", "nested"])
def test_private_file_only(invite, problem, monkeypatch):
    if problem == "world":
        invite.chmod(0o640)
    elif problem == "owner":
        monkeypatch.setattr(os, "geteuid", lambda: -1)
    elif problem == "link":
        invite.symlink_to(invite.rename(invite.with_suffix(".old")))
    elif problem == "fifo":
        invite.unlink()
        os.mkfifo(invite, 0o600)
    elif problem == "huge":
        invite.write_text(invite.read_text() + " " * 100000)
    elif problem == "duplicate":
        invite.write_text('{"token":"bad",' + invite.read_text()[1:])
    elif problem == "syntax":
        invite.write_text(TOKEN)
    else:
        invite.write_text("[" * 2000)
    with pytest.raises(CommandError) as error:
        pbx.invitation(invite)
    assert TOKEN not in str(error.value)


@pytest.mark.parametrize("change", [
    {"version": True}, {"version": 2}, {"revision": pbx.PIN[:12]}, {"id": "thinny-pbx"}, {"id": TOKEN},
    {"token": "ab" * 31}, {"token": "x" * 64}, {"server_ip": "127.0.0.1"}, {"server_ip": "100.128.0.1"},
    {"server_ip": IP + ":123"}, {"server_ip": "100.100.100.100"}, {"server_ip": 1682964741}, {"port": 9443},
    {"route": []}, {"route": ROUTE | {"home_number": "420777000111"}}, {"route": ROUTE | {"menu_label": None}},
    {"route": ROUTE | {"menu_label": "bad\nname"}}, {"route": ROUTE | {"allowed_callers": []}},
    {"route": ROUTE | {"allowed_callers": ["+420777000111"]}}, {"route": ROUTE | {"allowed_callers": [1]}},
    {"route": ROUTE | {"allowed_callers": ["420777000111", "777000111"]}},
    {"route": ROUTE | {"allowed_callers": ["420777000111"] * 2}},
])
def test_accept_only_exact_inbound_contract(invite, change):
    invite.write_text(json.dumps(json.loads(invite.read_text()) | change))
    with pytest.raises(CommandError) as error:
        pbx.invitation(invite)
    assert TOKEN not in str(error.value)


@pytest.mark.parametrize("bad", ["local", "loopback", "ca", "chain", "private", "invalid"])
def test_require_one_dual_san_leaf(invite, cert, bad):
    if bad == "local":
        cert = leaf("IP:10.78.1.1")
    elif bad == "loopback":
        cert = leaf("IP:127.0.0.1")
    elif bad == "ca":
        cert = leaf(ca="TRUE")
    elif bad == "chain":
        cert += cert
    elif bad == "private":
        cert += f"-----BEGIN PRIVATE KEY-----\n{TOKEN}\n"
    else:
        cert = cert[:50] + "!" + cert[51:]
    invite.write_text(json.dumps(json.loads(invite.read_text()) | {"certificate": cert}))
    with pytest.raises(CommandError) as error:
        pbx.invitation(invite)
    assert TOKEN not in str(error.value)
