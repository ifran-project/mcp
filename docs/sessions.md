# Rerunning an agent session

A conversation with an agent cannot be replayed: the same request can lead the agent to other calls, and the chat
does not show everything it did. The servers therefore keep the part that can be replayed, which is the tool calls.
Each server records every call it answers, and `ifran-mcp-export` turns the record of a session into a Python script
that makes the same calls again, without the agent. The script is what you publish next to the results, so that anyone
can run the experiment again and read exactly what it does.

## Only MCP tools by default

The record is complete only if everything the agent does goes through the servers. An agent that also runs shell
commands or edits files acts outside the record, so start the agent with its MCP tools only. With Claude Code, for
example:

```sh
claude --tools "" --strict-mcp-config --mcp-config mcp.json
```

Here `--tools ""` removes Claude Code's built-in tools, such as Bash, file edits and web fetches, while the tools of
the MCP servers stay. `--strict-mcp-config` loads only the servers of `mcp.json`. Commands on the machines and in the
pods then go through `ifran_run_command`, which IFRAN's server offers only when started with `--allow-commands`, and
which is recorded like every other call.

## What is recorded

Each server writes one file per start in the `sessions` folder of its files, by default `~/.ifran-mcp/sessions`, such
as `ifran-20261224T120431Z.jsonl` and `nador-20261224T120432Z.jsonl`. The first line gives the server and the versions
of its packages. Each following line is one tool call: its time, how long it took, the tool, its arguments, and what it
answered, either its result or its error; a call that the client cancelled is recorded as an error. Calls refused by the
rate limit never ran and are not recorded.

A password or a token written in a call is recorded as `<hidden>`, so the script can be shared but needs the value put
back before it runs. Written as a reference to an environment variable, such as `${R2LAB_PASSWORD}`, it is recorded as
it is, and the script runs wherever that variable is set.

## Writing the script

Give `ifran-mcp-export` the session's files, one per server:

```sh
ifran-mcp-export ~/.ifran-mcp/sessions/ifran-20261224T120431Z.jsonl \
    ~/.ifran-mcp/sessions/nador-20261224T120432Z.jsonl -o rerun.py
```

The script starts both servers inside itself, as a notebook can, and makes the calls in the order they were made, each
with its time as a comment. It keeps the pauses between calls that lasted a second or more, so that the sections of an
experiment last as long as they did in the session. Where the agent waited for an action to end with
`ifran_get_actions` or `nador_get_actions`, the script waits for it too, and its other looks at the actions are left
out. A rerun gets new handles, so a handle that one call returned, such as an action or an experiment, is read from
that call's result when a later call passes it. A call that failed in the session is kept as a comment and not made
again. Read the script before you publish it, since it holds every argument the agent wrote, the models included.

## Running it

```sh
python rerun.py rerun-files
```

The folder given, `rerun` by default, takes the place of `~/.ifran-mcp` for the run. Start from an empty folder when
the session started with no network, or from a copy of the files the session started with. The script stops at the
first call that fails. The servers record the rerun as they recorded the session, in the folder's `sessions`, so the
two records can be compared call by call.
