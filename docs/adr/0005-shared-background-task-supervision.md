# ADR 0005: Shared background Future supervision

- Status: Accepted
- Date: 2026-12-19

## Context

Background work is submitted by more than one service. `MusicService` owns separate search and candidate executors, while `AIService` owns a history-compaction executor. Their worker limits and shutdown methods are intentionally independent. Closing a shared client or cache while one of these futures is still running can cause use-after-close failures.

## Decision

Introduce `core.task_supervisor.TaskSupervisor` as a shared lifecycle coordinator for submitted futures.

- `MusicService` and `AIService` submit executor work through the same supervisor created by application bootstrap. Submission and registration share an admission lock, so work cannot be newly accepted after shutdown begins.
- The supervisor does not own or replace executors. Existing worker counts, queue policies, provider semaphores, rate limiters, and context propagation remain in their owning components.
- Application shutdown establishes one monotonic deadline, cancels futures that have not started, and waits for running futures within the remaining budget.
- If futures remain active after the deadline, dependent services and clients remain open. Python threads are not force-stopped.
- `MusicTaskQueue` remains a separate fair, bounded queue in this first increment; its existing cancellation and shutdown contract is preserved.

## Consequences

The application can observe background futures across service boundaries and avoid closing dependencies while tracked work remains active. The supervisor is additive: future producers must explicitly register their futures. It does not yet provide workload-class isolation; that is the responsibility of the subsequent Bulkhead increment.

## Validation

Unit tests cover queued-future cancellation, atomic rejection after shutdown, successful draining, timeout reporting, idempotent shutdown, and late future registration.
