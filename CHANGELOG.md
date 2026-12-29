# Changelog

All notable changes to the two packages are documented in this file, each line naming its package.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and both packages adhere to
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Security
- `ifran-mcp`: a provisioner's parameters can refer to environment variables of the server, such as
  `${R2LAB_PASSWORD}`. The value is only read when an action runs, so it is not in the conversation, the saved model,
  the session record or the exported script. A password written in clear gives a warning.
- `ifran-mcp`: the provisioners' passwords and tokens are removed from Ansible's files when an action ends, and from
  its error and IFRAN's log messages. Ansible kept R2Lab's password in `ansible-runner`, and a refused login printed it.
- Both servers: the session record hides the passwords and tokens written in a call's arguments.

### Added
- `nador-mcp`: a profile can be as short as `metrics: [rtt, throughput]`. The other metrics are off, the options left out
  take their defaults, and the targets are found in the network.
- `ifran-mcp`: `ifran_ping` takes `options` of ping, such as the interval and the size, and up to 1000 requests.
- `nador-mcp`: `nador_run_traffic` takes iperf3 `options`, such as the number of streams or UDP at a bitrate, and gives
  UDP's loss and jitter. By default it uses 4 TCP streams instead of one. It needs the NADOR version whose `Iperf` takes
  them.
- `ifran-mcp`: `ifran_prepare_fronthaul` prepares a Benetel RU and the machine of its gNB or DU with the Ansible roles of
  IFRAN's `examples/benetel`. The RAN is refused until it is done, and again when the radio settings change after it.
- `ifran-mcp`: an OAI gNB or DU on an O-RAN 7.2 RU gets a chart with the fronthaul of IFRAN's example and the metrics
  parser of NADOR's charts.
- `ifran-mcp`: `ifran://examples/benetel` is a whole network on a Benetel RU of R2Lab, and the guide explains it.
- `ifran-mcp`: `ifran_check_network` finds an O-RAN 7.2 RU whose gNB or DU lacks its fronthaul settings, CPUs of its own
  or hugepages, an R2Lab login without its email, password or slice, and an environment variable that is not set. It
  warns about an RU without its vendor and model, which IFRAN takes for a USRP B210, and about COTS UEs left with
  IFRAN's default SIM keys.
- `nador-mcp`: the Kubernetes Secret that `tcp_flows` names is created when it is missing, and the check and the guide
  say that `identity_secret` is a name.
- `nador-mcp`: `nador_check_profile` and `nador_get_ran_settings` warn about an OAI component whose own chart has no
  metrics parser, from which `ran_kpis` gets nothing.
- `ifran-mcp`: `ifran_deploy` fails when the pods of a layer do not stay ready for 20 s, and names them. A gNB that
  crashed at start was reported as deployed, because it had been ready for a second.
- `ifran-mcp`: `ifran_check_network` warns about an AMF that no gNB connects to, and asks for the slices of a UE only on
  the AMF of its gNB.
- `nador-mcp`: `nador_check_profile` refuses a target whose container is not the one of IFRAN's charts.
- `nador-mcp`: an experiment collects the CSI file when `csi` is monitored.

### Changed
- `ifran-mcp`: `ifran_ping` finds the interface of each UE's 5G session, so `interface` is optional.
- `ifran-mcp`: gNBs that share a `gnbId` are a warning of `ifran_check_network`, no longer a problem.
- `ifran-mcp`: `ifran_get_status` always says what to do next (`next`), not only without a network, and both servers'
  instructions tell the agent to work out the steps itself from what the user wants.
- `ifran-mcp`: `ifran_manage_ues` refuses a phone that is not provisioned, or not configured before it connects, and says
  which phones it left as they were.
- `nador-mcp`: `nador_run_traffic` uses the `test_port` of `upf_transit` when it is monitored, the only one it measures.
- Both servers: with no network, or no monitoring, `ifran_get_status` and `nador_get_monitoring` answer with an empty
  state and what to do next, instead of an error. `nador_check_profile` and `nador_get_ran_settings` say to make a network
  first, instead of naming a missing file.
- `ifran-mcp`: `ifran_check_network` reports every undefined slice at once, with its field, and the guide says which lists
  of the NSSF and the NRF a network without a slice named `internet` needs.
- `ifran-mcp`: the guide and the `new_network` prompt say to leave the RIC out unless the user asks for one.
- `nador-mcp`: `nador_get_ran_settings` works before any monitoring is deployed.
- `nador-mcp`: for `csi`, the RAN settings pin a gNB or DU without a node to a RAN node, and come all at once.
- Both servers: Ansible's runs and their logs go to an `ansible-runner` folder next to IFRAN's deployment model file,
  by default `~/.ifran-mcp/ansible-runner`, instead of `~/ifran/ansible-runner`. A `params.ansible.runner_path` written
  in the deployment model still wins.
- `nador-mcp`: `nador_search_logs` returns the LogQL query it ran as `query`, formerly `selector`.
- `nador-mcp`: the instructions and the profile guide say to ask which metrics the user wants and to turn on nothing
  else, in which order to deploy the RAN, the monitoring and the UEs, and to ask before a step that redeploys any of
  them. An agent copied the guide's example and turned on every metric.
- `nador-mcp`: `nador_set_metric` and `nador_get_ran_settings` fill the options left out with their defaults, and
  `nador_set_metric` refuses wrong options in the call, not in a background action. A `peer` can be a node's name.
  For `ran_kpis` and `csi` on a deployed RAN, both give the steps in order (`steps`): UEs and RAN removed, RAN
  configured and deployed again, the metric, then the UEs.
- `nador-mcp`: `nador_run_traffic` answers at once for tests lasting 60 s in all, down from 120 s: with the iperf3
  setup, a longer call passed 120 s and went to the background.
- Both servers: `<server>_get_actions` waits at most 110 s (`wait_seconds`), and the guides say 100. MCP clients
  move calls past 120 s to the background, so a 300 s wait never answered.
- `ifran-mcp`: the guide and the instructions say how to add a slice end to end, that `extra_path` is a parameter of
  every provisioner, how to change a deployed network, and to deploy layer by layer when NADOR monitors it (monitoring
  before the UEs), asking which metrics first. The `new_network` prompt asks about monitoring.

### Fixed
- `ifran-mcp`: `ifran_provision` no longer books R2Lab while an RU or a phone is in use, because IFRAN powers them off
  after a booking. It books from now, not from the past time in the saved model, and tries a refused login once.
- `ifran-mcp`: configuring a phone again sends its new settings, and `ifran_update_network` says which phones need it.
  IFRAN skipped a phone configured before, which kept its old slice.
- `ifran-mcp`: `ifran_prepare_fronthaul` keeps the MAC addresses of the SR-IOV interfaces it creates, as IFRAN's branch
  `benetel-vf-mac` does. udev could rewrite them, which left the DU without uplink from the RU.
- `ifran-mcp`: `ifran_prepare_fronthaul` can run again on a machine; cloning linuxptp failed the second time.
- `ifran-mcp`: `ifran_ping` says why a ping failed on each UE, and a long error keeps its end, where the reason is.
- `ifran-mcp`: an environment variable that the client passed on as the text `${NAME}` counts as missing.
- `ifran-mcp`: the check says that two Open5GS AMFs share an identity when only their pointers differ.
- `nador-mcp`: when `nador_deploy_monitoring` fails, what it installed can be read and `nador_remove_monitoring` removes
  it. The server forgot it. The logs can also be read while it deploys.
- `nador-mcp`: `nador_check_profile` lists a `peer` without an address with the other problems, not alone as an error.
- `ifran-mcp`: `ifran_check_network` accepts a network with a real RU. It said that the RU was not provisioned.
- `ifran-mcp`: an action that fails says why, not only on which machine, and provisioning gives the reason of each
  machine that failed instead of the first one's name.
- `ifran-mcp`: the check lists every value a field accepts on one line, takes `end_time` as a known parameter, and does
  not warn about a node with `roles: []`.
- Both servers: `<server>_get_actions` still knows the actions of before a restart, and says which one a restart
  interrupted.
- Both servers: a call that the client cancels is in the session record.
- `nador-mcp`: a profile can name a node as `peer`, as the guide says, and the check says when the node has no address.
- `nador-mcp`: a profile that watches several gNBs or UPFs no longer needs `images.controller`.
- `nador-mcp`: the check says that the core is not deployed, instead of "namespace is unresolved", and
  `nador://network` says how to make a network when there is none.
- `nador-mcp`: the README links to NADOR's guides on GitHub Pages, and to the repository's README by its address,
  which also works on PyPI.
- `ifran-mcp`: from a notebook, `IfranTools(metamodel, deployment_model, file)` keeps the models it is given. When
  older model files were already next to `file`, the first call replaced the models with those files.
- `nador-mcp`: with no monitoring deployed and IFRAN's deployment model file missing, `nador_run_traffic` and the
  handover tools say that the file is missing, instead of failing with an unexpected error.
- `nador-mcp`: `nador_run_traffic` runs with no monitoring deployed; it needs only IFRAN's network.
- `nador-mcp`: when IFRAN's network has no Kubernetes cluster any more, the monitoring that went with it is
  forgotten, instead of being reported as running. It also reads IFRAN's metamodel again when it changes.
- `nador-mcp`: `nador_get_ran_settings` took its own default (`true`) as invalid options.
- `ifran-mcp`: the server reads its metamodel and deployment model again when they change on disk, except while an
  action runs. It kept the models read at start, so a hand-edited network was deployed as it was before.
- `nador-mcp`: an iperf3 test's section is the traffic as iperf3's report times it. It also held the seconds spent
  starting iperf3 and reading its report on the UE: a 20 s test's section lasted about 30 s. Needs NADOR's
  `ExperimentRun.add_section`.
- `nador-mcp`: `nador_search_logs` leaves blank lines out in Loki itself, so a page's limit counts lines with text.
  Before an OAI UE attached, pages of blank lines came back empty.
- `nador-mcp`: `nador_run_traffic` sets iperf3 up again when IFRAN's network changes. A UE deployed again has a new
  tunnel address, and the tests ran against the old one ("iperf3 left no report").
- `nador-mcp`: in an experiment, each test's section holds its traffic only. The iperf3 setup ran inside the section
  left open before it and inside the test's own section, which then lasted about 10 s longer than the test.
- Both servers: log lines come without terminal colors and blank lines (`ifran_get_logs`, `nador_search_logs`).
  `nador_search_logs` gives the next page even when every line of a page is left out.
- Both servers: the deployment model and monitoring model files are written whole or not at all (a temporary file, then
  a rename). `nador-mcp` reloads IFRAN's file when it changes, and could read it half written.
- `nador-mcp`: an experiment still recording when `nador-mcp` stops is finished, so its metrics and logs are collected;
  before, the run kept only its setup snapshot. Only the analysis of the last run read is kept in memory.
- `nador-mcp`, with NADOR's main: the analysis tools read a run again when its samples change, now that NADOR writes
  them compressed (`prometheus_timeseries.csv.gz`); they watched the uncompressed file, which new runs no longer
  have. The profile guide's example writes `rtt`'s new `debug` option, which NADOR requires like every option.
- `nador-mcp`: `nador_run_traffic` in an experiment ends a section `nador_mark_section` left open before opening
  the test's own section, and says so (`ended_section`). Before, the two overlapped: a marked "idle" section went on
  through the traffic test, and the analysis of that window mixed both.
- Both servers: started by an MCP client from their path, without their environment activated (as `claude mcp
  add` does), they could not deploy or run iperf3: IFRAN runs `ansible-playbook` from the PATH. They now put their
  Python's scripts folder, where it is installed with IFRAN, first on the PATH.

### Added
- `ifran-mcp`: `ifran_ping` pings an address from UEs through their tunnel interface, without `--allow-commands`.
- Both servers: every tool call is recorded, with its arguments and its result or error, in one file per start in
  `~/.ifran-mcp/sessions`. `ifran-mcp`'s new `ifran-mcp-export` command turns a session's files into a Python script
  that makes the same calls again without the agent, so a session can be published and rerun. The docs say how to
  start an agent with the MCP tools only, so that the record holds everything it did.
- Both servers: `parse_options` and `server_for` give the server that the command line describes, for a script or a
  notebook.
- Both servers: a documentation site, <https://ifran-project.github.io/mcp/>, built with Sphinx like NADOR's and
  published from `develop`: the READMEs, the agent guides, and a reference of every tool, resource, prompt and option
  generated from the servers themselves, and an API reference of both packages, with their source, generated from
  their docstrings.
- `nador-mcp`: `nador_remove_monitoring` removes the monitoring (refused while an experiment records) and keeps its
  model file aside with the time as a suffix. The `new_monitoring` prompt asks which metrics before writing a
  profile. `nador://network` gives each node's address.
- `ifran-mcp`: `ifran_update_network` changes a deployed network's metamodel and keeps its machines, its cluster and what
  is installed. New components (a UE, an SMF, a gNB) are accepted while their layer runs, and `ifran_deploy` of that
  layer installs only them; a change to an installed component, the slices or the RUs names the layers to remove first.
- `ifran-mcp`: `ifran_check_network` warns about a UE slice that its gNB, an AMF, its SMF and UPF or the NSSF do not
  serve (every slice list defaults to `[internet]`), about DNNs whose address pools overlap, and about AMFs that share
  a GUAMI. Its summary shows each node's provisioner settings, defaults included, and it warns about provisioner
  parameters IFRAN ignores.
- `ifran-mcp`: `ifran_run_command` runs on every UE, as IFRAN does: a COTS UE over SSH, a containerized one in its
  pod (a ping from the UE); and in the pods of core, RIC and RAN components (`target: components`).
  `ifran_get_logs` keeps the lines that contain a text (`contains`); `ifran_get_status` gives each node's address.
- Both servers: their files default to one folder, `~/.ifran-mcp`, made on first start (IFRAN's metamodel and
  deployment model, NADOR's monitoring model and runs), so a client needs only `ifran-mcp` and `nador-mcp` as
  commands. `IFRAN_MCP_FILES` moves the folder; the options still name single files.
- `nador-mcp`: `nador_check_profile` warns when an OAI RAN target has a `metrics_port` that nothing serves before
  `ran_kpis` is on (NADOR's OAI charts): its scrape target is down until then.
- Both servers: `--http PORT` serves over HTTP on 127.0.0.1, and both log on stderr (`--log-level`), with the
  traceback of a failed action.
- `nador-mcp`: `nador_start_experiment(max_minutes=...)` finishes a run left recording, with a warning in the run.
- `nador-mcp`: `nador_run_traffic` runs several tests in one call: for each of its `clients`, each of its
  `directions` (uplink, downlink or both), one test after the other, each alone. Tests lasting more than 120 s in all
  run in the background with an action handle, like a deployment; `nador_get_actions` then gives each test's
  throughput. Ten UEs in both directions take one call instead of twenty. It takes `clients` and `directions`
  (lists) where it took `client` and `direction`.
- `ifran-mcp`: `ifran_check_network` checks each gNB's and DU's TDD pattern, which IFRAN passes to OAI and OCUDU as
  written: whole slots in the period at its subcarrier spacing, downlink, special and uplink slots that fit, at most
  14 symbols in the special slot, a downlink slot and some uplink. A pattern written in part takes its other fields'
  defaults, which may not fit: the check says so. Its summary gives each gNB's and DU's radio as IFRAN will configure
  it, defaults included, with the TDD pattern slot by slot (`DDDDDDDSUU`). The networks guide gives the rules and
  patterns to start from.
- `nador-mcp`: an agent can deploy NADOR's monitoring itself, on a network `ifran-mcp` brought up.
  `nador_check_profile` checks a monitoring profile against the network without deploying anything (every metric
  and option written out, each target found, the RAN settings `ran_kpis` or `csi` need first, with NADOR's OAI
  charts for `ran_kpis` on an OAI RAN, UEs already attached), and `nador_deploy_monitoring` deploys it in the
  background. The `nador://guide/profiles` resource says how to write one. `nador-mcp` starts without a monitoring
  model (`--model` not existing yet, with `--ifran-model`), and saves it after every change, so it starts again from
  what is deployed.
- `nador-mcp`: `nador_start_experiment(all_metrics=True)` records every RAN, core and probe metric of NADOR's metric
  registry in the run, so the analysis tools see them all, not only the named queries.
- `nador-mcp`: `nador_get_timeline`, `nador_find_shifts`, `nador_get_around`, `nador_summarize` and
  `nador_compare_windows` analyse a recorded run with NADOR's `nador.analysis`, assuming nothing about what its
  sections mean: where each series changes, what happened around a moment, and any window, alone or against another.
  The `analyze_run` prompt asks for an answer that separates observations from hypotheses. Needs a NADOR with
  `nador.analysis` and its metric registry.
- `ifran-mcp`: an agent can write a new network itself. `ifran_check_network` checks a metamodel and a deployment
  model as IFRAN would, before anything is created: IFRAN's own parsing, every reference between components, the
  provisioners and node roles, the identities that must differ, and one UE per DU with OCUDU over ZMQ. It answers
  with a summary of the network. `ifran_new_network` then makes the network the server's, and the
  `ifran://guide/networks` resource and the `new_network` prompt guide the agent. The server can start with no
  network yet, and `ifran_deploy(layer="network")` now provisions the machines first.
- Both servers: `ifran_get_actions` and `nador_get_actions` take `wait_seconds` and answer when the action ends, so
  following a long deployment takes a few calls instead of hundreds.
- `ifran-mcp`: an MCP server, `ifran-mcp`, so AI agents can read an IFRAN deployment's state, provision its machines,
  and configure, deploy, remove and connect its components; it is also served over HTTP from a notebook. Its parts
  (tool declarations, rate limit, actions with handles, serving) are shared with the servers built on IFRAN
  ([ifran#31](https://github.com/ifran-project/ifran/issues/31)).
- `nador-mcp`: an MCP server, `nador-mcp`, so AI agents can check NADOR's monitoring and read its metrics, logs, UEs,
  handover reports and experiment runs, record experiments, run, stop or remove metrics and run iperf3 tests. It reads
  IFRAN's deployment model file and never changes the network; when `ran_kpis` or `csi` need settings in the RAN, it
  gives the exact `ifran_configure` call to make.
- Both servers name their tools after themselves (`ifran_deploy`, `nador_query_metric`), give long answers (log
  lines, actions, runs) in pages with a `next_cursor`, and offer one tool per intent: `ifran_deploy(layer="network")`
  deploys every layer in order, `nador_set_metric` deploys, starts, rescopes or stops a metric, `nador_run_traffic` sets iperf3 up itself and records the
  test as a section of the experiment, and `nador_mark_section` marks the other parts of an experiment.
