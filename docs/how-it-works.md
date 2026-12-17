# How the two servers work together

The servers never call each other: the agent connected to both does. They share conventions and one file.

- **The same conventions.** Both are built with `ifran_mcp.serving` (tool and resource declarations, annotations, rate
  limit, pages, stdio and HTTP) and `ifran_mcp.actions` (actions with handles). Each tool's name starts with its
  server's (`ifran_deploy`, `nador_set_metric`) and does one thing an agent wants, not one step of the library; it
  declares its inputs, with their limits, and its outputs; errors the agent can fix are tool errors that say what to do
  next; long work returns an `action` handle for `ifran_get_actions` or `nador_get_actions`, which wait for it to end
  with `wait_seconds`; long answers come in pages (`next_cursor`); every change is recorded in a JSON-lines file
  (`ifran_actions.jsonl`, `nador_actions.jsonl`). State kept between calls (an experiment being recorded, a handover
  being watched) has an explicit handle that a tool returns and the next calls take, never hidden per-connection state.
  Every answer is bounded (time window, series, lines, points) and says what it was computed from (query, time
  range), so an agent cannot overload Prometheus or Loki or flood its own context, and its conclusions can be checked.
- **One owner per piece of state.** IFRAN's server owns the network: it writes the deployment model file after each
  action. NADOR's server only reads that file (`--ifran-model`), again each time it changes, and writes only its own
  monitoring state.
- **Asking the other server.** When NADOR needs settings in the network, it says which, and IFRAN applies them.
  `nador_get_ran_settings` gives the settings `ran_kpis` and `csi` need as the arguments of `ifran_configure` (for each
  RAN component, the deployment-model fields to set); `ifran_configure` checks and keeps them before `ifran_deploy`
  deploys the RAN; `nador_set_metric` refuses those metrics, with the same call, until IFRAN's file has them.
