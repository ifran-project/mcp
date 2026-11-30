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
| metamodel `ric.components` | one OAI RIC `ric`, deployed with the network | write `ric: {components: {}}` for no RIC |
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

### Identities that must differ

These come from IFRAN's split tutorial ("each DU has its own Cell ID and PCI"). The check refuses the first three:

- **gNB IDs:** each gnb, cu and cu_cp has its own `config.gnbId` (default 1).
- **DU IDs and cells:** the DUs of one CU or CU-CP each have their own `config.gnbDuId` (default 1) and
  `config.nrCellId` (default 1).
- **SUPIs:** each UE has its own `config.supi` (15 digits).
- **PCIs:** each cell (gnb or du) should have its own `config.physicalCellId` (default 0). The check only warns about
  this one.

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
  - `bi` creates SLICES VMs. Its parameters are `infra`, `flavor` (default `large`), `image`, `project`,
    `experiment`, `create_experiment`, `experiment_duration` and `node_duration`.
  - `pos` and `legacy_pos` boot bare-metal machines.
  - `r2lab` handles R2LAB's RUs and phones.
  - A machine that already exists has `provisioner: null`, `is_provisioned: true` and its `ssh_info`.
- **Where parameters come from.** IFRAN merges `params.provisioning`, then the provisioner's `params`, then the node's
  `provisioning_params`. The node's own value wins.
- **Roles.** Kubernetes runs a component on a node whose `roles` hold its layer's role: `core`, `ran`, `ric` or `ue`
  (containerized UEs).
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
- **Real RUs** (`type: real`) need their provisioner (`r2lab`), their vendor and model in the deployment model, and
  often host tuning. Leave them to the user unless asked.
- **COTS UEs** are provisioned, then configured and connected with `ifran_manage_ues`, not deployed.

## How to work

1. Write the two models from the user's request, keeping to the defaults wherever the request says nothing.
2. Call `ifran_check_network` and fix each problem it lists, until it says `ok`. Read its warnings.
3. Show the user the summary: machines with their flavor and what each may run, and components with what they
   connect to. Point out each choice you made that the request did not state. Wait for their go-ahead.
4. `ifran_new_network`, then `ifran_deploy(layer="network")`. It creates the machines, then deploys Kubernetes, the
   core, the RIC, the RAN and the UEs.
5. Follow it with `ifran_get_actions(action=..., wait_seconds=300)`, which answers when the action ends or after five
   minutes. If a layer fails, read the logs of its components with `ifran_get_logs`.
