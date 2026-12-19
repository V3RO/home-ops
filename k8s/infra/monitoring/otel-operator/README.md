# OpenTelemetry Operator

Official OTel Operator deployed via Flux into `monitoring`. Alloy remains the
only collector; the operator only mutates opted-in pods so their language SDKs
auto-instrument and export OTLP to `alloy.monitoring.svc.cluster.local:4318`.

Scope is intentionally narrow: the operator watches `otel-lab`, `mealie`,
`homepage`, `media`, `homarr`, `opengym`, `opennutrition`, `papra` and
`valkey` only, and the pod mutating webhook selects
those namespaces exclusively. Go
(Beyla-style eBPF), Apache httpd and nginx auto-instrumentation are disabled.

`media`, `homarr` and `valkey` are shared namespaces (they also run CNPG
clusters or platform services), so a CEL `matchCondition` on the pod webhook
narrows admission there further: only pods whose labels identify the opted
app are mutated — `seerr` in `media`; `bazarr`, `jellyfin` and `chaptarr` in
`media` additionally must run under a serviceAccount matching their app name;
`homarr` (with serviceAccount `homarr`) in `homarr`; and `valkey-admin`,
identified by its `app: valkey-admin` pod label, in `valkey`. Database pods in
those namespaces never reach the injector.

Dedicated `Instrumentation` resources (`seerr`, `homarr`, `bazarr`, `jellyfin`,
`chaptarr`, `opengym`, `opennutrition`, `papra`, `valkey-admin`) back those
apps — shared and newly onboarded namespaces do not get the generic `homelab`
profile.

Per-app notes:

- **bazarr** (`inject-python` + `otel-python-platform: musl`): Alpine/musl
  image. The app vendors its Python deps in `/app/bazarr/bin/libs` (flask,
  werkzeug, waitress); the workload sets that as `PYTHONPATH` so the injected
  SDK can discover the bundled Flask at startup — the operator merges it
  between the sitecustomize dir and the agent site-packages, which was
  verified to instrument `GET /` correctly.
- **jellyfin** (`inject-dotnet`): Debian/glibc image on .NET 10, which passes
  the auto-instrumentation rule engine (verified: ASP.NET Core server spans
  export with propagated context). The `OTEL_DOTNET_AUTO_{METRICS,LOGS}_ENABLED=false`
  env vars live in its Instrumentation.
- **sonarr**: do NOT onboard — it ships self-contained .NET 6.0.13, below the
  .NET 10 minimum of `autoinstrumentation-dotnet:1.20.0` (verified: the
  profiler refuses to attach and no spans are produced, though the app itself
  keeps running).
- **opengym / opennutrition / papra / valkey-admin** (`inject-nodejs`):
  verified in disposable containers — health requests export SERVER spans with
  propagated `traceparent`. The Node profiles set
  `OTEL_NODE_DISABLED_INSTRUMENTATIONS=fs,dns,net` to bound span noise. The
  opengym pod also runs the `web` nginx container, so the workload pins
  `instrumentation.opentelemetry.io/container-names: opengym` to inject only
  the API container.
- **chaptarr** (`inject-dotnet`): Ubuntu/glibc .NET 10 image like jellyfin —
  verified `/ping` exports with propagated context. Reuses the jellyfin-style
  profile (`OTEL_DOTNET_AUTO_{METRICS,LOGS}_ENABLED=false`).
- **immich-server**: pure-ESM `node --input-type=module` entrypoints are not
  instrumented by `NODE_OPTIONS=--require` alone (verified); a CJS `require`
  endpoint in the same image exports correctly, so onboarding depends on the
  real `dist/main.js` being CJS — confirm before annotating.

## Opting in

Injection is opt-in per workload via pod-template annotation in the watched
namespaces. Example for a Python service in `otel-lab`:

```yaml
spec:
  template:
    metadata:
      annotations:
        instrumentation.opentelemetry.io/inject-python: "homelab"
```

Do not set inject annotations on workloads that already use a native OTel SDK
(the otel-lab Podinfo reference services included) — native SDK configuration
is preferred over injection.

## Extending to another namespace

Adding a new injection namespace requires all of:

1. Adding it to `--watch-namespace` in `otel-operator/helmrelease.yaml`.
2. Adding it to the pod webhook `namespaceSelector` in the same file.
3. Creating an `Instrumentation` resource in that namespace under
   `otel-instrumentation/` (referenced by name from the inject annotation;
   `homelab` exists in `otel-lab`, `mealie` and `homepage`, while `seerr` and
   `homarr` exist in `media` and `homarr`).

Rollout order: operator and Instrumentation ship first (Flux infra); the app
annotations/env and the `homarr` namespace annotation follow separately. The
homarr namespace annotation is namespace-wide opt-in, which is why the webhook
`matchCondition` additionally pins the app labels — CNPG pods there would
otherwise also match.

## Dry-run preview

To preview what the webhook would inject without persisting anything, pipe an
Pod manifest through server-side dry-run. Set a restricted security context
on the application: the injected init container inherits its settings.

```bash
kubectl --kubeconfig talos/generated/kubeconfig create --dry-run=server -f - -o yaml <<'EOF'
apiVersion: v1
kind: Pod
metadata:
  name: otel-dryrun
  namespace: otel-lab
  annotations:
    instrumentation.opentelemetry.io/inject-python: "homelab"
spec:
  securityContext:
    runAsNonRoot: true
    runAsUser: 10001
    seccompProfile:
      type: RuntimeDefault
  containers:
    - name: app
      image: python:3.13-slim
      securityContext:
        allowPrivilegeEscalation: false
        capabilities:
          drop: [ALL]
      command: ["sleep", "30"]
EOF
```

The returned object shows the injected init container and SDK env vars; the
pod is never persisted.
