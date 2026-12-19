# Runbook: Pod OOMKilled and CrashLoopBackOff

## Symptoms
- `kubectl get pods` shows repeated restarts and status `CrashLoopBackOff`.
- Last state terminated with reason `OOMKilled`, exit code 137.
- Memory use climbs steadily between restarts rather than spiking.

## First checks
1. Read the container memory limit and compare it to the observed working set.
2. Decide whether the shape is a spike (a large request) or a slow climb (a leak).
3. Check whether traffic volume changed at the incident start.
4. Review the last deployment diff for new caching or batch sizes.

## Common causes
- The memory limit was set from an average rather than a peak.
- An unbounded in-process cache or an unbounded queue.
- A large response body buffered fully in memory instead of streamed.
- A library upgrade changed default buffer sizes.

## Resolution
- Short term: raise the memory limit and add a restart alert.
- Correct fix: bound the cache, stream large payloads, set a request size limit.
- Set requests and limits from the observed p99, not the mean.

## Rollback
Scale the deployment to the previous replica count and redeploy the previous tag.
