# Contributing

Contributions are welcome. Keep each change focused and simple, and consistent with the conventions the two servers
share, which the README describes.

Pull requests target `develop`; `main` holds released versions only. Every pull request adds a line under
`[Unreleased]` in `CHANGELOG.md` that starts with its package, `ifran-mcp:` or `nador-mcp:`. A pull request that users
do not see, such as a change to the tests or to CI, carries the `no-changelog` label instead. Before opening a pull
request, run the checks of the README's "Developing" section; CI runs them too.

The two packages keep a clear boundary. `ifran-mcp` never imports NADOR, and `nador-mcp` never changes the network:
whatever it needs from IFRAN, it asks for through the agent, as `nador_get_ran_settings` does.

Each public method of `IfranTools` or `NadorTools` is one tool, and its Python signature is what the agent sees. The
method's parameters, with their limits (`Field(ge=..., le=...)`) and descriptions, become the tool's input schema, so
the client checks each call against them and the model sees the limits before calling. The return type, a model from
`results.py`, becomes the output schema. The docstring is the description the model reads to choose the tool. A
failure the agent can fix, such as an unknown metric, no open section or an unreachable Prometheus, raises
`ToolError`, so the agent reads the message as a tool error and can try again differently.

Each package is released on its own, from `main`, with a tag `ifran-mcp-v<version>` or `nador-mcp-v<version>` that
matches the version in its `pyproject.toml`. CI then publishes it to PyPI through the GitHub environment
`pypi-ifran-mcp` or `pypi-nador-mcp`, which PyPI's trusted publisher for that package names.
