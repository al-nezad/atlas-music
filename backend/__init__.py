"""Atlas Music backend: GSMTC session tracking, LRCLIB lyrics lookup, playback clock.

Public entry point: :class:`backend.service.LyricsService` (see contracts/PROTOCOL.md).
"""

__all__ = ["LyricsService"]


def __getattr__(name):  # lazy import so `import backend.normalize` stays cheap (no WinRT)
    if name == "LyricsService":
        from .service import LyricsService

        return LyricsService
    raise AttributeError(name)
