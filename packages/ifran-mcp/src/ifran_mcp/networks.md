# Writing a network for IFRAN

A network is two YAML files. `ifran_check_network` checks them as IFRAN would, without creating anything.
`ifran_new_network` makes them the server's network, and `ifran_deploy(layer="network")` brings it up.

- **The metamodel** says *what* the network is: core, RAN, RUs, UEs, slices, RIC. It doesn't depend on any
  implementation.
- **The deployment model** says *how and where*: implementations, machines, provisioners, and per-component
  deployment settings.

Write only what differs from IFRAN's defaults: IFRAN fills in the rest. A component has the same name in both files.
In the deployment model, list a component only to give it settings, always with its `type`; IFRAN adds the others with
their layer's implementation.

## Defaults that replace, not merge

A section you write replaces IFRAN's default for that section:

| Section | IFRAN's default | Once you write it |
| --- | --- | --- |
| metamodel `ran.components` | one gNB `gnb` | only your components |
| metamodel `ues` | one containerized UE `sim_ue`, on `gnb`, with RU `sim_ru` | only your UEs |
| metamodel `rus` | one simulated RU `sim_ru` | only your RUs: then set `config.ru` on every gNB, DU and containerized UE, because their default `sim_ru` is gone |
| metamodel `ric.components` | one OAI RIC `ric`, deployed with the network | write `ric: {components: {}}` unless the user asks for a RIC |
| metamodel `slices` | `internet` (DNN `internet`) | only your slices |
| metamodel `core.components` | Open5GS's full set: amf, ausf, bsf, nssf, nrf, pcf, smf, upf, udm, udr | rarely written |
| deployment model `nodes` | four BI VMs `node1` to `node4`, each with every role | only your machines |
| deployment model `provisioners` | `bi` (SLICES VMs) and `pos` | only your provisioners |

## The metamodel

```yaml
ran:
  components:
    <name>:
      type: gnb | cu | du | cu_cp | cu_up
      config: {...}
ues:
  <name>:
    type: containerized | cots        # containerized (default): a simulated UE in a pod; cots: a phone or modem
    config: {supi: "001010000000101", gnbs: [<gnb or du>], ru: <ru>, subscriptions: [{snssai: internet, dnn: internet}]}
rus:
  <name>: {type: simulated | real, txGainDB: 0, rxGainDB: 0}
slices:
  <name>: {sst: 1, sd: 0xFFFFFF, dnns: {internet: {}}}
```

**RAN splits:**
- a monolithic `gnb`;
- a `cu` with `du`s (F1 split);
- a `cu_cp` and a `cu_up` with `du`s (E1 and F1 split).

### References

Each reference is a component's name, checked by `ifran_check_network`:

| Who | Field | Points to | Default |
| --- | --- | --- | --- |
| gnb, cu, cu_cp | `config.amf` | the core's AMF | `amf` |
| cu_up | `config.cu_cp` | a cu_cp | `cu_cp` |
| du | `config.cu_cp` | a cu or a cu_cp (F1-C) | `cu_cp` |
| du | `config.cu_up` | a cu or a cu_up (F1-U): with a `cu`, both fields name it | `cu_up` |
| gnb, du | `config.ru` | an RU | `sim_ru` |
| any RAN component | `config.ric` | a RIC component, to connect over E2 | none |
| containerized UE | `config.gnbs` | the gNBs or DUs it attaches to | `[gnb]` |
| containerized UE | `config.ru` | its simulated RU | `sim_ru` |
| UE subscription | `snssai`, `dnn` | a slice, and a DNN of that slice | `internet` |
| smf (core) | `config.upfs` | UPFs | `[upf]` |

### Slices

A UE subscribes to a slice by name (`subscriptions: [{snssai: mcp, dnn: mcp}]`). Every list of the slices a component
serves defaults to `[internet]`, so a new slice must also be added along the UE's path, or the UE is rejected
("No network slices available"):

- its gNB (or DU and CU-CP): `config.plmnList: [{snssaiList: [internet, mcp]}]`;
- every AMF: `config.plmnList: [{snssaiList: [internet, mcp]}]`;
- an SMF: `config.snssaiList`, and one of its `upfs`: `config.snssaiList`;
- the NSSF: `config.nsiInfoList: [{snssai: internet}, {snssai: mcp}]`; with OAI CN and free5GC, also its two lists
  below.

**Without a slice named `internet`**, no default list is valid any more, whatever the core. Besides the lists above, two
more must name your slices (here `slice1` and `slice2`):

```yaml
nssf:
  type: nssf
  config:
    nsiInfoList: [{snssai: slice1}, {snssai: slice2}]
    taInfoList: [{snssaiList: [slice1, slice2]}]
    amfInfoList: [{amfList: [{supportedNssaiAvailabilityData: {snssaiList: [slice1, slice2]}}]}]
nrf: {type: nrf, config: {plmnList: [{snssaiList: [slice1, slice2]}]}}
```

Every UE then also needs its `subscriptions`. The check lists every undefined slice at once, with its field.

Writing a core component replaces `core.components`, so list all ten. Each DNN's `ipv4Network` defaults to
`11.1.1.0/24`: give each DNN its own (`mcp: {ipv4Network: 11.1.2.0/24}`). The check warns about a slice not served
and about DNN pools that overlap.

### Identities that must differ

These come from IFRAN's split tutorial ("each DU has its own Cell ID and PCI"). The check refuses the next two, and warns
about the others:

- **gNB IDs:** each gnb, cu and cu_cp should have its own `config.gnbId` (default 1).
- **DU IDs and cells:** the DUs of one CU or CU-CP each have their own `config.gnbDuId` (default 1) and
  `config.nrCellId` (default 1).
- **SUPIs:** each UE has its own `config.supi` (15 digits).
- **PCIs:** each cell (gnb or du) should have its own `config.physicalCellId` (default 0). The check only warns about
  this one.
- **One AMF per gNB:** a gNB, CU or CU-CP connects to the one AMF of its `config.amf`, whatever the slice. For several
  slices on one gNB, use one AMF that serves them all, with an SMF and a UPF for each. The check warns about an AMF that
  nothing connects to.
- **AMF identities:** each AMF should have its own `amfSetId` or `amfRegionId` in `config.guamiList` (default region 2,
  set 1). A pointer is not enough with Open5GS: IFRAN leaves it out of its configuration. The check warns about AMFs that
  share an identity.

### Radio

`config.radioConfiguration` holds the band and its parameters:
- `nrBand` (default 78), `channelBandwidthMhz` (40), `subcarrierSpacingKhz` (30);
- optionally `downlinkArfcn`, `ssbPeriodicityMs`, `prachConfigurationIndex` and `tddConfiguration`.

IFRAN derives the duplex mode and the ARFCNs it can from the band. A containerized UE lists the bands it scans in
`config.nrBands`.

#### TDD pattern

A TDD band (n78 by default) has a `tddConfiguration`, which IFRAN passes to OAI and OCUDU as written:

```yaml
tddConfiguration:
  periodicityMilliseconds: 5    # 0.5, 0.625, 1, 1.25, 2, 2.5, 3, 4, 5 or 10
  nrofDownlinkSlots: 7          # full downlink slots, first
  nrofDownlinkSymbols: 6        # then one special slot: downlink symbols,
  nrofUplinkSymbols: 4          #   guard symbols, uplink symbols (at most 14 in all)
  nrofUplinkSlots: 2            # then full uplink slots, last
```

- **Write all five fields.** A field you leave out takes its default (above), not a value that fits yours: only
  `nrofUplinkSlots: 4` gives 7 + 1 + 4 = 12 slots in a 5 ms period that has 10.
- **The slots must fit the period.** At a spacing of S kHz, a period of P ms has P × S / 15 slots (30 kHz: 2 per ms,
  so 10 in 5 ms, 5 in 2.5 ms). Downlink slots, the special slot (when it has symbols) and uplink slots must fit in
  it; slots left over are flexible. Keep a full downlink slot (SSB, PDCCH) and some uplink.
- **The check shows the pattern it will configure**, slot by slot (D downlink, S special, U uplink, F flexible), in
  each gNB's or DU's `radio` of the summary: show it to the user.

Patterns at 30 kHz (n78):

| Pattern | Fields (period, DL slots, DL symbols, UL symbols, UL slots) | Use |
| --- | --- | --- |
| `DDDDDDDSUU` | 5, 7, 6, 4, 2: IFRAN's default | Downlink-heavy; the one deployed in NADOR's tests (OAI RFsim) |
| `DDDSU` | 2.5, 3, 6, 4, 1 | Balanced, shorter period |
| `DDSUU` | 2.5, 2, 6, 4, 2 | More uplink |
| `DSUUU` | 2.5, 1, 6, 4, 3 | Uplink-heavy |

Only IFRAN's default has been run in NADOR's tests; the others follow the same rules and pass the check, but a gNB
can still refuse a pattern its scheduler does not support: after deploying, read its logs (`ifran_get_logs`).

## The deployment model

```yaml
core: {implementation: open5gs | oai | free5gc}       # default open5gs
ran:
  implementation: oai | ocudu | ueransim                # default oai, for every RAN component
  components:
    <name>: {type: <its type>, implementation: ..., advanced_config: {...}, force_type_scheduling: true, node_name: ...}
ues:
  <name>: {type: containerized, implementation: oai | ueransim | srsue}   # default oai
ric: {implementation: oai | oran_sc}
params:
  provisioning: {...}        # defaults for every provisioner, such as flavor
  k8s: {master_node: <node>} # optional: else IFRAN picks the first node it prepares
nodes:
  <name>: {provisioner: <provisioner>, roles: [...], provisioning_params: {...}}
provisioners:
  <name>: {type: bi | pos | legacy_pos | r2lab | unified_radio, params: {...}}
```

**Implementations:**
- **OAI and OCUDU** support every RAN type.
- **UERANSIM** only supports `gnb`.
- **Per component:** a component may set its own `implementation`, which overrides its layer's.
- **UEs:** the UEs IFRAN's examples use with each RAN are UERANSIM UEs on a UERANSIM gNB, OAI UEs on OAI (RFsim), and
  srsUE on OCUDU (ZMQ).

**Advanced settings.** `advanced_config` holds implementation-specific settings, such as OCUDU's `srate`. Leave it out
unless the user asks for something that needs it.

### Machines and placement

- **Provisioners.** A node is created by its `provisioner`:
  - `bi` creates SLICES VMs. Its parameters are `infra`, `flavor` (default `large`), `image`, `project` (default
    `post5g-beta`), `experiment` (default `ifran`), `create_experiment`, `experiment_duration`, `node_duration` and
    `allow_created`.
  - Every provisioner also takes `extra_path`, added to PATH when it runs: where the `slices` CLI is, for `bi`.
  - `pos` and `legacy_pos` boot bare-metal machines.
  - `r2lab` handles R2Lab's RUs and phones (see [Real RUs](#real-rus-and-cots-ues)).
  - A machine that already exists has `provisioner: null`, `is_provisioned: true` and its `ssh_info`.
- **Where parameters come from.** IFRAN merges `params.provisioning`, then the provisioner's `params`, then the node's
  `provisioning_params`. The node's own value wins. The saved deployment model leaves out values equal to their
  default; the check's summary shows each node's `provisioning` with the defaults, and warns about parameters IFRAN
  does not read.
- **Passwords and tokens.** Never ask the user for one, nor write one: in a provisioner's `params`, write `${NAME}`,
  which stands for the environment variable `NAME` of `ifran-mcp`. The user exports it in the terminal before starting
  the MCP client from there, or writes it as `env` in `.mcp.json`, a file then not to commit. A client already open does
  not see it: quit and reopen it. The check says when it is missing.
- **Roles.** Kubernetes runs a component on a node whose `roles` hold its layer's role: `core`, `ran`, `ric` or `ue`
  (containerized UEs). The other values are component types. A node meant for something else, such as NADOR's
  monitoring, has `roles: []`: a node whose `roles` you leave out gets every role.
- **Pinning to a type of node.** With `force_type_scheduling: true`, the node also needs the component's type as a role,
  such as `du` or `cu_cp`. That's how a component goes on a chosen node among several with the `ran` role.
- **Pinning to one node.** `node_name` pins a component to one node, which must still have the roles.
- **A node nothing can run on.** The check warns about a node whose roles match no component.

## Rules per implementation

- **OCUDU with a simulated RU (ZMQ).**
  - **One UE per gNB or DU.** IFRAN gives each simulated OCUDU gNB or DU the address of a single UE, so each
    containerized UE needs its own. The check refuses more.
  - **Bigger VMs.** ZMQ needs more than 5 CPU cores: IFRAN's example uses `flavor: xlarge` on BI. The check warns
    about smaller flavors.
  - **Radio and settings in IFRAN's example:**
    - the DU's radio: `nrBand: 3`, `downlinkArfcn: 368500`, `channelBandwidthMhz: 10`, `subcarrierSpacingKhz: 15`,
      `ssbPeriodicityMs: 10`, `prachConfigurationIndex: 1`;
    - the DU's `advanced_config`: `srate: 11.52`, `base_srate: "11.52e6"`;
    - the UE: `srsue` with `advanced_config: {srate: "11.52e6"}` and `nrBands: [3]`;
    - the slice: `sd: 0xFFFFFF`;
    - separate simulated RUs for the DU (`txGainDB: 0, rxGainDB: 0`) and the UE (`txGainDB: 50, rxGainDB: 40`).
- **COTS UEs** are provisioned, then configured and connected with `ifran_manage_ues`, not deployed.

## Real RUs and COTS UEs

- **Vendor and model.** Write both for each RU in the deployment model: IFRAN takes an RU without them for a USRP B210.
  They are `usrp` (`b210`, `b205`, `n300`, `n320`), `aw2s` (`jaguar`, `panther`), `benetel` (`ran550`, `ran650`) and
  `liteon` (`flexfi`).
- **R2Lab's login.** The `r2lab` provisioner takes `r2lab_slice` and `reservation_params: {email, password}`, from which
  IFRAN fills in the whole login. Don't write `token_params` yourself: without its `slice`, R2Lab refuses the login.
- **R2Lab's booking.** `ifran_provision` books R2Lab from now, for `reservation_period` (two hours by default), in Paris
  time. IFRAN powers off everything in R2Lab after it books, so a booking is refused while an RU or a phone is in use:
  the user extends it on R2Lab's website.
- **Phones after a change.** When a phone's slice or settings change, `ifran_get_status` says to configure it again, then
  to connect it.
- **SIM keys.** A COTS UE without `authenticationData: {k: ..., opc: ...}` is registered with IFRAN's default keys, which
  are those of R2Lab's `qhat` phones in IFRAN's example. Another SIM cannot attach with them; the check names these UEs.

### O-RAN 7.2 RUs (Benetel)

**Start from `ifran://examples/benetel`**, a whole network with a Benetel RAN550 and a phone of R2Lab: IFRAN's own
example, for `benetel2` on `sopnode-f4`. Keep what the user does not ask to change, and ask them for the values of
another RU. Beyond a usual network, it has:

- on the machine wired to the RU, a real-time image with its boot parameters (isolated CPUs, 1 GiB hugepages), and
  `kubelet_params` with the static CPU manager;
- on the gNB or DU, `node_name`, `resources` with the same whole CPUs as requests and limits, and the `advanced_config`
  of an O-RAN 7.2 cell;
- `miscellaneous.fronthaul`, by RU: the machine's `interface`, `vlan` and `ptp_interface`, and optionally
  `irq_pattern`, `c_plane_mac`, `u_plane_mac` (as in `fhi_72.du_addr`), `tx_power_dbm` and `downlink_scaling`.

The RU takes its frequency, bandwidth, TDD pattern and antennas (4T4R, or 4T2R with `numberOfRxPorts: 2`) from the
metamodel. An OAI `gnb` or `du` gets a chart that drives the RU, unless you write a `custom_chart_path`; with OCUDU you
need one. A monolithic `gnb` takes the example's DU settings, as they are.

**Deploy it layer by layer**: `ifran_provision`, `kubernetes`, `core`, then `ifran_prepare_fronthaul(ru=...)`, then `ran`.
Preparing changes the machine's network and CPU settings and reboots the RU, which takes minutes: ask the user first. The
RAN is refused until it is done, and it is to do again after the machine or its cluster is deployed again, or after a
change of the radio settings (frequency, bandwidth, TDD pattern, antennas) or of `miscellaneous.fronthaul`.

## How to work

1. Write the two models from the user's request, keeping to the defaults wherever the request says nothing.
2. Call `ifran_check_network` and fix each problem it lists, until it says `ok`. Read its warnings.
3. Show the user the summary: machines with their flavor and what each may run, and components with what they
   connect to. Point out each choice you made that the request did not state. Wait for their go-ahead.
4. `ifran_new_network`, then `ifran_deploy(layer="network")`. It creates the machines, then deploys Kubernetes, the
   core, the RIC, the RAN and the UEs, in one action.
   - **With NADOR's monitoring**, deploy layer by layer instead: `provision`, then `kubernetes`, `core`, `ran`, then
     NADOR's monitoring, then `ues`, so its sniffers see the UEs attach. Metrics that need RAN settings (NADOR's
     `ran_kpis`, `csi`) are applied with `ifran_configure` before the RAN is deployed: ask the user which metrics
     they want before deploying anything.
   - **With an O-RAN 7.2 RU**, also layer by layer, with `ifran_prepare_fronthaul` between `core` and `ran`.
5. Follow it with `ifran_get_actions(action=..., wait_seconds=100)`, which answers when the action ends or after
   100 s; call it again while it runs. If a layer fails, read the logs of its components with `ifran_get_logs`.

## Changing a deployed network

`ifran_update_network` takes the whole new metamodel and keeps the machines, the cluster and what is installed.

- **Adding** components (a UE, an SMF, an AMF, a gNB) works while their layer runs: then `ifran_deploy(layer=...)`
  installs only the components not installed yet. New machines are not covered: that is a new network.
- **Changing** an installed component, the slices or the RUs is refused, with the layers to remove first
  (`ifran_remove`, UEs first). Then deploy them again.
- The server reads its two files again when they change on disk (a notebook, a hand edit); prefer
  `ifran_update_network`, which checks the change.
