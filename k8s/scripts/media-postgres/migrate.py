#!/usr/bin/env python3
"""Offline-orchestrated migration tool for the media shared PostgreSQL cluster."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

APPS = {
    "chaptarr": ["chaptarr", "chaptarr_log", "chaptarr_cache"],
    "prowlarr": ["prowlarr_main", "prowlarr_log"],
    "radarr": ["radarr_main", "radarr_log"],
    "sonarr": ["sonarr_main", "sonarr_log"],
    "seerr": ["seerr"],
    "qui": ["qui"],
}
KUBE = [
    "kubectl",
    "--kubeconfig",
    str(Path(__file__).resolve().parents[3] / "talos/generated/kubeconfig"),
    "-n",
    "media",
]
REPO_ROOT = Path(__file__).resolve().parents[3]
TARGET_CLUSTER = "media-postgres"
POSTGRES_IMAGE = "docker.io/library/postgres:18-alpine"
SNAPSHOT_RE = re.compile(r"^[0-9A-F-]+\s*$")

PREFLIGHT_SQL = """
SELECT json_build_array(
    system_identifier::text,
    pg_is_in_recovery(),
    current_setting('server_version_num')::int/10000,
    pg_get_userbyid(datdba),
    pg_encoding_to_char(encoding),
    datcollate,
    datctype,
    (SELECT count(*) FROM pg_largeobject_metadata),
    (SELECT count(*) FROM pg_namespace
     WHERE nspname !~ '^pg_' AND nspname NOT IN ('public','information_schema')),
    (SELECT count(*) FROM pg_extension WHERE extname<>'plpgsql'),
    (SELECT count(*) FROM pg_class
     WHERE relnamespace='public'::regnamespace
       AND (relkind NOT IN ('S','r','i','v') OR relpersistence<>'p'
            OR relrowsecurity OR relowner<>datdba)),
    (SELECT count(*) FROM pg_class WHERE relnamespace='public'::regnamespace),
    (SELECT rolcanlogin AND NOT (rolsuper OR rolcreatedb OR rolcreaterole
                                 OR rolreplication OR rolbypassrls)
     FROM pg_roles WHERE oid=datdba)
) FROM pg_database CROSS JOIN pg_control_system()
WHERE datname=current_database();
"""

ACCESS_SQL = """
SELECT datname,rolname,has_database_privilege(rolname,datname,'CONNECT')
FROM pg_database CROSS JOIN pg_roles
WHERE NOT datistemplate
  AND rolname IN ('chaptarr','sonarr','radarr','prowlarr','seerr','qui')
"""

ACTIVITY_SQL = """
SELECT count(*) FROM pg_stat_activity
WHERE backend_type='client backend'
  AND pid<>pg_backend_pid()
  AND usename IN ('chaptarr','sonarr','radarr','prowlarr','seerr','qui')
"""

FINGERPRINT_SQL = r"""SET TIME ZONE 'UTC'; SET datestyle='ISO, MDY'; SET extra_float_digits=3;
SELECT format(
    'SELECT json_build_array(''table'',%L,count(*),encode(sha256(convert_to(coalesce(string_agg(h, '''' ORDER BY h COLLATE "C"), ''''), ''UTF8'')), ''hex'')) FROM (SELECT encode(sha256(convert_to(row_to_json(t)::text, ''UTF8'')), ''hex'') AS h FROM ONLY public.%I t) s',
    relname,
    relname
) FROM pg_class
WHERE relnamespace='public'::regnamespace AND relkind='r'
ORDER BY relname
\gexec
SELECT format(
    'SELECT json_build_array(''sequence'',%L,last_value,is_called) FROM public.%I',
    relname,
    relname
) FROM pg_class
WHERE relnamespace='public'::regnamespace AND relkind='S'
ORDER BY relname
\gexec
"""


class MigrationError(Exception):
    pass


def run(cmd: list[str], label: str, *, input_data: bytes | None = None, stdin=None) -> bytes:
    try:
        result = subprocess.run(
            cmd,
            input=input_data,
            stdin=stdin if stdin is not None or input_data is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        code = getattr(exc, "returncode", None)
        detail = f" exit={code}" if code is not None else ""
        raise MigrationError(f"{label} failed{detail}") from None
    return result.stdout


def run_to_file(cmd: list[str], path: Path, label: str) -> None:
    with path.open("wb") as handle:
        try:
            subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=handle, stderr=subprocess.PIPE, check=True)
        except (OSError, subprocess.CalledProcessError) as exc:
            code = getattr(exc, "returncode", None)
            detail = f" exit={code}" if code is not None else ""
            raise MigrationError(f"{label} failed{detail}") from None


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def kube_json(args: list[str], label: str):
    raw = run(KUBE + args, label)
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        raise MigrationError(f"{label} returned invalid metadata") from None


def load_clusters() -> dict[str, dict]:
    data = kube_json(["get", "clusters.postgresql.cnpg.io", "-o", "json"], "read CNPG clusters")
    return {item.get("metadata", {}).get("name", ""): item for item in data.get("items", [])}


def condition(item: dict, name: str) -> bool:
    return any(
        entry.get("type") == name and entry.get("status") == "True"
        for entry in item.get("status", {}).get("conditions", [])
    )


def cluster_info(clusters: dict[str, dict], name: str) -> dict:
    item = clusters.get(name)
    if not item:
        raise MigrationError(f"CNPG cluster {name} is missing")
    status = item.get("status", {})
    primary = status.get("currentPrimary", "")
    system_id = str(status.get("systemID", ""))
    if not primary.startswith(name + "-"):
        raise MigrationError(f"CNPG cluster {name} has an unexpected primary")
    if not system_id:
        raise MigrationError(f"CNPG cluster {name} has no system identifier")
    for name_condition in ("Ready", "ReplicasHealthy", "ContinuousArchiving"):
        if not condition(item, name_condition):
            raise MigrationError(f"CNPG cluster {name} is not {name_condition}")
    if status.get("readyInstances") != 2:
        raise MigrationError(f"CNPG cluster {name} does not have 2 ready instances")
    return {
        "name": name,
        "primary": primary,
        "systemID": system_id,
        "prefix": KUBE + ["exec", "-i", primary, "-c", "postgres", "--"],
    }


def discover_clusters() -> dict:
    clusters = load_clusters()
    target = cluster_info(clusters, TARGET_CLUSTER)
    sources = {app: cluster_info(clusters, f"{app}-postgres") for app in APPS}
    ids = [target["systemID"], *[info["systemID"] for info in sources.values()]]
    if len(ids) != len(set(ids)):
        raise MigrationError("CNPG cluster system identifiers are not distinct")
    return {"target": target, "sources": sources}


def psql(prefix: list[str], db: str, sql: str, label: str) -> str:
    raw = psql_bytes(prefix, db, sql, label)
    return raw.decode("utf-8", "replace").strip()


def psql_bytes(prefix: list[str], db: str, sql: str, label: str) -> bytes:
    return run(
        prefix
        + [
            "psql",
            "-XqAt",
            "-v",
            "ON_ERROR_STOP=1",
            "-U",
            "postgres",
            "-d",
            db,
            "-c",
            sql,
        ],
        label,
    )


def database_facts(prefix: list[str], db: str, app: str, system_id: str) -> list:
    raw = psql(prefix, db, PREFLIGHT_SQL, f"preflight database {db}")
    try:
        row = json.loads(raw)
    except json.JSONDecodeError:
        raise MigrationError(f"preflight database {db} returned invalid metadata") from None
    expected_prefix = [system_id, False, 18, app, "UTF8", "C", "C", 0, 0, 0, 0]
    if row[:11] != expected_prefix or row[12] is not True:
        raise MigrationError(f"preflight database {db} does not match required shape")
    return row


def normalize_schema(data: bytes) -> bytes:
    lines = []
    for line in data.decode("utf-8").splitlines(keepends=True):
        if line.startswith("\\restrict "):
            line = "\\restrict\n"
        elif line.startswith("\\unrestrict "):
            line = "\\unrestrict\n"
        elif line.startswith("-- Dumped from database version "):
            line = "-- Dumped from database version\n"
        elif line.startswith("-- Dumped by pg_dump version "):
            line = "-- Dumped by pg_dump version\n"
        lines.append(line)
    return "".join(lines).encode("utf-8")


def schema_hash(data: bytes) -> str:
    return hashlib.sha256(normalize_schema(data)).hexdigest()


def schema_has_objects(data: bytes) -> bool:
    for line in normalize_schema(data).decode("utf-8").splitlines():
        if re.match(r"^(CREATE|ALTER|GRANT|REVOKE|COMMENT)\b", line):
            return True
    return False


def parse_fingerprint(output: str) -> dict:
    tables = {}
    sequences = {}
    for line in output.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            raise MigrationError("fingerprint output was invalid") from None
        if len(row) == 4 and row[0] == "table":
            tables[row[1]] = {"rows": row[2], "digest": row[3]}
        elif len(row) == 4 and row[0] == "sequence":
            sequences[row[1]] = {"last_value": row[2], "is_called": row[3]}
        else:
            raise MigrationError("fingerprint output had an unexpected row shape")
    return {"tables": tables, "sequences": sequences}


def capture_snapshot(prefix: list[str], db: str, artifact_base: Path | None = None) -> dict:
    cmd = prefix + ["psql", "-XqAt", "-U", "postgres", "-v", "ON_ERROR_STOP=1", "-d", db]
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    except OSError:
        raise MigrationError(f"could not start snapshot session for {db}") from None

    try:
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY; SELECT pg_export_snapshot();\n")
        proc.stdin.flush()
        snapshot = proc.stdout.readline()
        if not SNAPSHOT_RE.match(snapshot):
            raise MigrationError(f"could not export a snapshot for {db}")
        snapshot = snapshot.strip()

        dump_sha = None
        if artifact_base is not None:
            archive = artifact_base.with_suffix(".dump")
            run_to_file(
                prefix + ["pg_dump", "-U", "postgres", "-Fc", "-d", db, f"--snapshot={snapshot}"],
                archive,
                f"export database {db}",
            )
            dump_sha = sha256_file(archive)

        schema_cmd = prefix + ["pg_dump", "-s", "-U", "postgres", "-d", db, f"--snapshot={snapshot}"]
        schema = run(schema_cmd, f"export schema for {db}")
        normalized = schema_hash(schema)
        if artifact_base is not None:
            artifact_base.with_suffix(".schema.sql").write_bytes(schema)

        out, _err = proc.communicate(FINGERPRINT_SQL + "\nCOMMIT;\n")
        if proc.returncode != 0:
            raise MigrationError(f"fingerprint database {db} failed")
        result = parse_fingerprint(out)
        result["schema_sha256"] = normalized
        result["snapshot"] = snapshot
        if dump_sha is not None:
            result["archive_sha256"] = dump_sha
        return result
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def fingerprints_equal(left: dict, right: dict, *, sequences: bool = True) -> bool:
    if left.get("schema_sha256") != right.get("schema_sha256"):
        return False
    if left.get("tables") != right.get("tables"):
        return False
    if sequences and left.get("sequences") != right.get("sequences"):
        return False
    return True


def sequence_names_equal(left: dict, right: dict) -> bool:
    return set(left.get("sequences", {})) == set(right.get("sequences", {}))


def prepare_directory(path: Path, *, allow_existing_empty: bool = False) -> Path:
    root = path.expanduser().resolve()
    if root.is_relative_to(REPO_ROOT):
        raise MigrationError("export directory must be outside the git repository")
    if root.exists():
        if not allow_existing_empty or not root.is_dir() or any(root.iterdir()):
            raise MigrationError("export directory already exists or is not empty")
    else:
        root.mkdir(parents=True, mode=0o700)
    root.chmod(0o700)
    return root


def write_manifest(directory: Path, manifest: dict) -> None:
    temporary = directory / ".manifest.json.tmp"
    final = directory / "manifest.json"
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(manifest, handle, indent=2, sort_keys=True)
        handle.write("\n")
    os.replace(temporary, final)


def load_manifest(directory: Path) -> dict:
    try:
        manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raise MigrationError("manifest is missing or invalid") from None
    if (
        manifest.get("version") != 1
        or manifest.get("targetCluster") != TARGET_CLUSTER
        or manifest.get("applications") != APPS
    ):
        raise MigrationError("manifest metadata is invalid")
    expected = {db for databases in APPS.values() for db in databases}
    if set(manifest.get("databases", {})) != expected:
        raise MigrationError("manifest database set is incomplete")
    for app, databases in APPS.items():
        for db in databases:
            if manifest["databases"][db].get("application") != app:
                raise MigrationError(f"manifest application mapping for {db} is invalid")
    return manifest


def verify_archives(directory: Path, manifest: dict) -> None:
    for db, entry in manifest["databases"].items():
        if entry.get("archive") != f"{db}.dump" or entry.get("schema") != f"{db}.schema.sql":
            raise MigrationError(f"manifest artifact names for {db} are invalid")
        archive = directory / entry["archive"]
        if not archive.is_file() or sha256_file(archive) != entry["fingerprint"]["archive_sha256"]:
            raise MigrationError(f"archive for {db} is missing or tampered")
        schema = directory / entry["schema"]
        if not schema.is_file() or schema_hash(schema.read_bytes()) != entry["fingerprint"]["schema_sha256"]:
            raise MigrationError(f"schema export for {db} is missing or tampered")


def check_access_matrix(target_prefix: list[str]) -> None:
    raw = psql(target_prefix, "postgres", ACCESS_SQL, "check shared-cluster access")
    rows = [line.split("|") for line in raw.splitlines() if line]
    allowed = {(db, role) for db, role, flag in rows if flag == "t"}
    required = {(db, app) for app, databases in APPS.items() for db in databases}
    missing = required - allowed
    if missing or allowed != required:
        raise MigrationError("shared-cluster database access matrix is incorrect")


def check_no_clients(prefix: list[str]) -> None:
    if psql(prefix, "postgres", ACTIVITY_SQL, "check application database clients") != "0":
        raise MigrationError("application database clients are still connected")


def check_fence(policy: dict) -> None:
    spec = policy.get("spec", {})
    apps = sorted(APPS)
    clusters = [f"{app}-postgres" for app in apps] + [TARGET_CLUSTER]

    def selector(key, values):
        return {"matchExpressions": [{"key": key, "operator": "In", "values": values}]}

    expected = {
        "toEndpoints": [selector("cnpg.io/cluster", clusters)],
        "toPorts": [{"ports": [{"port": "5432", "protocol": "TCP"}]}],
    }
    if (
        policy.get("metadata", {}).get("deletionTimestamp")
        or spec.get("endpointSelector") != selector("app.kubernetes.io/instance", apps)
        or spec.get("egressDeny") != [expected]
    ):
        raise MigrationError("expected the full application database fence (migrationFence: all)")


def enforce_frozen() -> None:
    data = kube_json(["get", "deploy,sts,cronjob", "-o", "json"], "read workload freeze state")
    items = {(item.get("kind"), item.get("metadata", {}).get("name")): item for item in data.get("items", [])}
    for app in APPS:
        kind = "StatefulSet" if app == "seerr" else "Deployment"
        item = items.get((kind, app))
        if not item:
            raise MigrationError(f"workload {app} is missing")
        desired = item.get("spec", {}).get("replicas", 1)
        current = item.get("status", {}).get("replicas", 0)
        if desired != 0 or current != 0:
            raise MigrationError(f"workload {app} is not scaled to zero")
    configarr = items.get(("CronJob", "configarr"))
    if not configarr or configarr.get("spec", {}).get("suspend") is not True:
        raise MigrationError("configarr CronJob is not suspended")
    check_fence(
        kube_json(
            ["get", "ciliumnetworkpolicy", "media-postgres-migration-fence", "-o", "json"],
            "read application database fence",
        )
    )
    pods = kube_json(
        ["get", "pods", "-l", f"app.kubernetes.io/instance in ({','.join(APPS)})", "-o", "json"],
        "check for remaining application pods",
    )
    if pods.get("items") != []:
        raise MigrationError("application pods still exist; wait for termination")
    jobs = kube_json(["get", "jobs", "-o", "json"], "read active jobs")
    if any(item.get("status", {}).get("active", 0) for item in jobs.get("items", [])):
        raise MigrationError("active jobs are present in the media namespace")
    state = discover_clusters()
    for info in [state["target"], *state["sources"].values()]:
        check_no_clients(info["prefix"])


def preflight(check_target_empty: bool = True) -> dict:
    state = discover_clusters()
    for app, databases in APPS.items():
        source = state["sources"][app]
        for db in databases:
            row = database_facts(source["prefix"], db, app, source["systemID"])
            if row[11] <= 0:
                raise MigrationError(f"source database {db} is empty")
    target = state["target"]
    check_access_matrix(target["prefix"])
    if check_target_empty:
        for app, databases in APPS.items():
            for db in databases:
                target_empty(target["prefix"], db, app, target["systemID"])
    return state


def target_empty(prefix: list[str], db: str, app: str, system_id: str) -> None:
    row = database_facts(prefix, db, app, system_id)
    if row[11] != 0:
        raise MigrationError(f"target database {db} is not empty")
    schema = run(prefix + ["pg_dump", "-s", "-U", "postgres", "-d", db], f"inspect target schema {db}")
    if schema_has_objects(schema):
        raise MigrationError(f"target schema for {db} is not empty")


def export_databases(directory: Path, mode: str, writers_fenced: bool) -> Path:
    os.umask(0o077)
    if mode == "live" and not writers_fenced:
        raise MigrationError("live export requires --writers-fenced")
    root = prepare_directory(directory, allow_existing_empty=(mode == "rehearsal"))
    if mode == "live":
        enforce_frozen()
    state = discover_clusters()
    manifest = {
        "version": 1,
        "mode": mode,
        "targetCluster": TARGET_CLUSTER,
        "targetSystemID": state["target"]["systemID"],
        "applications": APPS,
        "systemIDs": {"target": state["target"]["systemID"]},
        "databases": {},
    }
    for app, databases in APPS.items():
        source = state["sources"][app]
        manifest["systemIDs"][app] = source["systemID"]
        for db in databases:
            row = database_facts(source["prefix"], db, app, source["systemID"])
            if row[11] <= 0:
                raise MigrationError(f"source database {db} is empty")
            base = root / db
            fingerprint = capture_snapshot(source["prefix"], db, base)
            fingerprint["public_object_count"] = row[11]
            manifest["databases"][db] = {
                "application": app,
                "sourceDatabase": db,
                "targetDatabase": db,
                "sourceCluster": f"{app}-postgres",
                "sourceSystemID": source["systemID"],
                "targetCluster": TARGET_CLUSTER,
                "targetSystemID": state["target"]["systemID"],
                "archive": f"{db}.dump",
                "schema": f"{db}.schema.sql",
                "fingerprint": fingerprint,
            }
            print(f"exported {db}: sha256={fingerprint['archive_sha256']}")
    if mode == "live":
        enforce_frozen()
    write_manifest(root, manifest)
    print(f"manifest written: {root / 'manifest.json'}")
    return root


def source_state_from_manifest(manifest: dict) -> dict:
    state = discover_clusters()
    if state["target"]["systemID"] != manifest["targetSystemID"]:
        raise MigrationError("target cluster system identifier changed")
    for app in APPS:
        if state["sources"][app]["systemID"] != manifest["systemIDs"][app]:
            raise MigrationError(f"source cluster for {app} changed")
    return state


def capture_source_current(state: dict, manifest: dict) -> dict:
    current = {}
    for db, entry in manifest["databases"].items():
        app = entry["application"]
        current[db] = capture_snapshot(state["sources"][app]["prefix"], db)
    return current


def require_source_unchanged(state: dict, manifest: dict) -> dict:
    current = capture_source_current(state, manifest)
    for db, fingerprint in current.items():
        if not fingerprints_equal(fingerprint, manifest["databases"][db]["fingerprint"], sequences=True):
            raise MigrationError(f"source database {db} changed after export")
    return current


def restore_archive(prefix: list[str], archive: Path, db: str, app: str) -> None:
    with archive.open("rb") as handle:
        run(
            prefix
            + [
                "pg_restore",
                "-U",
                "postgres",
                f"--role={app}",
                "--no-owner",
                "--exit-on-error",
                "--single-transaction",
                "-d",
                db,
            ],
            f"restore database {db}",
            stdin=handle,
        )


def restore_databases(directory: Path, writers_fenced: bool, confirm_target: str | None) -> None:
    if not writers_fenced or confirm_target != TARGET_CLUSTER:
        raise MigrationError("restore requires --writers-fenced and --confirm-target media-postgres")
    manifest = load_manifest(directory)
    if manifest.get("mode") != "live":
        raise MigrationError("refusing to restore rehearsal artifacts")
    verify_archives(directory, manifest)
    enforce_frozen()
    state = source_state_from_manifest(manifest)
    require_source_unchanged(state, manifest)
    target = state["target"]
    check_access_matrix(target["prefix"])
    for app, databases in APPS.items():
        for db in databases:
            target_empty(target["prefix"], db, app, target["systemID"])
    enforce_frozen()
    for db, entry in manifest["databases"].items():
        app = entry["application"]
        target_empty(target["prefix"], db, app, target["systemID"])
        archive = directory / entry["archive"]
        restore_archive(target["prefix"], archive, db, app)
        print(f"restored {db}")


def print_summary(db: str, fingerprint: dict) -> None:
    tables = fingerprint.get("tables", {})
    sequences = fingerprint.get("sequences", {})
    rows = sum(entry["rows"] for entry in tables.values())
    print(f"{db}: tables={len(tables)} rows={rows} sequences={len(sequences)}")


def verify_databases(directory: Path) -> None:
    manifest = load_manifest(directory)
    if manifest.get("mode") != "live":
        raise MigrationError("verify requires live-export artifacts")
    verify_archives(directory, manifest)
    enforce_frozen()
    state = source_state_from_manifest(manifest)
    current_sources = require_source_unchanged(state, manifest)
    target = state["target"]
    check_access_matrix(target["prefix"])
    for db, entry in manifest["databases"].items():
        database_facts(target["prefix"], db, entry["application"], target["systemID"])
        expected = entry["fingerprint"]
        target_current = capture_snapshot(target["prefix"], db)
        if not fingerprints_equal(target_current, expected, sequences=True):
            raise MigrationError(f"restored database {db} does not match export")
        if not fingerprints_equal(current_sources[db], target_current, sequences=True):
            raise MigrationError(f"restored database {db} does not match source")
        print_summary(db, target_current)
    enforce_frozen()
    print("verification passed")


def start_disposable_postgres() -> str:
    cmd = [
        "podman",
        "run",
        "--rm",
        "-d",
        "--pull=never",
        "--network=none",
        "--tmpfs",
        "/var/lib/postgresql:rw,size=1g",
        "-e",
        "POSTGRES_HOST_AUTH_METHOD=trust",
        "-e",
        "POSTGRES_INITDB_ARGS=--locale=C --encoding=UTF8",
        POSTGRES_IMAGE,
        "-c",
        "listen_addresses=",
    ]
    cid = run(cmd, "start disposable PostgreSQL").decode().strip()
    deadline = time.time() + 90
    while time.time() < deadline:
        probe = subprocess.run(
            ["podman", "exec", cid, "cat", "/proc/1/comm"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        if probe.stdout.decode().strip() == "postgres":
            ready = subprocess.run(
                ["podman", "exec", "--user", "postgres", cid, "pg_isready"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
            if ready.returncode == 0:
                return cid
        time.sleep(0.5)
    stop_disposable_postgres(cid)
    raise MigrationError("disposable PostgreSQL did not become ready")


def stop_disposable_postgres(cid: str) -> None:
    subprocess.run(["podman", "stop", cid], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)


def rehearsal() -> None:
    cid = None
    with tempfile.TemporaryDirectory(prefix="media-postgres-rehearsal-", dir="/dev/shm") as temp:
        root = Path(temp)
        root.chmod(0o700)
        export_databases(root, "rehearsal", writers_fenced=False)
        manifest = load_manifest(root)
        verify_archives(root, manifest)
        try:
            cid = start_disposable_postgres()
            prefix = ["podman", "exec", "-i", "--user", "postgres", cid]
            for app, databases in APPS.items():
                run(prefix + ["createuser", app], f"create rehearsal role {app}")
                for db in databases:
                    run(prefix + ["createdb", "-O", app, db], f"create rehearsal database {db}")
            for db, entry in manifest["databases"].items():
                app = entry["application"]
                archive = root / entry["archive"]
                restore_archive(prefix, archive, db, app)
                restored = capture_snapshot(prefix, db)
                expected = entry["fingerprint"]
                if not fingerprints_equal(restored, expected, sequences=False):
                    schema_match = restored.get("schema_sha256") == expected.get("schema_sha256")
                    table_match = restored.get("tables") == expected.get("tables")
                    raise MigrationError(
                        f"rehearsal restore for {db} does not match export "
                        f"(schema_match={schema_match} table_match={table_match})"
                    )
                if not sequence_names_equal(restored, expected):
                    raise MigrationError(f"rehearsal restored sequence names differ for {db}")
                drift = sum(
                    restored["sequences"][name] != value
                    for name, value in expected["sequences"].items()
                )
                print_summary(db, restored)
                print(f"{db}: sequence_drift={drift}")
            print("rehearsal passed")
        finally:
            if cid:
                stop_disposable_postgres(cid)


def cmd_preflight(_args) -> None:
    preflight()
    print("preflight passed")


def cmd_export(args) -> None:
    export_databases(Path(args.directory), "live", args.writers_fenced)


def cmd_restore(args) -> None:
    restore_databases(Path(args.directory), args.writers_fenced, args.confirm_target)


def cmd_verify(args) -> None:
    verify_databases(Path(args.directory))


def cmd_frozen(_args) -> None:
    enforce_frozen()
    print("freeze checks passed")


def cmd_rehearse(_args) -> None:
    rehearsal()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Export, restore, and verify media PostgreSQL databases without sharing secrets or data in output."
    )
    sub = parser.add_subparsers(dest="command", required=True)
    preflight_parser = sub.add_parser("preflight", help="run read-only source/target validation")
    preflight_parser.set_defaults(func=cmd_preflight)

    export_parser = sub.add_parser("export", help="export all live application databases")
    export_parser.add_argument("directory")
    export_parser.add_argument("--writers-fenced", action="store_true")
    export_parser.set_defaults(func=cmd_export)

    restore_parser = sub.add_parser("restore", help="restore a live export into media-postgres")
    restore_parser.add_argument("directory")
    restore_parser.add_argument("--writers-fenced", action="store_true")
    restore_parser.add_argument("--confirm-target")
    restore_parser.set_defaults(func=cmd_restore)

    verify_parser = sub.add_parser("verify", help="verify a restored live export")
    verify_parser.add_argument("directory")
    verify_parser.set_defaults(func=cmd_verify)

    frozen_parser = sub.add_parser("frozen", help="run read-only application freeze checks")
    frozen_parser.set_defaults(func=cmd_frozen)

    rehearse_parser = sub.add_parser("rehearse", help="read-only live export plus disposable networkless restore test")
    rehearse_parser.set_defaults(func=cmd_rehearse)
    return parser


def main(argv: list[str] | None = None) -> int:
    os.umask(0o077)
    args = build_parser().parse_args(argv)
    try:
        args.func(args)
    except MigrationError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("error: interrupted; stop and inspect the migration state before retrying", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
