# ADR 0006: Modular Music Subsystem

- Status: Accepted
- Date: 2026-12-19

## Context

The legacy music services combine provider orchestration, lyric matching,
ranking, and Telegram flow control. Provider timeouts must not erase results
already returned by another audio source, and lyric-candidate verification
must not become a hard dependency for audio discovery.

## Decision

Introduce the dedicated music package incrementally. The first operational
slice uses typed provider outcomes, monotonic search deadlines, independent
provider adapters, and bounded audio discovery. Existing service methods
remain compatibility entry points while the new adapter path is validated.

## Invariants

1. Provider statuses distinguish ok, partial, empty, timeout, rate_limited,
   error, and cancelled. Only empty means a completed search found nothing.
2. Every provider has a deadline shorter than the containing audio stage.
   A provider timeout/rate limit/error cannot discard another provider's items.
3. Audio discovery reports partial when candidates exist but at least one
   provider degraded. No-results is reported only when no provider returned
   candidates; degradation remains visible in logs and outcome metadata.
4. A single or weakly verified lyrics candidate set does not suppress a parallel
   direct search using the original user query. Both paths share one stage deadline.
5. Deobfuscation retries are not started when the remaining stage budget is
   below the minimum useful retry window.
6. Domain and ports remain independent of Telegram, SQLite, and HTTP clients.

## Consequences

The new AudioDiscovery orchestrator runs provider adapters independently and
returns a typed aggregate outcome. A legacy adapter maps existing synchronous
YouTube and SoundCloud methods to the new port without changing their public
call sites. The handler can request a concurrent direct-query fallback when
lyrics yields one candidate or a weakly verified top candidate.

The legacy search methods, download queue, Telegram callback state, and
existing SQLite cache schema are retained. They will be migrated in later
increments after regression tests pass.

## Validation

Unit tests cover provider timeout isolation, partial success, empty results,
provider exceptions, monotonic deadline capping, and import boundaries.
