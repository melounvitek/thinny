import pytest
from test_instances import S, incus  # noqa: F401 - the fake Incus fixture

from thinny import instances, update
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
