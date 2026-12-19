# Music subsystem architecture

The new music subsystem is introduced incrementally under music/. The legacy
handlers/, services/, and storage/ modules remain active until each scenario
has a tested replacement.

## Target dependency direction

    presentation/telegram -> application -> domain
                                  |
                                  v
                                 ports <- infrastructure

- domain/: pure models, policies, and typed outcomes. Provider metadata is
  sanitized before crossing this boundary. No Telegram, SQLite, HTTP, yt-dlp,
  or application configuration imports.
- application/: user scenarios and orchestration. Depends on domain and
  ports, never on concrete adapters.
- ports/: protocols describing provider, persistence, cache, and queue
  capabilities required by application use cases.
- infrastructure/: YouTube, SoundCloud, Genius, LRCLIB, Shazam, SQLite,
  cache, concurrency, and task execution adapters.
- presentation/telegram/: update routing, callback decoding, guards,
  keyboards, rendering, and delivery. No provider or SQL access. The first
  move-only extraction places the lyrics pagination state/rendering helpers
  and the search-session data model here; legacy imports remain re-exported
  from `handlers.music_handlers` until the deprecation gates are met.
- bootstrap/: constructs adapters and use cases and owns their lifecycle.
- facade.py: temporary compatibility boundary for legacy callers.

## Provider result contract

The new ProviderOutcome distinguishes:

| Status | Meaning |
|---|---|
| ok | Provider completed and returned one or more items |
| empty | Provider completed successfully and found no items |
| rate_limited | Provider rejected/throttled the request |
| timeout | Provider did not complete within its deadline |
| error | Provider or adapter failed |
| cancelled | Operation was cancelled |

Only empty may drive a not-found decision. Timeouts, rate limits, and errors
must be handled through retry/fallback policy, not negative caching.

## Migration order

1. Domain models, provider outcomes, ports, and dependency tests.
2. Provider adapters and explicit timeout/rate-limit mapping.
3. Search use case, candidate collection, matching, ranking, and direct-query fallback for a single or weakly verified lyric candidate set.
4. Download and media resolution.
5. Lyrics and recognition.
6. Popular artist catalogue.
7. Telegram presentation, callback codec, and session ownership.
8. Cache policy split, single-flight, lifecycle, and removal of legacy code.

Every slice must preserve existing regression coverage, update documentation,
and be independently testable before runtime wiring is switched. The
`handlers.music_handlers` compatibility exports are tracked in
`docs/DEPRECATIONS.md`; removal requires all internal callers and tests to use
the replacement paths and the listed review gate.

The Telegram session/worker extraction has an additional prerequisite: before
introducing a SessionStore or WorkerCoordinator, document and test resource
ownership. A request guard reservation must have exactly one owner at a time
(pending queue item, active worker, or cleanup path); cancellation and shutdown
must release it exactly once. Upload semaphore acquisition likewise belongs
to the active operation and must be released by its cleanup path. No download
flow is moved until these invariants have regression coverage.

## Known issues and roadmap

### Known issues

- YouTube may reject a download with a sign-in or bot-check challenge. The
  application does not attempt CAPTCHA solving or use yt-dlp's `--cookies` /
  `--cookies-from-browser` options. It marks YouTube unavailable for the
  current search session, removes all YouTube choices from that session's
  results, and leaves other providers available for explicit user selection.
  Starting «Новый поиск» creates a fresh session and resets this provider
  availability state. A video-specific age restriction does not disable
  YouTube for the session.
- Provider-title parsing is heuristic. It supports `Artist - Title`, some
  hyphenated artist names, and common quote styles, but ambiguous titles may
  not yield an artist. In that case the internal candidate can keep
  `artist=None`; Telegram displays «Неизвестный исполнитель» rather than
  treating an uploader/channel label as the artist.
- Runtime logs have shown transient `ProxyError` / `SSLError` failures in
  Telegram callback or message delivery, SoundCloud read timeouts, and
  `lyrics_candidates` cascade timeouts. These are network/provider failures,
  not evidence that every search path failed: a completed direct-audio path
  may still return results. Inspect per-provider outcomes and `degraded_paths`
  when diagnosing a partial result.

### Roadmap

- Keep provider fallback bounded and session-scoped; do not automatically
  cycle through other YouTube buttons after a provider-wide bot-check.
- Add focused regression coverage when provider error wording, title parsing,
  or network recovery policy changes.
- Improve artist resolution only from explicit track metadata or a
  confidently parsed provider title; do not promote uploader/channel names
  without evidence.
