#!/usr/bin/env bash
# Run from the repo root after at least two scrapes. Query current series, not stale TSDB names.
set -euo pipefail
export KUBECONFIG=${KUBECONFIG:-talos/generated/kubeconfig}
api=/api/v1/namespaces/monitoring/services/http:prometheus-server:80/proxy/api/v1
# Event-only counters (WAL corruption, discarded samples/spans, failed OTLP exports)
# can be absent on healthy processes. Check their persistent companion signals instead.
failed=0
check() {
  local job=$1 names query result metric
  shift
  names=$(IFS='|'; echo "$*")
  query="count by (__name__) ({job=\"$job\",__name__=~\"$names\"})"
  result=$(kubectl get --raw "$api/query?query=$(jq -rn --arg q "$query" '$q|@uri')" | jq -ec 'if .status == "success" then [.data.result[].metric.__name__] else error(.error) end')
  for metric in "$@"; do
    if ! jq -e --arg m "$metric" 'index($m) != null' <<<"$result" >/dev/null; then
      echo "Missing: $job/$metric" >&2
      failed=1
    fi
  done
}
check alloy alloy_config_last_load_successful loki_write_dropped_entries_total \
  prometheus_remote_storage_samples_failed_total otelcol_exporter_queue_size otelcol_exporter_queue_capacity \
  otelcol_receiver_accepted_spans_total otelcol_receiver_failed_spans_total otelcol_receiver_refused_spans_total otelcol_exporter_sent_spans_total
check loki process_start_time_seconds loki_ingester_chunks_flush_failures_total loki_ingester_wal_disk_full_failures_total \
  loki_compactor_apply_retention_last_successful_run_timestamp_seconds loki_distributor_lines_received_total
check tempo process_start_time_seconds tempo_distributor_spans_received_total tempo_live_store_local_blocks_flushed_total \
  tempo_live_store_local_failed_flushes_total tempo_live_store_failed_completions_total tempo_backend_scheduler_work_flushes_failed_total \
  tempodb_compaction_errors_total tempodb_retention_errors_total tempodb_retention_duration_seconds_count \
  tempo_metrics_generator_registry_active_series tempo_metrics_generator_registry_series_limited_total \
  tempo_metrics_generator_spans_received_total tempo_metrics_generator_processor_service_graphs_dropped_edges_total \
  prometheus_remote_storage_queue_highest_sent_timestamp_seconds prometheus_remote_storage_samples_failed_total \
  prometheus_remote_storage_exemplars_failed_total
if (( failed )); then exit 1; fi
echo 'Required Alloy, Loki and Tempo metric families present.'
