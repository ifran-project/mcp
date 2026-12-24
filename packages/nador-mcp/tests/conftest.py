"""Fixtures shared by every test. Builders live in ``support.py``."""

import pytest
from nador import deployment
from support import Ansible, HttpStub


@pytest.fixture(autouse=True)
def files_folder(monkeypatch: pytest.MonkeyPatch, tmp_path):
    """The servers' default folder, and the working folder, in the test's own folder (runs default to ./results)."""
    monkeypatch.setenv("IFRAN_MCP_FILES", str(tmp_path / "files"))
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def ansible(monkeypatch: pytest.MonkeyPatch) -> Ansible:
    """Record every Ansible role NADOR runs instead of reaching a cluster."""
    recorder = Ansible()
    monkeypatch.setattr(deployment, "run_ansible_role", recorder)
    return recorder


@pytest.fixture
def http():
    """A local JSON server; set ``http.routes[path]`` to answer requests."""
    stub = HttpStub()
    yield stub
    stub.close()
