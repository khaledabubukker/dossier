# Post-mortem: Cache stampede after Redis restart, 2 July 2026

## Severity
SEV2. Degraded performance for 18 minutes; no data loss.

## Timeline
- 02:00 Scheduled Redis maintenance restarted the cache node.
- 02:00 Cache hit rate fell from 94 percent to 0 percent.
- 02:01 Database query volume rose roughly twentyfold.
- 02:03 Database CPU reached 98 percent; API latency rose to 6s.
- 02:18 Cache warmed naturally; service recovered without intervention.

## Root cause
An empty cache sent every request to the database at once. There was no request
coalescing, so a thousand concurrent requests for the same key produced a thousand
identical queries.

## Contributing factors
- Maintenance was scheduled during a low-traffic window, but low is not zero.
- No stale-while-revalidate behaviour, so every miss was a blocking miss.

## Actions taken
- Added single-flight request coalescing per cache key.
- Serve stale values for up to 30 seconds while a refresh runs in the background.
- Pre-warm the top 1000 keys after a planned restart.

## Lesson
Cache restarts are a traffic amplification event for whatever sits behind the cache.
