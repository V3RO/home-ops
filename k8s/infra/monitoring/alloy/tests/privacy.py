#!/usr/bin/env python3
"""Offline privacy regression for the Alloy trace_identity pipeline.

Runs two local Alloy processes (public-preview sender, experimental debug
sink) over loopback inside a TemporaryDirectory, feeds synthetic OTLP JSON
through the sender and asserts sanitization on the sink's debug output.

Usage: python3 privacy.py /path/to/alloy-linux-amd64
"""
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "..", ".."))
HR = os.path.join(REPO, "k8s/infra/monitoring/alloy/helmrelease.yaml")

SINK = """otelcol.receiver.otlp "sink" {
  grpc {
    endpoint = "127.0.0.1:15417"
  }
  output {
    traces = [otelcol.exporter.debug.sink.input]
  }
}
otelcol.exporter.debug "sink" {
  verbosity = "detailed"
}
"""


def read_config():
    out = subprocess.run(
        ["yq", "-r", ".spec.values.alloy.alloy.configMap.content", HR],
        check=True, capture_output=True, text=True,
    )
    return out.stdout


def rewrite(config, workdir):
    c = config
    c = c.replace("/var/lib/alloy-queue", os.path.join(workdir, "queue"))
    c = c.replace("0.0.0.0:4317", "127.0.0.1:15317")
    c = c.replace("0.0.0.0:4318", "127.0.0.1:15318")
    c = c.replace("tempo.monitoring.svc.cluster.local:4317", "127.0.0.1:15417")
    c = c.replace(
        "http://prometheus-server.monitoring.svc.cluster.local/api/v1/write",
        "http://127.0.0.1:15501/api/v1/write",
    )
    c = c.replace("http://loki.monitoring.svc.cluster.local:3100", "http://127.0.0.1:15502")
    return c


def span_fixture(service, ns, trace_id, span_id, extra_resource=None, extra_attrs=None,
                 name="GET /test?SENSITIVE=1#frag", events=None, status_message=None,
                 scope="privacy-test"):
    resource_attrs = [
        {"key": "service.name", "value": {"stringValue": service}},
        {"key": "k8s.namespace.name", "value": {"stringValue": ns}},
    ]
    if extra_resource:
        resource_attrs += extra_resource
    span = {
        "traceId": trace_id,
        "spanId": span_id,
        "name": name,
        "kind": 2,
        "startTimeUnixNano": "1700000000000000000",
        "endTimeUnixNano": "1700000001000000000",
        "attributes": extra_attrs or [],
    }
    if status_message is not None:
        span["status"] = {"code": 2, "message": status_message}
    if events:
        span["events"] = events
    return {
        "resourceSpans": [{
            "resource": {"attributes": resource_attrs},
            "scopeSpans": [{"scope": {"name": scope}, "spans": [span]}],
        }],
    }


def post_traces(payload):
    req = urllib.request.Request(
        "http://127.0.0.1:15318/v1/traces",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=10) as r:
        assert r.status == 200, r.status


def wait_ready(log_path, needle, timeout=15):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if os.path.exists(log_path) and needle in open(log_path).read():
            return True
        time.sleep(0.3)
    raise RuntimeError("timeout waiting for %s in %s" % (needle, log_path))


def main():
    alloy = sys.argv[1]
    procs = []
    workdir = tempfile.TemporaryDirectory(prefix="privacy-test.")
    try:
        d = workdir.name
        os.mkdir(os.path.join(d, "queue"))

        sender_cfg = os.path.join(d, "sender.alloy")
        with open(sender_cfg, "w") as f:
            f.write(rewrite(read_config(), d))
        sink_cfg = os.path.join(d, "sink.alloy")
        with open(sink_cfg, "w") as f:
            f.write(SINK)

        sender_log = os.path.join(d, "sender.log")
        sink_log = os.path.join(d, "sink.log")
        procs.append(subprocess.Popen(
            [alloy, "run", "--stability.level=experimental", "--disable-reporting",
             "--storage.path=" + os.path.join(d, "sink-state"),
             "--server.http.listen-addr=127.0.0.1:15400", sink_cfg],
            stdout=open(sink_log, "w"), stderr=subprocess.STDOUT, cwd=d))
        procs.append(subprocess.Popen(
            [alloy, "run", "--stability.level=public-preview", "--disable-reporting",
             "--storage.path=" + os.path.join(d, "sender-state"),
             "--server.http.listen-addr=127.0.0.1:15399", sender_cfg],
            stdout=open(sender_log, "w"), stderr=subprocess.STDOUT, cwd=d))

        wait_ready(sender_log, "now listening for http traffic")
        wait_ready(sink_log, "otelcol.exporter.debug.sink")
        for _ in range(50):
            try:
                socket.create_connection(("127.0.0.1", 15318), timeout=0.5).close()
                break
            except OSError:
                time.sleep(0.3)
        else:
            raise RuntimeError("sender OTLP HTTP endpoint never listened")
        time.sleep(2)

        # Native producer: unrestricted keys carry markers everywhere.
        post_traces(span_fixture(
            "argocd-server", "argocd",
            "aaaa11112222333344445555666600aa", "111111111111110a",
            name="SELECT MARKER",
            extra_resource=[
                {"key": "user.email", "value": {"stringValue": "admin@MARKER"}},
                {"key": "custom.x", "value": {"stringValue": "MARKERX"}},
            ],
            extra_attrs=[
                {"key": "http.status_code", "value": {"intValue": "200"}},
                {"key": "http.route", "value": {"stringValue": "/auth?code=MARKER"}},
                {"key": "db.statement", "value": {"stringValue": "SELECT * FROM MARKER"}},
                {"key": "http.request.body", "value": {"stringValue": "MARKERBODY"}},
                {"key": "http.request.header.authorization", "value": {"stringValue": "Bearer MARKER"}},
                {"key": "baggage.user", "value": {"stringValue": "MARKER"}},
                {"key": "custom.secret", "value": {"stringValue": "MARKER"}},
                {"key": "exception.message", "value": {"stringValue": "boom MARKER"}},
            ],
            status_message="boom MARKERSTATUS",
            events=[
                {"name": "exception", "timeUnixNano": "1700000000500000000",
                 "attributes": [
                     {"key": "exception.type", "value": {"stringValue": "KeyError"}},
                     {"key": "exception.stacktrace", "value": {"stringValue": "trace MARKER"}},
                     {"key": "custom.note", "value": {"stringValue": "MARKER"}},
                 ]},
                {"name": "custom", "timeUnixNano": "1700000000500000000",
                 "attributes": [{"key": "x", "value": {"stringValue": "MARKER"}}]},
            ],
        ))

        # Restricted producer with a recognized grpc-style rpc.method:
        # operation name is derived from the method itself.
        post_traces(span_fixture(
            "argocd-controller", "argocd",
            "cccc11112222333344445555666600cc", "333333333333330c",
            name="MARKER",
            extra_attrs=[
                {"key": "rpc.method", "value": {"stringValue": "repository.RepoServerService/GenerateManifest"}},
            ],
        ))

        # Restricted producer under an allowlisted instrumentation scope:
        # operation name is derived from the scope.
        post_traces(span_fixture(
            "grafana", "monitoring",
            "dddd11112222333344445555666600dd", "444444444444440d",
            name="MARKER",
            scope="github.com/grafana/grafana/pkg/api/webassets",
        ))

        # Mealie postgres client span: statement-like operation and injected
        # peer.service get normalized to safe constants.
        post_traces(span_fixture(
            "mealie", "mealie",
            "eeee11112222333344445555666600ee", "555555555555550e",
            name="MARKER",
            extra_attrs=[
                {"key": "db.system", "value": {"stringValue": "postgresql"}},
                {"key": "db.operation.name", "value": {"stringValue": "SELECT MARKER"}},
                {"key": "peer.service", "value": {"stringValue": "MARKER"}},
            ],
        ))

        # Mealie HTTP server span: method + route become the operation name.
        post_traces(span_fixture(
            "mealie", "mealie",
            "eeee22222222333344445555666600ee", "555555555555551e",
            name="MARKER",
            extra_attrs=[
                {"key": "http.method", "value": {"stringValue": "GET"}},
                {"key": "http.route", "value": {"stringValue": "/api/app/about"}},
            ],
        ))

        # FastAPI ASGI send span: noisy internal name folds to a constant.
        post_traces(span_fixture(
            "mealie", "mealie",
            "eeee33333333333344445555666600ee", "555555555555552e",
            name="MARKER http send",
            scope="opentelemetry.instrumentation.fastapi",
        ))

        # Node SSR apps: a next.js SERVER span nested under the
        # instrumentation-http SERVER span is demoted to INTERNAL so RED
        # metrics only count the outer request.
        for prefix, service in (("5", "opennutrition"), ("6", "homepage"), ("7", "seerr"), ("8", "homarr")):
            trace_id = prefix + "fff11112222333344445555666600ff"
            outer_id = prefix + "66666666666660a"
            inner_id = prefix + "66666666666660b"
            post_traces({
                "resourceSpans": [{
                    "resource": {"attributes": [
                        {"key": "service.name", "value": {"stringValue": service}},
                        {"key": "k8s.namespace.name", "value": {"stringValue": service}},
                    ]},
                    "scopeSpans": [
                        {"scope": {"name": "@opentelemetry/instrumentation-http"},
                         "spans": [{
                             "traceId": trace_id,
                             "spanId": outer_id,
                             "name": "MARKER",
                             "kind": 2,
                             "startTimeUnixNano": "1700000000000000000",
                             "endTimeUnixNano": "1700000001000000000",
                         }]},
                        {"scope": {"name": "next.js"},
                         "spans": [{
                             "traceId": trace_id,
                             "spanId": inner_id,
                             "parentSpanId": outer_id,
                             "name": "MARKER",
                             "kind": 2,
                             "startTimeUnixNano": "1700000000200000000",
                             "endTimeUnixNano": "1700000000800000000",
                         }]},
                    ],
                }],
            })

        # Modern semconv: homarr postgres client span uses db.system.name.
        post_traces(span_fixture(
            "homarr", "homarr",
            "99991111222233334444555566660099", "9999999999999909",
            name="MARKER",
            extra_attrs=[
                {"key": "db.system.name", "value": {"stringValue": "postgresql"}},
                {"key": "db.operation.name", "value": {"stringValue": "SELECT"}},
                {"key": "peer.service", "value": {"stringValue": "MARKER"}},
            ],
        ))

        for prefix, service, key in (("c", "sonarr", "db.system"), ("d", "prowlarr", "db.system.name")):
            post_traces(span_fixture(
                service, "media", prefix * 32, prefix * 16, name="SELECT MARKER",
                extra_attrs=[
                    {"key": key, "value": {"stringValue": "postgresql"}},
                    {"key": "db.query.text", "value": {"stringValue": "SELECT MARKER"}},
                    {"key": "peer.service", "value": {"stringValue": "MARKER"}},
                ],
            ))

        # Gateway producer: keep original normalization + URL scrubbing.
        post_traces(span_fixture(
            "internal-gateway.istio-ingress-internal", "istio-ingress-internal",
            "bbbb11112222333344445555666600bb", "222222222222220b",
            name="GET /api?secret=MARKERGW#frag",
            extra_attrs=[
                {"key": "http.url", "value": {"stringValue": "https://x/path?secret=MARKERGW"}},
            ],
        ))

        wait_ready(sink_log, "bbbb11112222333344445555666600bb", timeout=20)
        time.sleep(3)
        for p in procs:
            p.terminate()
        for p in procs:
            p.wait(timeout=15)

        data = open(sink_log).read()
        failures = []

        for marker in ("MARKER", "MARKERX", "MARKERBODY", "MARKERSTATUS", "MARKERGW",
                       "SENSITIVE", "admin@", "SELECT *", "Bearer"):
            if marker in data:
                failures.append("marker leaked: %s" % marker)
        for want in ("aaaa11112222333344445555666600aa", "bbbb11112222333344445555666600bb",
                     "111111111111110a", "222222222222220b",
                     "service.name: Str(argocd-server)", "service.name: Str(internal-gateway)",
                     "exception.type: Str(KeyError)", "GET /api",
                     "http.status_code: Int(200)", "https://x/path"):
            if want not in data:
                failures.append("missing expected content: %s" % want)
        if "service.name: Str(internal-gateway.istio-ingress-internal)" in data:
            failures.append("gateway service.name was not canonicalized")
        if not re.search(r"Name\s*:\s*repository[.]RepoServerService/GenerateManifest", data):
            failures.append("RPC operation missing")
        if not re.search(r"Name\s*:\s*github[.]com/grafana/grafana/pkg/api/webassets", data):
            failures.append("scope-derived operation missing")
        if "peer.service: Str(mealie-postgres)" not in data:
            failures.append("mealie peer.service missing")
        if not re.search(r"Name\s*:\s*postgresql\b", data):
            failures.append("postgresql operation missing")
        if not re.search(r"Name\s*:\s*GET /api/app/about", data):
            failures.append("route-derived operation missing")
        if not re.search(r"Name\s*:\s*ASGI send", data):
            failures.append("ASGI operation missing")
        if "peer.service: Str(homarr-postgres)" not in data:
            failures.append("homarr peer.service missing")
        if "peer.service: Str(sonarr-postgres)" not in data:
            failures.append("sonarr peer.service missing")
        if "peer.service: Str(prowlarr-postgres)" not in data:
            failures.append("prowlarr peer.service missing")
        for prefix in "5678":
            for span_id, kind in ((prefix + "66666666666660a", "Server"),
                                  (prefix + "66666666666660b", "Internal")):
                match = re.search(r"\\n\s*ID\s+:\s*%s.*?Kind\s+:\s*(\w+)" % span_id, data, re.S)
                if not match or match.group(1) != kind:
                    failures.append("span %s not exported as %s" % (span_id, kind))

        if failures:
            print("FAIL")
            for f in failures:
                print(" -", f)
            print("logs:", sender_log, sink_log)
            return 1
        print("PASS: markers scrubbed, identity preserved")
        return 0
    finally:
        for p in procs:
            try:
                p.terminate()
            except OSError:
                pass
        for p in procs:
            try:
                p.wait(timeout=15)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
        workdir.cleanup()


if __name__ == "__main__":
    sys.exit(main())
