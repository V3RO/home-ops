# chart-sources

Composes self-contained, content-addressed chart artifacts for the infra
wrapper charts so HelmReleases can use `chartRef`/`ExternalArtifact` instead
of GitRepository path charts.

## Why

GitRepository path charts reconcile on every commit because their revision is
the Git revision (`reconcileStrategy: Revision`). The artifacts generated here
are revisioned by **content hash**: identical content means identical revision,
so unrelated commits no longer change a release's chart revision. Periodic reconciliation and HelmRelease values changes still apply.

## Pipeline

1. `paths.yaml` — ArtifactGenerator `infra-paths` decomposes the monorepo into
   one artifact per wrapper directory (`wrapper-<release>`, everything except
   `helmrelease.yaml`/`ks.yaml`/`kustomization.yaml`) and exports each
   wrapper's `Chart.yaml` via `inputsFrom`.
2. `inputs.yaml` — ResourceSetInputProvider `infra-charts` selects those
   artifacts by label and exports their inputs (name + Chart.yaml keys) to the
   ResourceSet.
3. `charts.yaml` — ResourceSet `infra-charts` instantiates, per wrapper, the
   HelmRepository/HelmChart sources for its pinned Chart.yaml dependencies
   (deduplicated by repository+version digest; the cluster's own Zot registry
   reuses the existing `zot` HelmRepository) plus an ArtifactGenerator
   `chart-<release>` that copies the wrapper to `wrapper/` and each dependency
   chart under `wrapper/charts/<name>/`. HelmReleases reference
   `chartRef: {kind: ExternalArtifact, name: chart-<release>}`.

## Requirements

- Flux >= 2.10 (helm-controller `ExternalArtifact` feature gate, enabled in
  `k8s/bootstrap/flux/flux-instance.yaml`) with the source-watcher component.
- Flux Operator version supporting exported inputs from
  `ResourceSetInputProvider` type `ExternalArtifact`.

## Adding a new infra component

1. Create the wrapper directory with `Chart.yaml` (pin dependency versions),
   `templates/`, `helmrelease.yaml` (`chartRef` to `chart-<name>`) and
   `ks.yaml` as usual.
2. Add a `wrapper-<name>` artifact entry to `paths.yaml` with the wrapper's
   path. Nothing else: dependency sources and the composed artifact are
   generated from the wrapper's Chart.yaml automatically.

## Migration notes

- Plan for a one-time Helm upgrade per release when the chartRef switch
  lands, plus transient "artifact not ready" retries while source-watcher
  populates the artifacts for the first time. This is self-healing; consumers
  retry.
- Staged rollout: land the FluxInstance and chart-sources component first.
  Wait for all 36 chart-* ExternalArtifacts to be Ready and check the
  packaged dependencies before switching HelmRelease chartRefs. On rollback,
  remove the generators and let them finalize before removing source-watcher.
- Dependency pin changes have a short convergence window: after a Chart.yaml
  bump lands, the old composition can briefly see the new wrapper files
  (including the new Chart.yaml) until the input provider refreshes and the
  new dependency sources become ready. The artifacts converge to the correct
  state on their own; check the final packaged dependency version before
  declaring the bump done.
- To verify no-op stability: commit an unrelated change, confirm the affected
  artifact revisions stay unchanged; commit a wrapper change, confirm only
  that wrapper's revision (and release) moves.
- Rollback: first revert the HelmRelease `chartRef` blocks back to GitRepository
  path charts, then remove the source-watcher component and this directory.
  Removing the watcher first leaves releases without a resolvable chartRef.
