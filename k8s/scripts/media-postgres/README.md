# Media PostgreSQL migration tooling

`migrate.py` stages the offline move of the six media applications (11 small databases) from their dedicated CNPG clusters into the shared `media-postgres` cluster. It uses only Python's standard library, `kubectl exec` for cluster access, and disposable podman containers for rehearsal. It does not print dumps, rows, secrets, or database error text that could contain data.

## Commands

Run from this directory with Python 3.10 or newer, for example:

```sh
python3 migrate.py --help
```

If the system Python is unavailable or too old, use:

```sh
nix shell nixpkgs#python3
```

Rehearsal requires a locally cached `docker.io/library/postgres:18-alpine` image and a Linux `/dev/shm` filesystem for temporary rehearsal artifacts.

Read-only cluster validation:

```sh
python3 migrate.py preflight
```

Live read-only rehearsal while application writers remain online:

```sh
python3 migrate.py rehearse
```

Rehearsal exports through read-only snapshots, restores into one newly created networkless podman PostgreSQL container using only tmpfs, exposes no ports and creates no persistent volumes, then stops that container. It strictly compares schema and table fingerprints and reports sequence drift separately because sequences are not MVCC-stable while writers remain online.

Live export, after independently fencing every writer and verifying backups:

```sh
python3 migrate.py export /private/new/export-directory --writers-fenced
python3 migrate.py restore /private/new/export-directory --writers-fenced --confirm-target media-postgres
python3 migrate.py verify /private/new/export-directory
```

The export directory must be fresh, empty, private, and outside this git repository. Archives are custom-format `pg_dump` output created from exported snapshots, hashed with SHA-256, and the manifest is written atomically last. Rehearsal artifacts are never accepted for live restore.

## Operational rules

- Stop at the first failure. Do not continue a partially completed migration manually without understanding the exact state.
- Restore is **not atomic across databases**. Each database restore is one transaction, but different databases can complete or fail independently.
- Never rerun restore into partially populated databases. The tool deliberately refuses nonempty targets and uses no clean, drop, or create mode.
- Independently fence all writers before live export and keep them fenced through verification: scale the six applications down, suspend ConfigArr, prevent jobs, and confirm no application database sessions remain.
- Verify current backups and independent copies of the export directory before restore.
- The tool performs no DNS/application cutover, cleanup, deletion, or removal of the old clusters.
- Switching application hosts back is **not** a post-write rollback: once any writer uses the target, the old clusters no longer contain those writes.

The live safety checks require the six workloads at zero replicas, ConfigArr suspended, no active jobs, and no client sessions for the application roles on every source and target primary. The access preflight requires the exact application-database CONNECT pairs and no additional CONNECT pairs returned for the application roles on non-template databases.

## Staged GitOps checklist

This is a manual checklist for separate, reviewable GitOps revisions. This repository state is inactive preparation only: it does not suspend ConfigArr, scale down applications, enable the fence, or switch database hosts. Do not script the git pushes or activation steps. Make each edit separately, commit/review it through the normal process, push that revision, and wait for Argo CD to sync it successfully before starting the next revision.

1. Prepare a maintenance window and independently block any writers outside the six application pods. The migration fence only matches pods carrying the expected `app.kubernetes.io/instance` labels; it does not match arbitrary clients, prevent administrative connections, terminate existing sessions, or prove by itself that Cilium enforced the dataplane.
2. In `k8s/apps/media/configarr/values.yaml`, change `suspend: false` to `suspend: true`. Sync and wait for any already-running ConfigArr job to drain naturally; do not leave a job writing while applications are scaled down.
3. Scale down `chaptarr`, `prowlarr`, `qui`, `radarr`, and `sonarr` by adding `replicaCount: 0` under their top-level `home-ops-app-chart` values. Scale down Seerr by adding `replicaCount: 0` under its top-level `seerr` values. Sync and verify zero pods for all six applications, including terminating pods.
4. Only after all six applications are fully scaled down, set `migrationFence: "all"` in `k8s/apps/media/postgres/values.yaml`. Doing this after shutdown avoids abruptly terminating active application database connections. Sync, confirm the `media-postgres-migration-fence` CiliumNetworkPolicy is accepted and shown as enforced in Cilium policy state. Treat that inspection as supporting evidence, not as proof of dataplane enforcement.
5. Run:

   ```sh
   python3 migrate.py frozen
   ```

   This read-only check requires zero desired/current replicas, no remaining application pods, ConfigArr suspended, no active jobs, the exact full fence object, and zero application-role client sessions on all database primaries.
6. Take fresh physical backups of every source cluster and the shared target, and verify backup usability before continuing.
7. Run `python3 migrate.py preflight`. If successful, run the live export with `--writers-fenced`, independently copy and checksum-verify the private export directory, then restore and verify as documented above. Stop at the first failure.
8. While all writers remain frozen, replace only the literal database host `<app>-postgres-rw.media.svc.cluster.local` with `media-postgres-rw.media.svc.cluster.local` in these six values files and keys:

   - `chaptarr/values.yaml`: `Chaptarr__Postgres__Host`
   - `prowlarr/values.yaml`: `PROWLARR__POSTGRES__HOST`
   - `qui/values.yaml`: `QUI__DATABASE_HOST`
   - `radarr/values.yaml`: `RADARR__POSTGRES__HOST`
   - `seerr/values.yaml`: `DB_HOST`
   - `sonarr/values.yaml`: `SONARR__POSTGRES__HOST`

   Do not change Seerr's `postgres.clusterName`; it still names the original dedicated cluster used by the network policy and must remain `seerr-postgres`. Do not change credentials, database names, clusters, persistence, backup settings, or any other configuration in this revision.
9. Back up the restored target and verify replication/archiving before application startup.
10. In a separate revision, relax `migrationFence` to `"sources"` so restarted applications cannot write to the old clusters but can reach `media-postgres`. Sync and confirm the relaxed object is applied before starting writers.
11. Gradually restore application replicas to `1`, preferably one application at a time, checking startup and database behavior before the next. Restore ConfigArr last. A suspended CronJob may run missed schedules when unsuspended, depending on controller behavior, so inspect it before allowing normal operation.
12. Only after successful operation and separate review, clean up old clusters and temporary migration resources. Retain the original clusters and exports until rollback is no longer needed.

Rollback depends on whether applications or other writers have changed the target since the restore:

- Before the first application write, keep replicas at zero and Configarr suspended. Restore the original hosts and verify the source state. Set `migrationFence: "off"` and wait for Argo CD to remove the deny rule before restarting applications. Resume Configarr last.
- After any application write, including writes made automatically during startup, switching hosts back would discard those changes. Stop writers and restore or synchronize the latest target data into isolated recovery databases before switching back.

## Offline tests

`test_migrate.py` uses only a disposable networkless PostgreSQL container and synthetic data:

```sh
python3 -B test_migrate.py
```

It exercises snapshot export, restore, fingerprint equality, same-count row changes, sequence drift, nonempty-target refusal, and archive tamper detection.
