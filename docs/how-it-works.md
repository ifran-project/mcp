# How the two servers work together

The servers never call each other. The agent connected to both does, and what holds them together is a shared set of
conventions and one shared file.

## The same conventions

Both servers are built from the same two modules of `ifran-mcp`. `ifran_mcp.serving` declares the tools and
resources, with their annotations, and handles the rate limit, the pages and serving over stdio or HTTP.
`ifran_mcp.actions` runs actions behind handles. An agent therefore uses both servers the same way.

Each tool's name starts with its server's name, as in `ifran_deploy` or `nador_set_metric`, and each tool does one
thing an agent wants rather than one step of the library underneath. A tool declares its inputs, with their limits,
and its outputs. When something goes wrong that the agent can fix, the tool answers with an error that says what to
do next.

Long work, such as deploying a layer, returns an `action` handle at once. The agent then calls `ifran_get_actions` or
`nador_get_actions` with `wait_seconds` to wait for it to end. Long answers come in pages, and each page gives a
`next_cursor` for the next one. Every change is recorded in a JSON-lines file, `ifran_actions.jsonl` or
`nador_actions.jsonl`, so anyone can see afterwards what the agent did.

State kept between calls, such as an experiment being recorded or a handover being watched, always has an explicit
handle. One tool returns it and the next calls take it, so no state is hidden in the connection.

Every answer is bounded in time window, series, lines and points, and says what it was computed from, such as the
query and the time range. An agent cannot overload Prometheus or Loki or flood its own context this way, and anyone
can check its conclusions.

## One owner per piece of state

IFRAN's server owns the network and writes the deployment model file after each action. NADOR's server only reads that
file (`--ifran-model`), again each time it changes, and writes nothing but its own monitoring state.

## Asking the other server

When NADOR needs settings in the network, it says which ones, and IFRAN applies them. Two NADOR metrics, `ran_kpis`
and `csi`, need such settings in the RAN. `nador_get_ran_settings` gives them as the arguments of `ifran_configure`,
listing for each RAN component the deployment-model fields to set. `ifran_configure` checks these fields and keeps
them, and `ifran_deploy` then deploys the RAN with them. Until IFRAN's file has them, `nador_set_metric` refuses those
metrics and answers with the same `ifran_configure` call, so the agent always knows the next step.
