"""Data model for one cancellable Telegram music-search session."""

import threading
import time
from dataclasses import dataclass, field


@dataclass
class MusicSearchSession:
    """Tracks one cancellable music-search flow for a chat."""

    session_id: int
    cancel_event: threading.Event
    trace_id: str = "-"
    clues: list[str] = field(default_factory=list)
    candidates: list[dict] = field(default_factory=list)
    audio_results: list[dict] = field(default_factory=list)
    phase: str = "lyrics_search"
    last_activity: float = field(default_factory=time.monotonic)
    started_at: float = field(default_factory=time.perf_counter)
    status_message_id: int | None = None
    results_message_id: int | None = None
    ui_message_ids: set[int] = field(default_factory=set)
    # Session-local download circuit breaker; new searches still query every provider.
    unavailable_sources: set[str] = field(default_factory=set)
    ui_lock: threading.RLock = field(default_factory=threading.RLock, repr=False)
    upload_in_progress: bool = False
    upload_delivery_confirmed: bool = False
    download_attempts: int = 0
    search_metric_recorded: bool = False
    guard_user_id: int | None = None
    guard_owner: str | None = None
    owner_id: int | None = None
    mode: str = "search"
    lyrics_mode: str = "lyrics"
    rejected_track_ids: set[str] = field(default_factory=set)
    rejected_tracks: set[tuple[str, str]] = field(default_factory=set)
    awaiting_clue_expires_at: float | None = None
    guard_reserved: bool = False
    upload_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

