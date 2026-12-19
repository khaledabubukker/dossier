# Post-mortem: Checkout outage, 14 March 2026

## Severity
SEV1. Checkout was unavailable for 42 minutes.

## Timeline
- 09:14 Deployment of release 4.12 completed.
- 09:19 p95 latency on checkout rose from 180ms to 4.2s.
- 09:23 First alert fired on error rate.
- 09:31 On-call identified connection pool exhaustion.
- 09:44 Replica count reduced from 12 to 6 as a mitigation; latency improved.
- 09:56 Release 4.12 rolled back; service recovered fully.

## Root cause
Release 4.12 raised the per-replica connection pool from 5 to 10 while the replica
count stayed at 12. That requested 120 connections against a database ceiling of 100.
The pool change had been tested in staging, where only 2 replicas run, so the ceiling
was never approached.

## What went wrong beyond the bug
- Staging replica count did not match production, so the test could not catch it.
- There was no alert on pool saturation, only on user-visible error rate.
- The rollback took 12 minutes because the previous image tag had to be looked up by hand.

## Actions taken
- Added a saturation alert at 80 percent of the pool ceiling.
- Pinned staging replica count to a fixed ratio of production.
- Image tags now include the commit SHA so rollback targets are unambiguous.

## Lesson
A per-replica setting is a cluster-wide setting multiplied by the replica count.
Always reason about the total, not the per-instance value.
