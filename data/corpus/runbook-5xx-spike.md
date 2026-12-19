# Runbook: Sudden 5xx error spike at the API gateway

## Symptoms
- The gateway reports a step change in 5xx responses.
- The ratio of 502 and 503 to 500 indicates where the failure sits.
- Health checks may still pass while real requests fail.

## Interpreting the status codes
- 502 Bad Gateway: upstream returned something invalid, or crashed mid-response.
- 503 Service Unavailable: no healthy upstream, or the queue is full.
- 500: the application itself raised an unhandled exception.
- 504: upstream exceeded the gateway timeout; check slow dependencies.

## First checks
1. Confirm whether every replica is affected or only some.
2. Check readiness probe failures in the same window.
3. Correlate with deploy and config change timestamps.
4. Check certificate expiry if the failure began exactly on the hour.

## Resolution
- If a single replica is bad, cordon and replace it.
- If all replicas are bad and a deploy correlates, roll back first and investigate after.
- If no deploy correlates, look downstream: database, cache, third-party API.

## Rollback
`kubectl rollout undo deployment/<name> -n <namespace>`
