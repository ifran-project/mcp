"""Fixtures of the tests that run both servers: NADOR's Ansible is recorded instead of reaching a cluster."""

import pytest
from nador import deployment
from support import Ansible


@pytest.fixture
def ansible(monkeypatch: pytest.MonkeyPatch) -> Ansible:
    recorder = Ansible()
    monkeypatch.setattr(deployment, "run_ansible_role", recorder)
    return recorder
