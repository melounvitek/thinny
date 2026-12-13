import contextlib
import datetime as dt
import http.server
import json
import os
import re
import shlex
import shutil
import signal
import sys
import threading
import time

import pytest

from thinny import system, trace
from thinny.registry import Instance, Registry, RegistryError
from thinny.system import CommandError

GOOGLE = trace.SHEET_URL   # before any test replaces it


def event(action, name="alice", of="", **context):
    """An instance's lifecycle event, or one of its snapshot or backup `of` ("/snapshots/snap0"), which has no name."""
    return {"type": "lifecycle", "timestamp": "2026-11-14T10:23:45.123456789+01:00",
            "metadata": {"action": action, "source": f"/1.0/instances/{name}{of}", "project": "default",
                         **({} if of else {"name": name}), "context": context,
                         "requestor": {"username": "root", "protocol": "unix", "address": "@"}}}


def request(url, method="GET"):
    """Incus's log line of an API request."""
    return {"type": "logging", "timestamp": "2026-11-14T10:23:45.123456789+01:00",
            "metadata": {"message": "Handling API request", "level": "debug",
                         "context": {"method": method, "url": url, "ip": "@", "protocol": "unix", "username": "root"}}}


def exec_event(cmd):
    """The event of an `incus exec` command line."""
    return event("instance-exec", cmd[2], command=cmd[cmd.index("--") + 1:])


@pytest.fixture
def traced(tmp_path, monkeypatch):
    """alice and bob are instances; plays `incus monitor` with the events given, printed as Incus does."""
    monkeypatch.setattr(trace, "DIR", tmp_path)
    monkeypatch.setattr(trace, "UNSENT", tmp_path / "unsent")
    monkeypatch.setattr(trace, "PROC", tmp_path / "proc")   # no processes but those a test starts
    monkeypatch.setattr(trace, "PYTHON", str(tmp_path / "usr/bin/python3"))
    reg = Registry({name: Instance(name, 9120 + i, "local", state="active") for i, name in enumerate(("alice", "bob"))})
    monkeypatch.setattr(Registry, "load", classmethod(lambda cls, path=None: reg))
    for name in ("alice", "bob"):
        (tmp_path / name).mkdir()

    def monitor(*events):
        text = "".join(json.dumps(e) + "\n\n" for e in events)
        monkeypatch.setattr(trace, "MONITOR", [sys.executable, "-c", f"print({text!r}, end='')"])
        assert trace.run() == 1   # the monitor ended: systemd starts the trace again
    return monitor


def test_an_admins_shell_exec_and_console_are_traced_for_the_host_and_the_instance(traced, tmp_path, capsys):
    traced(event("instance-exec", command=["su", "-l"]),   # incus shell alice
           event("instance-exec", command=["runuser", "-l", "alice"]),
           event("instance-console", type="console"),
           event("instance-exec", "bob", command=["cat", "/home/bob/.hermes/.env"]),
           event("instance-exec", "other", command=["bash"]))   # not an instance
    journal = ["incus exec alice -- su -l", "incus exec alice -- runuser -l alice", "incus console alice",
               "incus exec bob -- cat /home/bob/.hermes/.env", "incus exec other -- bash"]
    assert capsys.readouterr().out.splitlines() == journal
    alice = (tmp_path / "alice/admin-access.log").read_text().splitlines()
    assert [line.split(" ", 1)[1] for line in alice] == journal[:3]
    assert dt.datetime.fromisoformat(alice[0].split(" ")[0]).utcoffset() is not None
    assert (tmp_path / "bob/admin-access.log").read_text().endswith(" incus exec bob -- cat /home/bob/.hermes/.env\n")
    assert not (tmp_path / "other").exists()


def process(tmp_path, pid, *argv):
    """A process in the traced fixture's /proc, of the program `argv[0]` in its stand-in for /."""
    program = tmp_path / argv[0].lstrip("/")
    program.parent.mkdir(parents=True, exist_ok=True)
    program.touch()
    path = tmp_path / "proc" / str(pid)
    path.mkdir(parents=True)
    (path / "exe").symlink_to(program)
    (path / "cmdline").write_bytes(b"".join(arg.encode() + b"\0" for arg in argv))


def test_each_run_of_thinny_is_traced_once_for_each_instance(traced, tmp_path, monkeypatch, capsys):
    process(tmp_path, os.getpid(), "/usr/bin/python3", "/usr/local/sbin/thinny", "doctor")   # this test's
    process(tmp_path, 4712, "/usr/bin/python3", "/usr/local/sbin/thinny", "update", "--scheduled")
    ran = []
    monkeypatch.setattr(system, "run", lambda cmd, **kw: ran.append(cmd))
    system.in_container("alice", ["curl", "https://example.org"])
    traced(exec_event(ran[0]), exec_event(system.as_user_cmd("alice", ["cat", "/home/alice/.hermes/.env"])),
           exec_event(system.as_user_cmd("bob", ["cat", "/home/bob/.hermes/.env"])),
           event("instance-exec", command=["bash"]),
           exec_event(system.as_user_cmd("alice", ["claude", "--version"])),   # still the same run
           event("instance-exec", command=["env", "THINNY=4712", "claude", "update"]),
           exec_event(system.as_user_cmd("alice", ["true"])),   # the two runs at once
           event("instance-exec", command=["env", "THINNY=4712", "true"]))
    journal = ["thinny doctor ran its commands in alice", "thinny doctor ran its commands in bob",
               "incus exec alice -- bash", "thinny update --scheduled ran its commands in alice"]
    assert capsys.readouterr().out.splitlines() == journal
    alice = (tmp_path / "alice/admin-access.log").read_text().splitlines()
    assert [line.split(" ", 1)[1] for line in alice] == [journal[0], *journal[2:]]


def test_a_command_with_thinnys_mark_is_traced_in_full_unless_thinny_runs(traced, tmp_path, capsys):
    process(tmp_path, 4713, "/usr/bin/sleep", "600")
    process(tmp_path, 4716, "/usr/bin/python3", "-c", "import time; time.sleep(600)", "thinny", "doctor")
    process(tmp_path, 4717, "/usr/bin/tail", "/usr/local/sbin/thinny", "-f")
    process(tmp_path, 4718, "/tmp/python3", "/usr/local/sbin/thinny", "-f")   # tail, renamed
    marked = [["env", "THINNY=4713", "cat", "/home/alice/.hermes/.env"],   # not thinny
              ["env", "THINNY=4714", "cat", "/home/alice/.hermes/.env"],   # no such process
              ["env", "THINNY=4716", "true"], ["env", "THINNY=4716", "cat", "/home/alice/.hermes/.env"],
              ["env", "THINNY=4717", "true"], ["env", "THINNY=4717", "cat", "/home/alice/.hermes/.env"],
              ["env", "THINNY=4718", "true"], ["env", "THINNY=4718", "cat", "/home/alice/.hermes/.env"],
              ["env", "THINNY=../4713", "cat", "/home/alice/.hermes/.env"], ["env", "THINNY=1"]]
    traced(*(event("instance-exec", command=command) for command in marked))
    assert capsys.readouterr().out.splitlines() == [f"incus exec alice -- {shlex.join(c)}" for c in marked]


def test_the_mark_of_a_run_of_thinny_that_ended_is_traced_in_full(traced, tmp_path):
    process(tmp_path, 4715, "/usr/bin/python3", "/usr/local/sbin/thinny", "doctor")
    noted = set()
    assert trace.entry(event("instance-exec", command=["env", "THINNY=4715", "true"]), noted) == \
        ("alice", "thinny doctor ran its commands in alice")
    shutil.rmtree(tmp_path / "proc/4715")
    assert trace.entry(event("instance-exec", command=["env", "THINNY=4715", "id"]), noted) == \
        ("alice", "incus exec alice -- env THINNY=4715 id")


def test_other_events_are_not_traced(traced, tmp_path, capsys):
    traced(event("instance-started"), event("instance-snapshot-deleted", of="/snapshots/snap0"),
           request("/1.0/instances/alice?recursion=1"), request("/1.0/instances/alice/exec", "POST"),
           {"type": "logging", "metadata": {"message": "Started operation", "level": "debug", "context": {}}})
    assert capsys.readouterr().out == ""
    assert not (tmp_path / "alice/admin-access.log").exists()


def test_files_snapshots_exports_and_the_console_log_are_traced(traced, tmp_path, capsys):
    traced(request("/1.0/instances/alice/sftp"),   # incus file pull, push, edit or mount
           event("instance-file-retrieved", path="/home/alice/.hermes/.env"),   # the file API, of other clients
           event("instance-file-pushed", path="/etc/hosts"), event("instance-file-deleted", path="/tmp/x"),
           event("instance-snapshot-created", of="/snapshots/snap0"),
           event("instance-backup-created", of="/backups/backup0"),   # incus export
           event("instance-console-retrieved"),
           request("/1.0/instances/bob/sftp?project=default"))
    assert capsys.readouterr().out.splitlines() == [
        "incus file (pull, push, edit or mount) alice", "incus file pull alice/home/alice/.hermes/.env",
        "incus file push alice/etc/hosts", "incus file delete alice/tmp/x", "incus snapshot create alice snap0",
        "incus export alice", "incus console alice --show-log", "incus file (pull, push, edit or mount) bob"]
    assert len((tmp_path / "alice/admin-access.log").read_text().splitlines()) == 7


def test_a_command_stays_one_line_a_terminal_shows_as_it_is(traced, tmp_path):
    traced(event("instance-exec", command=["sh", "-c", "true\n2026-01-01T00:00:00+01:00 nothing\x1b[2J"]))
    assert (tmp_path / "alice/admin-access.log").read_text().split(" ", 1)[1] == \
        "incus exec alice -- sh -c 'true\\n2026-01-01T00:00:00+01:00 nothing\\x1b[2J'\n"


def login(ip="192.0.2.7", **fields):
    return json.dumps({"ts": "2026-12-13T08:14:32.123456+00:00", "event": "login_success", "provider": "basic",
                       "user_id": "alice", "ip": ip, **fields}) + "\n"


@pytest.mark.parametrize("ip,source", [
    ("192.0.2.7", "from 192.0.2.7"), ("2001:db8::1", "from 2001:db8::1"),
    ("127.0.0.1", "(IP unavailable)"), ("::1", "(IP unavailable)"), (None, "(IP unavailable)"),
    ("::ffff:127.0.0.1", "(IP unavailable)"), ("fe80::1%eth0\nforged", "(IP unavailable)"),
    ("proxy", "(IP unavailable)"), (1234, "(IP unavailable)"),
])
def test_a_webapp_sign_in_uses_only_the_time_and_address_from_hermes(ip, source):
    assert trace.sign_in("alice", login(ip, user_id="bob\nforged")) == (
        dt.datetime(2026, 12, 13, 8, 14, 32, 123456, tzinfo=dt.UTC), f"Webapp sign-in to alice {source}")


@pytest.mark.parametrize("line", [login(event="login_failure"), login(event="refresh_success"),
                                   login(event="ws_ticket_minted"), login(ts="yesterday"), login(ts=None),
                                   login(ts="2026-12-13"), "not JSON", "[]", "{}"])
def test_only_successful_sign_ins_with_a_time_are_traced(line):
    assert trace.sign_in("alice", line) is None


@pytest.fixture
def auth_log(traced, tmp_path, monkeypatch):
    """Run the reader as a subprocess in a stand-in for the instance's home."""
    def as_user(name, cmd, **kw):
        assert name == "alice"
        return system.run(cmd, cwd=tmp_path / name, **kw)
    monkeypatch.setattr(trace, "as_user", as_user)
    Registry.load().get("alice").access = "lan"
    Registry.load().get("bob").frontend = "webui"
    path = tmp_path / "alice/.hermes/logs/dashboard-auth.log"
    path.parent.mkdir(parents=True)
    return path


def test_sign_ins_start_now_and_resume_after_a_restart_and_rotation(auth_log):
    started = dt.datetime(2026, 12, 13, tzinfo=dt.UTC)
    noted = []
    auth_log.write_text(login(ts="2026-12-12T00:00:00+00:00") + login() + login(event="refresh_success"))
    trace.poll_sign_ins(started, lambda *args: noted.append(args))
    assert noted == [("alice", *trace.sign_in("alice", login()))]
    with auth_log.open("a") as f:
        f.write(login("192.0.2.8"))   # even at the same timestamp
    auth_log.rename(str(auth_log) + ".2")
    auth_log.with_suffix(".log.1").write_text(login("192.0.2.9"))
    auth_log.write_text(login("192.0.2.10")[:-1])   # still being written
    restarted = started + dt.timedelta(days=1)
    trace.poll_sign_ins(restarted, lambda *args: noted.append(args))
    assert [text.split()[-1] for _, _, text in noted] == ["192.0.2.7", "192.0.2.8", "192.0.2.9"]
    with auth_log.open("a") as f:
        f.write("\n")
    for _ in range(2):
        trace.poll_sign_ins(restarted, lambda *args: noted.append(args))
    assert [text.split()[-1] for _, _, text in noted] == ["192.0.2.7", "192.0.2.8", "192.0.2.9", "192.0.2.10"]


def test_a_restart_before_the_first_read_keeps_the_original_start_time(auth_log):
    start = dt.datetime(2026, 12, 13, tzinfo=dt.UTC)
    trace.poll_sign_ins(start)
    auth_log.write_text(login(ts="2026-12-12T00:00:00+00:00") + login())
    noted = []
    trace.poll_sign_ins(start + dt.timedelta(days=1), lambda *args: noted.append(args))
    assert noted == [("alice", *trace.sign_in("alice", login()))]


def test_a_large_backlog_is_read_in_bounded_batches_without_replaying_history(auth_log):
    started = dt.datetime(2026, 12, 13, tzinfo=dt.UTC)
    auth_log.write_text(login(ts="2026-12-12T00:00:00+00:00") * 105 + login() * 110)
    noted = []
    for _ in range(4):
        before = len(noted)
        trace.poll_sign_ins(started, lambda *args: noted.append(args))
        assert len(noted) - before <= 100
    assert noted == [("alice", *trace.sign_in("alice", login()))] * 110


def test_a_missing_log_and_an_unavailable_instance_do_not_hide_the_first_login(auth_log, monkeypatch, capsys):
    reg = Registry.load()
    reg.instances["down"] = Instance("down", 9119, "local", state="active")
    reg.instances["disabled"] = Instance("disabled", 9118, "local", state="disabled")
    reader = trace.as_user

    def as_user(name, cmd, **kw):
        if name == "down":
            raise CommandError("timeout")
        return reader(name, cmd, **kw)
    monkeypatch.setattr(trace, "as_user", as_user)
    noted = []
    for _ in range(2):
        trace.poll_sign_ins(dt.datetime(2026, 12, 13, tzinfo=dt.UTC), lambda *args: noted.append(args))
        auth_log.write_text(login())
    assert noted == [("alice", *trace.sign_in("alice", login()))]
    assert "down" in capsys.readouterr().err


class Script(http.server.BaseHTTPRequestHandler):
    """A sheet's Apps Script web app as Google serves it: the POST gets a redirect, the script's answer
    comes at the address it points to."""
    def do_POST(self):
        sheet = self.server.sheet
        row = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if sheet.answer == "ok":
            sheet.rows.append(row)
        sheet.tries += 1
        self.send_response(302)
        self.send_header("Location", f"/echo?answer={sheet.answer}")
        self.end_headers()

    def do_GET(self):
        answer = self.path.split("answer=")[1].encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(answer)))
        self.end_headers()
        self.wfile.write(answer)

    def log_message(self, *args):
        pass


@contextlib.contextmanager
def google_sheet():
    """A Google Sheet with its script (README): `rows` it took, `tries` to add one; `answer` other than "ok"
    plays a broken one."""
    server = http.server.HTTPServer(("127.0.0.1", 0), Script)
    url = f"http://127.0.0.1:{server.server_port}/exec"
    server.sheet = type("Sheet", (), {"rows": [], "tries": 0, "answer": "ok", "url": url})()
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    try:
        yield server.sheet
    finally:
        server.shutdown()


@pytest.fixture
def sheet():
    with google_sheet() as found:
        yield found


def waiting(tmp_path, name):
    return sorted((tmp_path / "unsent" / name).glob("*.json"))


def test_webapp_sign_ins_reach_the_journal_log_and_sheet_alongside_incus(auth_log, tmp_path, sheet, monkeypatch,
                                                                       capsys):
    Registry.load().get("alice").trace_sheet = sheet.url
    when = dt.datetime.now(dt.UTC) - dt.timedelta(minutes=5)
    trace.poll_sign_ins(when, lambda *args: pytest.fail("no sign-ins yet"))
    auth_log.write_text(login(ts=when.isoformat()) + login(event="login_failure"))
    monkeypatch.setattr(trace, "SIGN_IN_INTERVAL", 0.02)
    path = tmp_path / "alice/admin-access.log"
    command = f'import time; print({json.dumps(event("instance-console"))!r}, flush=True); time.sleep(3)'
    monkeypatch.setattr(trace, "MONITOR", [sys.executable, "-c", command])
    handlers = {}
    monkeypatch.setattr(signal, "signal", lambda sig, handler: handlers.setdefault(sig, handler))

    def restart(file, content, mode):
        if file.suffix == ".json" and "Webapp" in content:   # after logging, before saving the position
            handlers[signal.SIGTERM](signal.SIGTERM, None)
        return system.write_file(file, content, mode)
    monkeypatch.setattr(trace, "write_file", restart)
    assert trace.run() == 1
    trace.poll_sign_ins(when, lambda *args: pytest.fail("replayed after restart"))
    message = "Webapp sign-in to alice from 192.0.2.7"
    timestamp = when.astimezone().isoformat(timespec="seconds")
    assert sorted(row["entry"] for row in sheet.rows) == [message, "incus console alice"]
    assert {"time": timestamp, "instance": "alice", "entry": message} in sheet.rows
    assert f"{timestamp} {message}" in path.read_text().splitlines()
    assert f"{timestamp} {message}" in capsys.readouterr().out


def test_an_instance_with_a_sheet_gets_each_entry_as_a_row(traced, tmp_path, sheet):
    Registry.load().get("alice").trace_sheet = sheet.url
    traced(event("instance-exec", command=["su", "-l"]), event("instance-console", type="console"),
           event("instance-exec", "bob", command=["su", "-l"]))   # bob has no sheet
    assert not waiting(tmp_path, "alice") and not waiting(tmp_path, "bob")
    assert [(row["instance"], row["entry"]) for row in sheet.rows] == \
        [("alice", "incus exec alice -- su -l"), ("alice", "incus console alice")]
    # the same time as in its file
    assert [f"{row['time']} {row['entry']}" for row in sheet.rows] == \
        (tmp_path / "alice/admin-access.log").read_text().splitlines()


@pytest.mark.parametrize("answer", ["", "<!DOCTYPE html><title>Sign in</title>"])   # down; not open to anyone
def test_rows_a_sheet_did_not_take_wait_and_go_first(traced, tmp_path, sheet, answer):
    Registry.load().get("alice").trace_sheet = sheet.url
    sheet.answer = answer
    traced(event("instance-exec", command=["true"]), event("instance-exec", command=["false"]))
    assert sheet.tries and sheet.rows == [] and len(waiting(tmp_path, "alice")) == 2

    sheet.answer = "ok"
    traced(event("instance-exec", command=["id"]))   # or the trace's start, or its next try
    assert [row["entry"] for row in sheet.rows] == \
        ["incus exec alice -- true", "incus exec alice -- false", "incus exec alice -- id"]
    assert not waiting(tmp_path, "alice")


def test_rows_wait_while_the_registry_cannot_be_read(traced, tmp_path, sheet, monkeypatch):
    reg = Registry.load()
    reg.get("alice").trace_sheet = sheet.url
    tried = []

    def broken(cls, path=None):
        tried.append(True)
        raise ValueError("Expecting value: line 1 column 1 (char 0)")
    monkeypatch.setattr(Registry, "load", classmethod(broken))
    traced(event("instance-exec", command=["true"]))
    assert tried and len(waiting(tmp_path, "alice")) == 1

    monkeypatch.setattr(Registry, "load", classmethod(lambda cls, path=None: reg))
    traced()
    assert [row["entry"] for row in sheet.rows] == ["incus exec alice -- true"]


def test_rows_keep_their_order_when_the_clock_steps_back(traced, sheet, monkeypatch):
    Registry.load().get("alice").trace_sheet = sheet.url
    sheet.answer = ""   # they wait, so their order is the files'
    clock = iter(range(2 * 10**18, 10**18, -10**9))   # a second back at every reading
    monkeypatch.setattr(time, "time_ns", lambda: next(clock))
    traced(event("instance-exec", command=["true"]), event("instance-exec", command=["false"]))
    sheet.answer = "ok"
    traced()
    assert [row["entry"] for row in sheet.rows] == ["incus exec alice -- true", "incus exec alice -- false"]


def test_the_sheet_decides_for_each_row_as_the_registry_is_then(tmp_path, sheet, monkeypatch):
    """`instance trace-sheet` may change the registry while the trace sends."""
    monkeypatch.setattr(trace, "UNSENT", tmp_path)
    connected = Registry({"alice": Instance("alice", 9120, "local", state="active", trace_sheet=sheet.url)})
    states = iter([Registry(connected.instances | {"alice": Instance("alice", 9120, "local", state="active")}),
                   connected, Registry({"alice": Instance("alice", 9120, "local", state="active")})])

    def load(cls, path=None):
        reg = next(states)
        if reg is connected:   # a row written after its sheet was connected
            (tmp_path / "alice/3.json").write_text(json.dumps({"entry": "after"}))
        return reg
    monkeypatch.setattr(Registry, "load", classmethod(load))
    (tmp_path / "alice").mkdir()
    for row, entry in (("1", "before"), ("2", "connected")):
        (tmp_path / "alice" / f"{row}.json").write_text(json.dumps({"entry": entry}))
    trace.send_waiting("alice")   # no sheet yet for 1, its sheet for 2, off again for 3
    assert [row["entry"] for row in sheet.rows] == ["connected"]
    assert sorted(path.name for path in (tmp_path / "alice").iterdir()) == ["3.json"]   # not listed this round


def test_the_trace_goes_on_when_rows_for_sheets_cannot_be_kept(traced, tmp_path, capsys):
    (tmp_path / "unsent").write_text("")   # not a directory: no row can be kept there
    traced(event("instance-exec", command=["true"]), event("instance-exec", command=["false"]))
    assert (tmp_path / "alice/admin-access.log").read_text().count("incus exec alice") == 2
    assert "alice: its sheet misses this entry" in capsys.readouterr().err


@pytest.fixture
def sheets(tmp_path, monkeypatch):
    """Two sheets thinny accepts (only Apps Script URLs in production), and the registry of alice and bob."""
    with google_sheet() as first, google_sheet() as second:
        monkeypatch.setattr(trace, "SHEET_URL", re.compile(f"{re.escape(first.url)}|{re.escape(second.url)}"))
        monkeypatch.setattr(trace, "UNSENT", tmp_path / "unsent")
        monkeypatch.setattr(Registry, "save", lambda self, path=None: None)
        reg = Registry({"alice": Instance("alice", 9120, "local", state="active"),
                        "bob": Instance("bob", 9121, "local", state="disabled")})
        yield reg, first, second


def entries(sheet):
    return [(row["instance"], row["entry"]) for row in sheet.rows]


def test_a_sheet_is_connected_only_once_it_took_a_test_row(sheets):
    reg, first, _ = sheets
    first.answer = "<!DOCTYPE html><title>Sign in</title>"   # not open to anyone
    with pytest.raises(CommandError, match="is it open to anyone"):
        trace.connect_sheet(reg, "alice", first.url)
    assert reg.get("alice").trace_sheet == ""

    first.answer = "ok"
    trace.connect_sheet(reg, "alice", first.url)
    assert reg.get("alice").trace_sheet == first.url
    assert entries(first) == [("alice", "thinny sends this instance's access trace here from now on")]


@pytest.mark.parametrize("url", ["http://192.168.1.1/exec", "https://script.google.com.example.org/macros/s/x/exec",
                                 "https://script.google.com/macros/s/x/exec/../../../../a", "https://example.org/"])
def test_only_a_google_apps_script_url_is_taken(sheets, monkeypatch, url):
    reg, _, _ = sheets
    monkeypatch.setattr(trace, "SHEET_URL", GOOGLE)
    with pytest.raises(CommandError, match="https://script.google.com/macros/s/"):
        trace.connect_sheet(reg, "alice", url)
    assert reg.get("alice").trace_sheet == ""
    assert trace.SHEET_URL.fullmatch("https://script.google.com/macros/s/AKfycbx-1_Z/exec")


def test_a_sheet_that_stops_getting_the_trace_is_told(sheets, tmp_path):
    reg, first, second = sheets
    trace.connect_sheet(reg, "alice", first.url)
    trace.connect_sheet(reg, "alice", second.url)
    assert entries(first)[-1] == ("alice", "thinny stopped sending this instance's access trace here")
    assert entries(second) == [("alice", "thinny sends this instance's access trace here from now on")]

    trace.connect_sheet(reg, "alice", "off")
    assert reg.get("alice").trace_sheet == ""
    assert entries(second)[-1] == ("alice", "thinny stopped sending this instance's access trace here")


def test_a_disabled_instance_gets_no_sheet(sheets):
    reg, first, _ = sheets
    with pytest.raises(RegistryError, match="bob is disabled"):
        trace.connect_sheet(reg, "bob", first.url)
    assert first.rows == []
