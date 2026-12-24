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
    def __init__(self):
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
