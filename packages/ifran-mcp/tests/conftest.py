"""Fixtures of every test: no pod is read, and no machine is provisioned, on a real cluster."""

import pytest

from ifran_mcp import tools


@pytest.fixture(autouse=True)
def no_cluster(monkeypatch):
    """Deployed pods stay up, and IFRAN's provisioning is the fake manager's."""

    async def none_failing(base, components):
        return []

    async def provision(manager, resources=None):
        await manager.provision(resources=resources, quiet=True)

    monkeypatch.setattr(tools, "failing_pods", none_failing)
    monkeypatch.setattr(tools, "provision_machines", provision)
