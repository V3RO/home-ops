# Storage provisioning checklist

Use the existing application wrapper or infrastructure HelmRelease. Reconcile
applications with ArgoCD and infrastructure with Flux. Never patch a live
workload to switch storage.

## Choose by recovery behavior

| Data | Default | What happens after losing a node |
| --- | --- | --- |
| Persistent application state, single writer | `longhorn`, RWO, two replicas on distinct physical nodes | Reattach on an eligible survivor and rebuild the second replica. Keep last-replica drain protection. |
| PostgreSQL | Two asynchronous CNPG instances on separate nodes with `openebs-hostpath` | Fail over at the database layer. Each local claim stays on its own node. Verify WAL archiving and base backups. |
| Large persistent cache or registry | `truenas-iscsi-block`, RWO | Reattach on an eligible node. Requires TrueNAS and working CSI/iSCSI on that node. Use one writer and `Recreate` for Deployments. |
| Shared files | `truenas-nfs-media`, RWX | Remount from TrueNAS. RWX does not guarantee cross-client consistency. Keep VersityGW single-replica. Do not resize media automatically. |
| Disposable data within a pod | Bounded `emptyDir` and ephemeral-storage resource requests/limits | Rebuild after pod replacement. Budget for download time and disk pressure. |
| Disposable Tekton workspace spanning tasks | `openebs-hostpath-ephemeral` with a PipelineRun-owned claim | Local to one node; retry the run on failure. Pruning releases the claim and triggers deletion. Never use for durable data. |

Use `openebs-hostpath` for non-replicated state only with explicit acceptance
of node locality and a recovery plan. Minecraft is an exception: keep the local
world, co-locate its consumers and verify Restic recovery. Replication is not a backup.

## Before merging

1. Specify the class, access mode and size. Start from measured peak usage,
   expected growth and temporary working space. Check expansion support. A
   local quota is not preallocated space; shrinking a PVC requires migration.
2. Check [Storage & Failover](https://grafana.schober.dev/d/homelab-storage/storage-and-failover).
   For a new two-replica Longhorn claim of size S, budget 2S scheduled across
   the cluster and S on **each** potential survivor in the three-node N-1
   model. For expansion use the increase. Include both claims during migration.
   Keep the minimum `storage:lh_n1_schedule_bytes` positive with a growth margin.
   Separately check `storage:lh_n1_physical_bytes` on all three nodes against
   expected rebuild bytes and growth. Missing metrics are not spare capacity.
3. Render before and after with pinned dependencies. Check PVC identities,
   node constraints, single-writer rollout and every consumer. Protect the
   original claim from pruning. Verify recovery before moving durable data.
4. Quiesce writers, mount the source read-only and verify copied content.
   Check the live mount, application health and persistence after a restart.
   Detach the old volume separately. If writes occurred after cutover, restore
   or synchronize the latest data before switching back.

## Retirement

Check the actual PV reclaim policy, not only the current class. `Retain` leaves
storage allocated after claim removal. `Delete` may destroy data automatically.
Review released volumes by claim UID, backend handle, node, last consumer and
backup coverage. A release alert or orphan timer is not deletion approval.
Never remove backing directories manually. Get explicit approval for each
retirement scope and verify that the backend allocation is gone afterward.

```sh
kubectl --kubeconfig talos/generated/kubeconfig get storageclass
kubectl --kubeconfig talos/generated/kubeconfig get pv -o json | jq -r '.items[] | select(.status.phase == "Released") | .metadata.name'
```
