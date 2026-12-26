import pytest
from test_instances import S, incus  # noqa: F401 - the fake Incus fixture

from thinny import checks, host, instances, render, update
from thinny.registry import Registry
from thinny.system import CommandError


def test_a_shared_client_needs_no_local_phone_stack_even_after_resume_and_update(incus):
    reg = Registry()
    incus.default_models.clear()
    with pytest.raises(CommandError, match="model"):
        instances.add(S, reg, "alice", "local", shared_pbx=True)
    incus.default_models["openai-codex"] = "m1"
    instances.add(S, reg, "alice", "local")
    update.install(S, reg.get("alice"), "v3", "abc123")
    assert incus.ran("hermes plugins install https://github.com/melounvitek/hermes-3310")
    assert not any("docker" in cmd or "install-asterisk" in cmd for cmd in incus.calls)
    assert not instances.env_values("alice").get("SIP_USER")
    incus.calls.clear()
    instances.add(S, reg, "bob", "local")
    assert incus.ran("docker.io docker-cli")


def test_only_enrolled_gateways_can_open_tls_and_only_the_pbx_can_reply(tmp_path, monkeypatch, incus):
    monkeypatch.setattr(host, "FIREWALL_FILE", tmp_path / "thinny.nft")
    monkeypatch.setattr(host, "run", incus.run)
    reg = Registry()
    reg.pbx_id = "owned"
    for name in ("alice", "bob", "carol", "dave"):
        inst = reg.add(name, "local", S.port_range)
        inst.state = "disabled" if name == "dave" else "active"
        if name != "bob":
            inst.pbx = {"token": name}
    host.firewall(S, reg)
    rules = host.FIREWALL_FILE.read_text()
    assert 'oifname "eth0" ip saddr 10.78.1.1 masquerade' in rules
    forward = checks.table_parts(rules)[0]["forward"]
    allowed = [r for r in forward if r.endswith(" accept")]
    assert len(allowed) == 4
    for port, ip in [(9120, "10.78.0.1"), (9122, "10.78.0.3")]:
        assert (f'iifname "thinny-{port}" oifname "thinny-pbx" ip saddr {ip} ip daddr 10.78.1.1 '
                'tcp dport 9443 accept') in allowed
        assert (f'iifname "thinny-pbx" oifname "thinny-{port}" ip saddr 10.78.1.1 ip daddr {ip} '
                'tcp sport 9443 ct state established accept') in allowed
    assert forward.index(allowed[-1]) < forward.index('iifname "thinny-*" oifname != "eth0" drop')
    assert 'oifname "thinny-pbx" tcp dport 9443 drop' in forward
    assert render.firewall("eth0", [], Registry()) == render.firewall("eth0", [])


def test_private_registry_keeps_routes_and_ownership_not_in_repr(tmp_path):
    reg = Registry()
    reg.pbx_id = "owned"
    inst = reg.add("alice", "local", S.port_range)
    inst.pbx = {"token": "test-secret"}
    path = tmp_path / "instances.json"
    reg.save(path)
    loaded = Registry.load(path)
    assert loaded.pbx_id == "owned" and loaded.get("alice").pbx == inst.pbx
    assert "test-secret" not in repr(loaded.get("alice"))
    assert path.stat().st_mode & 0o777 == 0o600
