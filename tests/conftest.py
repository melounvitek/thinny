import pytest

from thinny import host, instances, proxy, settings, system


@pytest.fixture(autouse=True)
def no_live_services(monkeypatch):
    execute = system.run_bytes

    def guarded(cmd, **kw):
        if cmd[0] in ("tailscale", "incus", "systemctl", "apt-get", "useradd", "userdel", "nft", "runuser"):
            pytest.fail(f"unmocked {cmd[0]} command")
        return execute(cmd, **kw)

    monkeypatch.setattr(system, "run_bytes", guarded)


@pytest.fixture(autouse=True)
def no_proxy(tmp_path, monkeypatch):
    monkeypatch.setattr(proxy, "STATE", tmp_path / "proxy")
    monkeypatch.setattr(proxy, "HOME", tmp_path / "home")
    monkeypatch.setattr(proxy, "BIN", tmp_path / "bin")
    monkeypatch.setattr(proxy, "GATE_FILE", tmp_path / "inference.json")
    monkeypatch.setattr(host, "PROXY_PUBLICATION", proxy.STATE / "publication")
    monkeypatch.setattr(host, "SYSTEMD", tmp_path / "systemd")


@pytest.fixture(autouse=True)
def no_live_limits(tmp_path, monkeypatch):
    monkeypatch.setattr(instances, "CGROUPS", tmp_path / "cgroups")
    monkeypatch.setattr(instances, "MEMORY_PENDING", tmp_path / "memory-pending")


@pytest.fixture(autouse=True)
def no_dashboard(tmp_path, monkeypatch):
    """Whether this machine runs thinny's dashboard stays out of the tests."""
    monkeypatch.setattr(host, "DASHBOARD_STATE", tmp_path / "dashboard")


@pytest.fixture(autouse=True)
def readable_pool_names(tmp_path, monkeypatch):
    """The tests read each instance's pool as thinny-<name>, and test_a_pool_does_not_name_its_instance the real
    names, from a key in tmp_path."""
    monkeypatch.setattr(instances, "POOL_KEY", tmp_path / "pool-key")
    monkeypatch.setattr(instances, "pool_of", lambda name: f"thinny-{name}")


@pytest.fixture(autouse=True)
def no_secrets(tmp_path, monkeypatch):
    """No test sees this machine's tokens: secrets.env is in tmp_path, and none is in the environment."""
    monkeypatch.setattr(settings, "SECRETS_ENV", tmp_path / "secrets.env")
    for name in settings.SECRETS:
        monkeypatch.delenv(name, raising=False)
