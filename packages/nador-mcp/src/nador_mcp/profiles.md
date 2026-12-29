# Writing a monitoring profile

A profile says what NADOR collects and from which network functions. Write it as YAML, check it with
`nador_check_profile` until it finds no problem, then deploy it with `nador_deploy_monitoring`.

## Which metrics

**Ask the user which metrics they want**, or take them from the experiment they describe, and turn on only those.
Every other metric is `false`: with none on, NADOR deploys only its base (Prometheus, Grafana and their wiring), and
`nador_set_metric` adds a metric later, when asked. Don't copy the example's choice.

## When

The order matters, so plan it with the user before IFRAN deploys anything. Checking a profile needs IFRAN's network, so
`ifran_new_network` comes first; it deploys nothing.

1. **`ran_kpis` and `csi` need settings in the RAN before IFRAN deploys it**: `nador_check_profile` (or
   `nador_get_ran_settings`) gives them as the arguments of `ifran_configure`. With an OAI RAN, `ran_kpis` needs
   NADOR's OAI charts (the metrics-parser sidecar), set the same way. On a deployed RAN, this means removing the UEs
   and the RAN, then deploying them again: ask the user first.
   - **On a gNB or DU with an O-RAN 7.2 RU (Benetel)**, ifran-mcp's chart has the same sidecar, turned on by these
     settings. A component with a `custom_chart_path` of the user's keeps it: the check warns when it has no parser.
   - **`csi` on such a gNB or DU with OAI** needs the image that logs CSI, which NADOR does not know: set the
     component's `image: {repository: ghcr.io/fit-r2lab/oai-gnb-fhi72-csi, image_tag: ...}` with `ifran_configure`.
     Ask the user for the tag, from github.com/fit-r2lab/duranta-images: its OAI version may differ from IFRAN's. Do it
     only with `csi` on: without, NADOR's settings rename the image to one that does not exist.
2. **After the RAN is deployed** (`ifran_deploy(layer="ran")`): targets are found in the deployed network.
3. **Before the UEs attach**: the NGAP and PFCP sniffers only see sessions set up after they start. So deploy IFRAN's
   layers one by one rather than `layer="network"`, and the UEs after the monitoring. If UEs are already attached,
   the check warns: removing and deploying them again recreates their pods, so ask the user first.

## Layout

```yaml
namespace: monitoring                    # where NADOR's releases go
node_name: node4                         # optional: the node for Prometheus, Grafana and Loki
kubeconfig: /etc/kubernetes/admin.conf
metrics: {...}                           # what to collect, by group: every metric written out
targets: [...]                           # the network functions to watch
```

## Metrics

**Every metric is written out**, under its group. `false` leaves it out; a metric without options is turned on with
`true`; a metric with options is turned on by writing **all** its options, defaults included. A missing metric or
option is a problem, and the check says what to write (`list every option, e.g. ngap: {port: 9102}`).

| Group | Metric | What | Options to write |
| --- | --- | --- | --- |
| `ran` | `ran_kpis` | OAI or OCUDU RAN KPIs (needs RAN settings) | `{ocudu_port: 8001}`: the port is OCUDU's only; OAI's KPIs come from NADOR's parser, with the default |
| `ran` | `csi` | Uplink channel per UE, RB, antenna (needs RAN settings) | `{components: [], srs_period_ms: 40, granularity: rb, subcarrier_sampling: 1, antennas: all, ports: all, output_dir: null}` |
| `ran` | `split_signaling` | F1/E1 signalling, CU-DU split RANs only | `{on_demand: false, targets: []}` |
| `ran` | `logs` | Logs of the RAN's pods | `true` |
| `core` | `ngap` | Session-setup times (AMF sniffer) | `{port: 9102}` |
| `core` | `pfcp` | Session-establishment times (SMF sniffer) | `{port: 9104}` |
| `core` | `throughput` | N3 throughput per UE and slice | `{on_demand: false}` |
| `core` | `upf_transit` | One-way latency through the UPF to a test peer | `{on_demand: false, peer: ..., test_port: ...}`: `peer` is an IPv4 address, or a provisioned node of `nador://network`; both are required |
| `core` | `ue_mapper_coverage` | How many UEs the mapper resolved | `true` |
| `core` | `logs` | Logs of the core's pods | `true` |
| `e2e` | `rtt` | TCP round-trip time per UE and slice, on N3 (`debug: true` logs every packet the probes match or miss, to diagnose them) | `{on_demand: false, at: [gnb, upf], packet_pairing: false, debug: false, imsis: [], slices: []}` |
| `e2e` | `n3_one_way` | One-way gNB-UPF latency | `{on_demand: false, log_samples: false}` |
| `e2e` | `user_plane_paths` | Packet counters per user-plane path | `{on_demand: false, port: 9403, interval_seconds: 5}` |
| `host` | `node_metrics` | Node CPU, memory, disk, network | `true` |
| `host` | `logs` | Logs of NADOR's own pods | `true` |
| `host` | `scheduler_wait` | How long tasks wait for a CPU | `{on_demand: false, targets: []}` |
| `host` | `kernel_drops`, `attributed_drops`, `network_queues`, `socket_counters` | Kernel drops, queueing, sockets | `{on_demand: false, targets: []}` |
| `host` | `tcp_flows` | Per-flow TCP evidence | `{on_demand: false, targets: [], identity_secret: nador-packet-identity}`: the **name** of a Kubernetes Secret, never a secret value; it is created with a random key when missing |
| `host` | `measurement_quality` | Freshness of chosen queries | `{on_demand: false, targets: [], queries: []}` |

What each gives, to help the user choose: `rtt` and `throughput` per UE and slice, `ngap` and `pfcp` session-setup
times, `ran_kpis` the radio side, the logs for `nador_search_logs`. Host probes are for performance investigations.

`upf_transit` measures one port, its `test_port`: `nador_run_traffic` then uses that port.

## Targets

One target per network function to watch, by its name in `nador://network`:

```yaml
targets:
- {category: core, component: amf, role: amf, container: amf, interface: eth0, metrics_port: 9090}
- {category: core, component: smf, role: smf, container: smf, interface: eth0, metrics_port: 9090}
- {category: core, component: upf, role: upf, container: upf, interface: eth0, metrics_port: 9090}
- {category: ran, component: gnb, role: gnb, container: gnb, interface: eth0}
```

- `category`: `core`, `ran` or `ue`; `component`: its name in the network.
- `role` (`amf`, `smf`, `upf`, `gnb`): where packets are captured. `ngap` needs an `amf` target, `pfcp` an `smf` one,
  `rtt` and `throughput` `gnb` and `upf` ones. With a role, `container` and `interface` are required: the container is
  named after the component's **type**, not its name: `smf` for an SMF named `smf1`, `cucp` and `cuup` in a split RAN,
  with any core; the check refuses another name. `eth0` is the pod network without Multus.
- `metrics_port`: scrape the component's own metrics. Open5GS network functions and NADOR's OAI gNB charts export on
  9090. **An OAI core exports none, and an OAI gNB only with `ran_kpis` on: leave `metrics_port` out of those
  targets**, or Prometheus reports them down.
- Split RANs: the `gnb` role goes on the component that carries N3 (the CU, or the CU-UP); several gNB or UPF targets
  are fine.

## Example: Open5GS core, monolithic OAI gNB in RFsim, metrics the user asked for

An example of the format, not a choice to copy: here the user asked for session-setup times, throughput, RTT,
the RAN's KPIs, the logs and the nodes' metrics. With `ran_kpis` on, the OAI gNB's target has `metrics_port: 9090`.

```yaml
namespace: monitoring
node_name: node4
kubeconfig: /etc/kubernetes/admin.conf
metrics:
  ran:
    ran_kpis: {ocudu_port: 8001}
    csi: false
    split_signaling: false
    logs: true
  core:
    ngap: {port: 9102}
    pfcp: {port: 9104}
    throughput: {on_demand: false}
    upf_transit: false
    ue_mapper_coverage: false
    logs: true
  e2e:
    rtt: {on_demand: false, at: [gnb, upf], packet_pairing: false, debug: false, imsis: [], slices: []}
    n3_one_way: false
    user_plane_paths: false
  host:
    node_metrics: true
    logs: true
    scheduler_wait: false
    kernel_drops: false
    attributed_drops: false
    network_queues: false
    socket_counters: false
    tcp_flows: false
    measurement_quality: false
targets:
- {category: core, component: amf, role: amf, container: amf, interface: eth0, metrics_port: 9090}
- {category: core, component: smf, role: smf, container: smf, interface: eth0, metrics_port: 9090}
- {category: core, component: upf, role: upf, container: upf, interface: eth0, metrics_port: 9090}
- {category: ran, component: gnb, role: gnb, container: gnb, interface: eth0, metrics_port: 9090}
```

Only `true` and `false` are booleans, duplicate keys are refused, and every problem is reported at once, by its place
in the profile.
