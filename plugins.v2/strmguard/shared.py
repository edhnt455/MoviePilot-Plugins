"""UGOS feedback and request correlation. All mutations run on Guard's event loop."""

import asyncio
import hashlib
import time
from urllib.parse import parse_qs, urlsplit

from aiohttp import web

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


class Heartbeat(asyncio.DatagramProtocol):
    def __init__(self):
        self.seen = None
        self.latest = 0
        self.pair = None
        self.pending = {}

    def datagram_received(self, data, addr):
        if addr[0] != "127.0.0.1" or len(data) > 64:
            return
        try:
            tag, sent, stamp = data.split()
            sent, stamp = int(sent), int(stamp)
        except ValueError:
            return
        if tag != b"sg1" or abs(time.time() - sent) > 10 or not 0 <= stamp <= sent + 3:
            return
        self.seen = time.monotonic()
        self.latest = max(self.latest, stamp)

    def healthy(self):
        return self.seen is not None and time.monotonic() - self.seen < 20

    def require(self):
        if not self.healthy():
            raise web.HTTPServiceUnavailable(
                text="UGOS heartbeat unavailable", headers={"Cache-Control": "no-store"}
            )

    def remaining(self, timeout):
        return max(0, self.latest + timeout - time.time())

    def consume_head(self, key, owner):
        for ticket, (wanted, user, until) in list(self.pending.items()):
            if wanted == key and owner == user and time.monotonic() < until:
                del self.pending[ticket]
                return True
        return False
