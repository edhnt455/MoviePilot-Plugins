"""UGOS feedback and request correlation. All mutations run on Guard's event loop."""

import hashlib
import time
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit

REDIRECT = "/api/v1/plugin/p115strmhelper/redirect_url"
UGOS = b"ugos"


def fingerprint(raw, ua):
    url = urlsplit(raw)
    if url.path.rstrip("/").lower() != REDIRECT:
        return None
    values = parse_qs(url.query)
    codes = values.get("pickcode") or values.get("id") or []
    if len(codes) != 1 or not codes[0] or not ua:
        return None
    return hashlib.sha256((codes[0] + "\0" + ua).encode()).digest()


SQL = """
SELECT coalesce(max(play_history_last_access_time), 0)
FROM public.view_video_play_history
WHERE play_history_recently_played_file_path ILIKE '%.strm'
"""


RECENT = """
SELECT play_history_last_access_time, play_history_recently_played_file_path
FROM public.view_video_play_history
WHERE play_history_recently_played_file_path ILIKE '%.strm'
AND play_history_last_access_time > $1
ORDER BY play_history_last_access_time DESC LIMIT 2
"""


async def last_ugos_play(role, since=None):
    import asyncpg

    conn = await asyncpg.connect(
        host="127.0.0.1",
        port=5433,
        database="video",
        user=role,
        timeout=0.7,
        command_timeout=0.8,
        server_settings={
            "default_transaction_read_only": "on",
            "statement_timeout": "800",
            "application_name": "STRMGuard",
        },
    )
    try:
        if since is not None:
            rows = await conn.fetch(RECENT, since)
            stamp = rows[0][0] if rows else 0
        else:
            stamp = await conn.fetchval(SQL)
        if not isinstance(stamp, int) or not 0 <= stamp <= time.time() + 3:
            raise ValueError("Invalid UGOS timestamp")
        if since is not None:
            return stamp, rows[0][1] if len(rows) == 1 else None
        return stamp
    finally:
        await conn.close(timeout=0.2)


def session_recent(row, timeout, pause):
    state = row.get("PlayState") or {}
    stamp = row.get("LastPlaybackCheckIn") or row.get("LastActivityDate")
    if not stamp:
        return not state.get("IsPaused")
    dt = datetime.fromisoformat(stamp)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return time.time() - dt.timestamp() < (pause if state.get("IsPaused") else timeout)


class Shared:
    def __init__(self, role):
        self.role = role
        self.pair = None
        self.pending = {}
        self.playbacks = {}
        self.probes = 0
        self.status = "等待首次 STRM 请求"
        self.errors = 0

    def consume_head(self, key, owner):
        for ticket, (wanted, user, until) in list(self.pending.items()):
            if wanted == key and owner == user and time.monotonic() < until:
                del self.pending[ticket]
                return True
        return False
