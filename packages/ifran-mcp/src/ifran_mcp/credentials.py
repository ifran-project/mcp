"""Credentials: read from the server's environment, and kept out of what the servers write and answer.

A provisioner's parameter can be written ``${NAME}``: it stands for the environment variable ``NAME`` of the server.
The models, the conversation, the session record and the exported script then hold the reference, never the value.
"""

import json
import logging
import os
import re
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import yaml
from ifran.models.deployment import DeploymentModel

HIDDEN = "<hidden>"
HOW_TO_SET = (
    "not in ifran-mcp's environment; the user sets them where the client starts it, before the client itself starts: "
    "exported in its terminal, or as env in .mcp.json, then quits and reopens the client"
)
REFERENCE = re.compile(r"\$\{(\w+)\}")
PASSWORD = re.compile(r"password$|passphrase$|^token$", re.IGNORECASE)  # settings whose value is a credential
# Keys whose whole value is hidden from the agent: SSH and provisioner passwords and tokens, the Kubernetes join
# command, TLS private keys, the UEs' SIM keys.
SECRETS = re.compile(
    r"password|token|secret|passphrase|privatekey|join_command|extra_ansible_vars|authenticationdata", re.IGNORECASE
)


def hide_secrets(value: Any) -> Any:
    """A copy of ``value`` where the values of credential keys are replaced by ``"<hidden>"``."""
    if isinstance(value, dict):
        return {
            key: HIDDEN if SECRETS.search(str(key)) and item is not None else hide_secrets(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [hide_secrets(item) for item in value]
    return value


def missing_variables(model: DeploymentModel) -> list[str]:
    """The environment variables the provisioners refer to that this server does not have.

    A client that does not know a variable gives the text ``${NAME}`` itself as its value.
    """
    text = json.dumps(_provisioners_as_written(model))
    return sorted({name for name in REFERENCE.findall(text) if REFERENCE.search(os.environ.get(name, "${NAME}"))})


def with_credentials(model: DeploymentModel) -> DeploymentModel:
    """A copy of the model whose provisioners have the values of the environment variables they refer to."""
    provisioners = {
        name: type(model.provisioners[name]).model_validate(_replace_references(provisioner))
        for name, provisioner in _provisioners_as_written(model).items()
    }
    return model.model_copy(update={"provisioners": provisioners})


def _provisioners_as_written(model: DeploymentModel) -> dict[str, Any]:
    """The provisioners as plain data, without the defaults, which IFRAN fills in again."""
    return {
        name: provisioner.model_dump(mode="json", exclude_unset=True)
        for name, provisioner in model.provisioners.items()
    }


def _replace_references(value: Any) -> Any:
    """A copy of ``value`` with each ``${NAME}`` replaced by the environment variable, when there is one."""
    if isinstance(value, dict):
        return {key: _replace_references(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_replace_references(item) for item in value]
    if isinstance(value, str):
        return REFERENCE.sub(lambda match: os.environ.get(match[1], match[0]), value)
    return value


def passwords_in(value: Any) -> set[str]:
    """The passwords and tokens written in clear in ``value``; references to variables are not."""
    if isinstance(value, list):
        return set().union(*map(passwords_in, value))
    if not isinstance(value, dict):
        return set()
    found = set()
    for key, item in value.items():
        if isinstance(item, dict | list):
            found |= passwords_in(item)
        elif PASSWORD.search(str(key)) and item not in (None, "", HIDDEN) and not REFERENCE.search(str(item)):
            found.add(str(item))
    return found


def provisioner_passwords(model: DeploymentModel) -> set[str]:
    """The passwords and tokens the model's provisioners hold in clear."""
    return passwords_in({name: p.model_dump(mode="json") for name, p in model.provisioners.items()})


def without_passwords(text: str, passwords: set[str]) -> str:
    """The text with each password replaced, also where it is escaped in JSON, once or twice."""
    for password in sorted(passwords, key=len, reverse=True):
        once = json.dumps(password)[1:-1]
        for written in (json.dumps(once)[1:-1], once, password):
            text = text.replace(written, HIDDEN)
    return text


def arguments_without_passwords(arguments: Any) -> Any:
    """A tool call's arguments with the passwords hidden, also those inside a YAML model."""
    if isinstance(arguments, dict):
        passwords = passwords_in(arguments)
        return {
            key: HIDDEN if isinstance(item, str) and item in passwords else arguments_without_passwords(item)
            for key, item in arguments.items()
        }
    if isinstance(arguments, list):
        return [arguments_without_passwords(item) for item in arguments]
    if isinstance(arguments, str) and "\n" in arguments:
        return _yaml_without_passwords(arguments)
    return arguments


def _yaml_without_passwords(text: str) -> str:
    """A YAML text with its passwords hidden; hidden whole when they cannot be found in it."""
    try:
        passwords = passwords_in(yaml.safe_load(text))
    except yaml.YAMLError:
        return f"{HIDDEN}: not valid YAML" if re.search("password|passphrase|token", text, re.IGNORECASE) else text
    if not all(password in text for password in passwords):
        return f"{HIDDEN}: it holds a password"
    return without_passwords(text, passwords)


@contextmanager
def passwords_hidden(passwords: set[str], folder: Path) -> Iterator[None]:
    """Keep the passwords out of IFRAN's log messages, then out of what Ansible wrote in ``folder`` meanwhile."""

    def hide(record: logging.LogRecord) -> bool:
        """Hide the passwords in a log message, which is kept."""
        record.msg, record.args = without_passwords(record.getMessage(), passwords), ()
        return True

    logger = logging.getLogger("ifran.utils.ansible")
    logger.addFilter(hide)
    start = time.time()
    try:
        yield
    finally:
        logger.removeFilter(hide)
        if passwords:
            _clean_files(folder, passwords, start)


def _clean_files(folder: Path, passwords: set[str], since: float) -> None:
    """Replace the passwords in the files of ``folder`` written since then."""
    for file in folder.rglob("*"):
        if file.is_symlink() or not file.is_file() or file.stat().st_mtime < since - 1:
            continue
        text = file.read_text(encoding="utf-8", errors="surrogateescape")
        cleaned = without_passwords(text, passwords)
        if cleaned != text:
            file.write_text(cleaned, encoding="utf-8", errors="surrogateescape")
