"""Temporary tournament pause; checked on each command without a restart."""

from datetime import datetime, timezone


# Resume at midnight on September 25, 2026 in Europe/Amsterdam.
PLAYLIST_GUARD_RESUMES_AT = datetime(2026, 9, 24, 22, tzinfo=timezone.utc)


def playlist_guard_paused(now=None):
    if now is None:
        now = datetime.now(timezone.utc)
    return now < PLAYLIST_GUARD_RESUMES_AT
