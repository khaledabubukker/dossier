# Runbook: Node disk pressure and evicted pods

## Symptoms
- Node condition `DiskPressure` is true.
- Pods are evicted with the message `The node was low on resource: ephemeral-storage`.
- Writes begin failing before the volume reports 100 percent full.

## First checks
1. Identify what grew: container logs, image layers, or an application temp directory.
2. Check inode usage as well as byte usage; inode exhaustion looks like a full disk.
3. Find the largest directories under the kubelet root.

## Common causes
- Log rotation is not configured, so a chatty container fills the node.
- Unused image layers were never garbage collected.
- An application writes temporary files without cleaning up on an error path.

## Resolution
- Short term: prune unused images and truncate the largest log files.
- Correct fix: configure log rotation with a size cap, set `ephemeral-storage` limits
  on pods, and write temporary files to a mounted volume with its own quota.

## Rollback
Not applicable; this is a capacity fix rather than a code change.
