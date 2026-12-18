# OpenTelemetry Operator

Official OTel Operator deployed via Flux into `monitoring`. Alloy remains the
only collector; the operator only mutates opted-in pods so their language SDKs
auto-instrument and export OTLP to `alloy.monitoring.svc.cluster.local:4318`.

Scope is intentionally narrow: the operator watches `otel-lab`, `mealie` and
`homepage` only, and the pod mutating webhook selects those namespaces
exclusively. Go
(Beyla-style eBPF), Apache httpd and nginx auto-instrumentation are disabled.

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
   `otel-instrumentation/` (the `homelab` Instrumentation exists in `otel-lab`,
   `mealie` and `homepage` and is referenced by name from the inject
   annotation).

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
