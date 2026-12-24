# OpenTelemetry Operator

Official OTel Operator deployed via Flux into `monitoring`. Alloy remains the
only collector; the operator only mutates opted-in pods so their language SDKs
auto-instrument and export OTLP to `alloy.monitoring.svc.cluster.local:4318`.

Scope is intentionally narrow: the operator watches `otel-lab`, `mealie`,
`homepage`, `media`, `homarr`, `opengym`, `opennutrition`, `papra`, `valkey`,
`immich` and `securo` only, and the pod mutating webhook selects
those namespaces exclusively. Go
(Beyla-style eBPF), Apache httpd and nginx auto-instrumentation are disabled.

`media`, `homarr`, `valkey`, `immich` and `securo` are shared namespaces (they
also run CNPG clusters or platform services), so a CEL `matchCondition` on the
pod webhook narrows admission there further: only pods whose labels identify
the opted app are mutated — `seerr` in `media`; `bazarr`, `jellyfin` and
`chaptarr` in `media` additionally must run under a serviceAccount matching
their app name; `homarr` (with serviceAccount `homarr`) in `homarr`;
`valkey-admin`, identified by its `app: valkey-admin` pod label, in `valkey`;
`sonarr` and `prowlarr` in `media`, pinned by their `app` pod label plus
serviceAccount `default`, first container name and an `inject-dotnet`
annotation that must equal the app name; `machine-learning` pods running
serviceAccount `immich-machine-learning` in
`immich` (the ESM API server is never admitted); and `securo` backend pods in
`securo`, pinned by `app.kubernetes.io/component == backend` plus first
container name `backend` so worker, beat and frontend pods are skipped.
Database pods in those namespaces never reach the injector.

Dedicated `Instrumentation` resources (`seerr`, `homarr`, `bazarr`, `jellyfin`,
`chaptarr`, `opengym`, `opennutrition`, `papra`, `valkey-admin`,
`immich-machine-learning`, `securo-backend`, `sonarr`, `prowlarr`) back those apps — shared and
newly onboarded namespaces do not get the generic `homelab` profile.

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
- **sonarr / prowlarr** (`inject-dotnet` + `otel-dotnet-auto-runtime:
  linux-musl-x64`): LinuxServer .NET 10 Alpine images. The images bake in
  `COMPlus_EnableDiagnostics=0`, which blocks CLR profiling entirely, so their
  profiles force `DOTNET_EnableDiagnostics=1` while keeping IPC and the
  debugger off — with that, `/ping` exported a SERVER span with propagated
  `traceparent` and Npgsql children (verified on both). Generic ADO.NET
  instrumentation is disabled to avoid double spans next to Npgsql. The older
  self-contained .NET 6 images remain incompatible (verified: profiler refuses
  to attach).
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
- **immich-machine-learning** (`inject-python`): gunicorn/uvicorn FastAPI on
  glibc — verified `/ping` exports with propagated `traceparent`. Only the
  ML pod is admitted; **immich-server stays disabled** — its real entrypoint
  and API worker are ESM, and pure-ESM `import http` is not instrumented by
  the operator's `NODE_OPTIONS=--require` injection (verified: no spans; a
  CJS `require` endpoint in the same image does export).
- **securo-backend** (`inject-python`): uvicorn/FastAPI on glibc py3.14 —
  the injected SDK and OTLP export verified via an in-image FastAPI probe
  (the real app needs Postgres at import, so its end-to-end path was not
  exercised). Opt-in is the `securo` namespace annotation (Homarr pattern —
  the upstream chart exposes no pod annotations), narrowed by the webhook
  CEL to backend pods only; `OTEL_SERVICE_NAME=securo-backend` in
  `backend.extraEnv` doubles as the rollout trigger.
- **home-assistant**: do NOT onboard — the injected `sitecustomize` imports
  `httpx` before HA runs `httpx2.alias_httpx()`, which raises and kills the
  process (verified on 2026.12.2, musl/py3.14; disabling the httpx
  instrumentor does not help — the import is not from it).
- **tubehaus**: do NOT onboard — the server is stdlib
  `http.server`/`ThreadingHTTPServer`, which has no OTel instrumentation.
- **affine**: not onboarded — it ships its own Zipkin (not OTLP) telemetry
  path. Alloy currently accepts OTLP, not Zipkin.
- **minecraft**: not onboarded — raw TCP game protocol has no HTTP tracing
  coverage. Keep the existing Minecraft metrics exporter.

Coder, Codeg and OpenCode are deliberately excluded from instrumentation.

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
