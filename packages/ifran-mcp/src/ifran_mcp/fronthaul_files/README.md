# What ifran_prepare_fronthaul runs and deploys

- `roles/` is copied from IFRAN's `examples/benetel/misc/roles` (commit 0409e36, of the branch
  `benetel-vf-mac`), which IFRAN's package does not contain.
  Update it from there rather than by hand. One line differs: `fhi72/ptp` clones linuxptp without `depth: 1`, with which
  Ansible's `git` module fails the second time the role runs on a machine.
- `chart/` and `values.yaml.j2` deploy an OAI gNB or DU on an O-RAN 7.2 RU: IFRAN's `custom_du_chart`, for both types,
  with the metrics parser and the CSI output of NADOR's OAI charts.
- `metamodel.yaml` and `deployment_model.yaml` are the network served as `ifran://examples/benetel`.
