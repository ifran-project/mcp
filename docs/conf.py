"""Sphinx configuration for the documentation of the IFRAN MCP servers (same layout as NADOR's)."""

import asyncio
import contextlib
import inspect
import io
import json
import os
import tempfile
from datetime import date
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from sphinx.ext.apidoc import main as apidoc

from ifran_mcp import IfranTools
from ifran_mcp import server as ifran_server
from nador_mcp import NadorTools
from nador_mcp import server as nador_server

DOCS = Path(__file__).resolve().parent
PACKAGES = DOCS.parent / "packages"

# -- Project information -----------------------------------------------------
project = "IFRAN MCP servers"
author = "The IFRAN MCP contributors"
copyright = f"{date.today().year}, {author}"

# -- General configuration ---------------------------------------------------
root_doc = "index"
extensions = ["sphinx.ext.autodoc", "sphinx.ext.viewcode", "myst_parser"]
autodoc_default_options = {"members": True, "undoc-members": True, "show-inheritance": True, "no-index": True}
autodoc_member_order = "bysource"
source_suffix = {".rst": "restructuredtext", ".md": "markdown"}
myst_enable_extensions = ["colon_fence"]
myst_heading_anchors = 3
exclude_patterns = ["_build"]

# -- HTML output -------------------------------------------------------------
html_title = project
html_short_title = "IFRAN MCP"
html_theme = "furo"


def cell(text: Any) -> str:
    """Text for one cell of a Markdown table."""
    return " ".join(str(text).split()).replace("|", "\\|")


def kind(schema: dict[str, Any]) -> str:
    """A parameter's JSON type, such as ``string``, ``array of integer`` or ``object | null``."""
    if "anyOf" in schema:
        return " | ".join(kind(option) for option in schema["anyOf"])
    if "$ref" in schema:
        return schema["$ref"].rsplit("/", 1)[-1]
    if "enum" in schema:
        return " | ".join(f"`{value}`" for value in schema["enum"])
    if "const" in schema:
        return f"`{schema['const']}`"
    if schema.get("type") == "array" and "items" in schema:
        return f"array of {kind(schema['items'])}"
    return schema.get("type", "any")


def limits(schema: dict[str, Any]) -> str:
    """A parameter's limits, from its schema and the options of its ``anyOf``."""
    words = {
        "minimum": ">=",
        "maximum": "<=",
        "exclusiveMinimum": ">",
        "exclusiveMaximum": "<",
        "minLength": "min length",
        "maxLength": "max length",
        "minItems": "min items",
        "maxItems": "max items",
        "pattern": "pattern",
    }
    found = [f"{word} {schema[key]}" for key, word in words.items() if key in schema]
    found += [limits(option) for option in schema.get("anyOf", []) if limits(option)]
    if "items" in schema and limits(schema["items"]):
        found.append(f"each {limits(schema['items'])}")
    return ", ".join(found)


def tool_section(tool: Any) -> list[str]:
    """One tool: title, annotations, description and parameters."""
    hints = tool.annotations.model_dump(by_alias=True, exclude_none=True) if tool.annotations else {}
    lines = [f"### `{tool.name}`", "", f"**{tool.title}**", "", inspect.cleandoc(tool.description or ""), ""]
    lines += ["Annotations: " + ", ".join(f"`{key}: {str(value).lower()}`" for key, value in hints.items()), ""]
    properties = tool.input_schema.get("properties", {})
    if not properties:
        return [*lines, "No parameters.", ""]
    required = set(tool.input_schema.get("required", []))
    lines += ["| Parameter | Type | Default | Limits | Description |", "| --- | --- | --- | --- | --- |"]
    for name, schema in properties.items():
        default = "required" if name in required else f"`{json.dumps(schema.get('default'))}`"
        row = [f"`{name}`", kind(schema), default, limits(schema), schema.get("description", "")]
        lines.append("| " + " | ".join(cell(value) for value in row) + " |")
    return [*lines, ""]


def options(main: Any) -> str:
    """A command's ``--help``, as argparse prints it."""
    os.environ["COLUMNS"] = "100"  # the same width on every machine
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.suppress(SystemExit):
        main(["--help"])
    return out.getvalue()


async def reference(title: str, server: MCPServer, main: Any, note: str) -> str:
    """The reference page of one server: options, resources, prompts and tools, as the server lists them."""
    lines = [f"# {title}", "", note, "", "## Options", "", "```text", options(main).rstrip(), "```", ""]
    lines += ["## Resources", "", "| URI | Type | Description |", "| --- | --- | --- |"]
    for resource in await server.list_resources():
        lines.append(f"| `{resource.uri}` | {resource.mime_type} | {cell(resource.description)} |")
    lines += ["", "## Prompts", ""]
    for prompt in await server.list_prompts():
        arguments = ", ".join(f"`{a.name}`" + ("" if a.required else " (optional)") for a in prompt.arguments or [])
        lines += [f"- `{prompt.name}` ({prompt.title}): {prompt.description} Arguments: {arguments}."]
    lines += ["", "## Tools", ""]
    for tool in await server.list_tools():
        lines += tool_section(tool)
    return "\n".join(lines)


def generate_reference(_: Any) -> None:
    """Write the reference of both servers from the tools, resources and prompts they serve."""
    folder = DOCS / "reference"
    folder.mkdir(exist_ok=True)
    files = Path(tempfile.mkdtemp())  # no network: the servers list the same tools
    ifran = ifran_server.build_server(
        IfranTools.from_files(files / "metamodel.yaml", files / "deployment_model.yaml"), allow_commands=True
    )
    nador = nador_server.build_server(NadorTools(None, runs=files / "runs"))
    pages = {
        "ifran-mcp": reference(
            "ifran-mcp reference",
            ifran,
            ifran_server.main,
            "Generated from the server. `ifran_run_command` is served only with `--allow-commands`; `--read-only` "
            "leaves out every tool not marked `readOnlyHint: true`, and the prompt.",
        ),
        "nador-mcp": reference(
            "nador-mcp reference",
            nador,
            nador_server.main,
            "Generated from the server. `--read-only` leaves out every tool not marked `readOnlyHint: true`.",
        ),
    }
    for name, page in pages.items():
        (folder / f"{name}.md").write_text(asyncio.run(page), encoding="utf-8")


def generate_api_reference(_: Any) -> None:
    """Write the API reference of both packages, with their source, from their docstrings."""
    folder = DOCS / "reference" / "api"
    for package in ("ifran_mcp", "nador_mcp"):
        source = PACKAGES / package.replace("_", "-") / "src" / package
        options = ["--force", "--separate", "--module-first", "--tocfile", "index"]
        apidoc([*options, "-o", str(folder / package), str(source)])
    (folder / "index.rst").write_text(
        "API reference\n=============\n\n"
        "Generated from the docstrings of both packages; each module links to its source.\n\n"
        ".. toctree::\n   :maxdepth: 2\n\n   ifran_mcp/index\n   nador_mcp/index\n",
        encoding="utf-8",
    )


def setup(app: Any) -> None:
    """Generate the reference pages before Sphinx reads the sources."""
    app.connect("builder-inited", generate_reference)
    app.connect("builder-inited", generate_api_reference)
