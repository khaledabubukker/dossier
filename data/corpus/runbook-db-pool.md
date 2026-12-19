# Runbook: Database connection pool saturation

## Symptoms
- API p95 latency rises sharply while CPU on the application pods stays flat.
- Logs contain `TimeoutError: QueuePool limit of size N overflow M reached`.
- Database active session count sits at or near the configured maximum.
- Error rate climbs on write endpoints before read endpoints.

## First checks
1. Compare active connections against the pool ceiling for the window.
2. Check whether a deployment landed within 30 minutes of the incident start.
3. Look for a slow query holding connections: anything above 5 seconds.
4. Confirm the replica count did not change; each replica holds its own pool.

## Common causes
- Pool size multiplied by replica count exceeds the database `max_connections`.
- A missing index turned a fast query into a table scan, so connections are held longer.
- A connection leak: a code path that does not return the connection on an error branch.
- Downstream database failover left stale connections in the pool.

## Resolution
- Short term: raise `max_connections` on the database, or reduce replicas temporarily.
- Correct fix: cap `pool_size * replicas` below `max_connections` with 20 percent headroom.
- Add a saturation alert at 80 percent of the pool ceiling.
- Set `pool_recycle` below the database idle timeout.

## Rollback
Revert the configuration change and redeploy the previous image tag.

## Escalation
If active sessions stay at maximum after the pool change, escalate to the database
on-call rather than restarting pods; repeated restarts mask a leak.
