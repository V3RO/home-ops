"""Read-only backup metadata and single-object DELETE audit."""

import json
import os
import re
import stat
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import urlopen

ROOT = Path("/data")
LOKI = "http://loki.monitoring.svc.cluster.local:3100/loki/api/v1/query_range"
DAY = 86400
LIMIT = 5000
DELETE = re.compile(
    r"^\d\d:\d\d:\d\d \| vgw \| 204 \| [^|]+ \| [^|]+ \| DELETE \| "
    r"/([a-z0-9.-]+)/([A-Za-z0-9._:/-]+) \| [^|]*\| (.*)$"
)


def regular(path):
    try:
        info = path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    return info if stat.S_ISREG(info.st_mode) else None


def entries(directory):
    try:
        return list(directory.iterdir())
    except FileNotFoundError:
        return []


def directory(path):
    if path.is_symlink():
        raise ValueError("unexpected symlink in backup tree")
    return path


def restic(root):
    repo = directory(directory(root / "minecraft-backups") / "minecraft-vanilla-restic")
    for folder, metric, reduce in (
        ("locks", "oldest_lock", min),
        ("snapshots", "latest_snapshot", max),
    ):
        stamps = [info.st_mtime for p in entries(directory(repo / folder))
                  if re.fullmatch("[0-9a-f]{64}", p.name)
                  and (info := regular(p)) and info.st_size]
        yield f'versitygw_restic_{metric}_timestamp_seconds{{repository="minecraft"}} {reduce(stamps, default=0)}'


def cnpg(root, clients, now):
    base = directory(root / "cnpg-backups")
    found = {p.name for p in base.iterdir() if re.fullmatch("[a-z0-9-]+", p.name)
             and p.is_dir(follow_symlinks=False)}
    for client in sorted(found | clients):
        cluster = client + "-postgres"
        labels = f'db_cluster="{cluster}"'
        yield f'versitygw_cnpg_unconfigured{{{labels}}} {int(client not in clients)}'
        if client not in clients:
            continue
        latest = incomplete = 0
        backups = directory(directory(directory(base / client) / cluster) / "base")
        for folder in entries(backups):
            if not re.fullmatch(r"\d{8}T\d{6}", folder.name) or not folder.is_dir(follow_symlinks=False):
                continue
            marker = folder / "backup.info"
            info = regular(marker)
            done = False
            if info and info.st_size <= 1024 * 1024:
                done = b"status=DONE" in marker.read_bytes().splitlines()
            if done and any(p.name.startswith("data.tar") and (s := regular(p)) and s.st_size
                            for p in folder.iterdir()):
                latest = max(latest, info.st_mtime)
            elif now - folder.stat().st_mtime > DAY:
                incomplete += 1
                print("Incomplete CNPG backup:", cluster, folder.name, flush=True)
        yield f'versitygw_cnpg_incomplete{{{labels}}} {incomplete}'
        yield f'versitygw_cnpg_latest_backup_timestamp_seconds{{{labels}}} {latest}'


def deletes(start, end):
    params = urlencode({
        "query": '{namespace="versitygw"} |= " | DELETE | " |= " | 204 | "',
        "start": start, "end": end, "limit": LIMIT,
    })
    with urlopen(LOKI + "?" + params, timeout=45) as response:
        result = json.load(response)
    if result["status"] != "success" or result.get("warnings"):
        raise ValueError("incomplete Loki response")
    rows = [row for stream in result["data"]["result"] for row in stream["values"]]
    # Never report a clean audit based on a truncated response.
    if len(rows) >= LIMIT:
        if end - start <= 60:
            raise ValueError("Loki limit exceeded")
        mid = (start + end) // 2
        yield from deletes(start, mid)
        yield from deletes(mid, end)
    else:
        yield from rows


def residuals(root, buckets, now):
    latest = {}
    skipped = 0
    # Allow five minutes for log ingestion and filesystem visibility.
    end = int(now) - 300
    for ts, line, *_ in deletes(end - DAY, end):
        match = DELETE.match(line)
        if not match:
            skipped += 1
            continue
        bucket, key, query = match.groups()
        if (bucket not in buckets or query.strip() not in ("", "x-id=DeleteObject")
                or any(part in ("", ".", "..") for part in key.split("/"))):
            skipped += 1
            continue
        pair = bucket, key
        latest[pair] = max(latest.get(pair, 0), int(ts))

    counts = Counter()
    checked = 0
    for (bucket, key), ts in latest.items():
        path = root / bucket / key
        if any(p.is_symlink() for p in reversed(path.parents)):
            skipped += 1
            continue
        info = regular(path)
        checked += 1
        # A later write can legitimately recreate a key. Timestamps are
        # evidence for review, not proof or authorization to remove data.
        if info and info.st_mtime_ns <= ts:
            counts[bucket] += 1
            if counts[bucket] <= 10:
                print("Review DELETE:", bucket, key, ts, flush=True)
    yield f"versitygw_delete_keys_checked {checked}"
    yield f"versitygw_delete_entries_skipped {skipped}"
    for bucket in sorted(buckets):
        yield f'versitygw_delete_candidates{{bucket="{bucket}"}} {counts[bucket]}'


def refresh():
    global payload
    clients = set(os.environ["CNPG_CLIENTS"].split(","))
    buckets = set(os.environ["BUCKETS"].split(","))
    while True:
        now = time.time()
        lines = []
        for name, audit in [("restic", restic(ROOT)), ("cnpg", cnpg(ROOT, clients, now)),
                            ("deletes", residuals(ROOT, buckets, now))]:
            try:
                lines.extend(list(audit))
            except Exception as exc:
                print("Audit failed:", name, type(exc).__name__, flush=True)
                lines.append(f'versitygw_audit_success{{check="{name}"}} 0')
            else:
                lines.append(f'versitygw_audit_success{{check="{name}"}} 1')
        lines.append(f"versitygw_audit_timestamp_seconds {now}")
        payload = ("\n".join(lines) + "\n").encode()
        time.sleep(3600)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/metrics":
            return self.send_error(404)
        if not payload:
            return self.send_error(503)
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.end_headers()
        self.wfile.write(payload)
        try:
            self.wfile.write(Path('/inventory/inventory.prom').read_bytes())
        except OSError:
            pass  # Missing inventory is alerted separately, including before first run.

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    payload = b""
    threading.Thread(target=refresh, daemon=True).start()
    HTTPServer(("0.0.0.0", 9837), Handler).serve_forever()
