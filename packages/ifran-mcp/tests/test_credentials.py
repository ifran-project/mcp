"""Tests of the credentials: read from the environment, and kept out of the files, the errors and the records."""

import json
import logging

import pytest
import yaml
from ifran.deployment import BaseManagement
from ifran.models.deployment import DeploymentModel
from mcp.client import Client

from ifran_mcp import IfranTools, build_server, credentials
from ifran_mcp import tools as mcp_tools

PASSWORD = 'p"ss\\word'  # noqa: S105 - characters that JSON escapes
METAMODEL = "ric: {components: {}}\nrus: {ru: {type: real}, sim_ru: {}}\n"
DEPLOYMENT_MODEL = """
provisioners:
  bi: {type: bi}
  r2lab:
    type: r2lab
    params: {r2lab_slice: my_slice, reservation_params: {email: me@example.org, password: "${R2LAB_PASSWORD}"}}
nodes: {node1: {provisioner: bi}}
rus: {ru: {provisioner: r2lab, vendor: usrp, model: n300}}
"""
SEEN = []


class RefusedLogin(BaseManagement):
    """Fails as R2Lab's login does: the password is in Ansible's files, IFRAN's log and the error."""

    async def provision(self, **kwargs):
        body = self.deployment_model.provisioners["r2lab"].params.token_params.input_body
        SEEN.append(body)
        folder = mcp_tools.Path(self.deployment_model.params.ansible.runner_path, "ru", "env")
        folder.mkdir(parents=True)
        (folder / "extravars").write_text(json.dumps(body))
        (folder / "event.json").write_text(json.dumps({"stdout": json.dumps(body)}))
        logging.getLogger("ifran.utils.ansible").warning("attempt failed: %s", json.dumps(body))
        raise RuntimeError("RU 'ru' provisioning failed.") from RuntimeError(f"422: {json.dumps(body)}")


@pytest.fixture
def server_files(tmp_path, monkeypatch):
    monkeypatch.setattr(mcp_tools, "ProvisioningManagement", RefusedLogin)
    SEEN.clear()
    return tmp_path


def server_on(folder):
    return build_server(IfranTools.from_files(folder / "metamodel.yaml", folder / "deployment_model.yaml"))


async def test_a_password_of_the_environment_is_used_but_never_written_nor_answered(server_files, monkeypatch, caplog):
    monkeypatch.setenv("R2LAB_PASSWORD", PASSWORD)
    async with Client(server_on(server_files)) as client:
        models = {"metamodel": METAMODEL, "deployment_model": DEPLOYMENT_MODEL}
        made = await client.call_tool("ifran_new_network", models)
        assert not made.is_error, made.content[0].text
        started = await client.call_tool("ifran_provision", {"operation": "provision"})
        handle = started.structured_content["action"]
        ended = await client.call_tool("ifran_get_actions", {"action": handle, "wait_seconds": 5})
        deployment = await client.read_resource("ifran://deployment")
    (action,) = ended.structured_content["actions"]
    assert SEEN == [{"email": "me@example.org", "password": PASSWORD, "slice": "my_slice"}]
    assert action["error"].startswith("RU 'ru' provisioning failed.\n422: ")
    assert "<hidden>" in action["error"]
    written = {file: file.read_text() for file in server_files.rglob("*") if file.is_file()}
    assert "${R2LAB_PASSWORD}" in written[server_files / "deployment_model.yaml"]
    assert "<hidden>" in written[server_files / "ansible-runner" / "ru" / "env" / "event.json"]
    everything = [*written.values(), str(action), caplog.text, str(deployment)]
    assert "attempt failed" in caplog.text
    assert not [text for text in everything if "ss\\" in text]


async def test_a_variable_that_is_not_set_is_a_problem_and_a_password_in_clear_a_warning(server_files, monkeypatch):
    monkeypatch.delenv("R2LAB_PASSWORD", raising=False)
    async with Client(server_on(server_files)) as client:
        models = {"metamodel": METAMODEL, "deployment_model": DEPLOYMENT_MODEL}
        missing = (await client.call_tool("ifran_check_network", models)).structured_content
        monkeypatch.setenv("R2LAB_PASSWORD", "${R2LAB_PASSWORD}")  # what a client gives that does not know it either
        unexpanded = (await client.call_tool("ifran_check_network", models)).structured_content
        models["deployment_model"] = DEPLOYMENT_MODEL.replace("${R2LAB_PASSWORD}", "hunter2")
        clear = (await client.call_tool("ifran_check_network", models)).structured_content
    for result in (missing, unexpanded):
        assert any("R2LAB_PASSWORD: not in ifran-mcp's environment" in problem for problem in result["problems"])
    assert clear["ok"], clear["problems"]
    assert any("written in clear" in warning for warning in clear["warnings"])
    (record,) = (server_files / "sessions").iterdir()
    assert "hunter2" not in record.read_text()
    recorded = json.loads(record.read_text().splitlines()[3])["arguments"]["deployment_model"]
    expected = yaml.safe_load(DEPLOYMENT_MODEL.replace("${R2LAB_PASSWORD}", "<hidden>"))
    assert yaml.safe_load(recorded) == expected  # only the password is replaced


@pytest.mark.parametrize(
    ("written", "recorded"),
    [
        ("a: 1\npassword: [", "<hidden>: not valid YAML"),
        ('a: 1\npassword: "a\\u0062c"', "<hidden>: it holds a password"),
        ("a: 1\npassword: ${NAME}", "a: 1\npassword: ${NAME}"),
        ("two lines\nof text", "two lines\nof text"),
    ],
)
def test_a_text_whose_password_cannot_be_found_is_hidden_whole(written, recorded):
    assert credentials.arguments_without_passwords({"model": written}) == {"model": recorded}


def test_a_password_among_the_arguments_is_hidden_and_the_rest_kept():
    arguments = {"components": [{"password": "hunter2", "name": "gnb"}], "token": "abc", "tokens": 3}
    hidden = {"components": [{"password": "<hidden>", "name": "gnb"}], "token": "<hidden>", "tokens": 3}
    assert credentials.arguments_without_passwords(arguments) == hidden


def test_a_model_without_references_is_unchanged_by_the_credentials():
    model = DeploymentModel.model_validate(yaml.safe_load(DEPLOYMENT_MODEL.replace("${R2LAB_PASSWORD}", "hunter2")))
    assert credentials.with_credentials(model) == model
    assert credentials.provisioner_passwords(model) == {"hunter2"}
