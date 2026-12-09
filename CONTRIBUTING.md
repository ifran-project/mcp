# Contributing

Contributions are welcome. Keep each change focused, simple and consistent with the two servers' conventions
(see the README).

- **Branches.** Pull requests target `develop`; `main` holds released versions only.
- **Changelog.** Every pull request adds a line under `[Unreleased]` in `CHANGELOG.md`, naming its package
  (`ifran-mcp:` or `nador-mcp:`). A pull request users do not see (tests, CI) carries the `no-changelog` label instead.
- **Checks.** Before opening a pull request, run the checks of the README's "Developing" section; CI runs them too.
- **Boundaries.** `ifran-mcp` never imports NADOR. `nador-mcp` never changes the network: what it needs from IFRAN, it
  asks for through the agent (see `nador_get_ran_settings`).
- **Tools.** Each public method of `IfranTools` or `NadorTools` is one tool:
  - its parameters, with their limits (`Field(ge=..., le=...)`) and descriptions, are the tool's input schema: the
    client checks a call against it, and the model sees the limits before calling;
  - its return type, a model of `results.py`, is its output schema;
  - its docstring is the description the model reads to choose the tool;
  - a failure the agent can fix (unknown metric, no section open, Prometheus unreachable...) raises `ToolError`: the
    agent reads the message as a tool error and can try again differently.
- **Releases.** Each package is released on its own, from `main`, with a tag `ifran-mcp-v<version>` or
  `nador-mcp-v<version>` matching the version in its `pyproject.toml`; CI publishes it to PyPI, through the GitHub
  environment `pypi-ifran-mcp` or `pypi-nador-mcp` that PyPI's trusted publisher of that package names.
