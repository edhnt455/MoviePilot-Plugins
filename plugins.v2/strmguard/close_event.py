"""Read only a bounded tail of the optional, read-only UGOS log mount."""

import os
import re
import stat

LOG = "/run/strmguard/transcode_serv.slog"
LIMIT = 2 * 1024 * 1024
OPEN = re.compile(
    rb"warpGetInfoV2 call warpGetInfo start for <(.+?)>, timestamp:(\d{13}), taskID:([\w-]{32}), srcType:2\b"
)
CLOSE = re.compile(rb"warpCloseV2 timestamp:(\d{13}), taskId:([\w-]{32}), srcType:2\b")
DONE = re.compile(rb"TranscodeDestroy end taskId:([\w-]{32}), cost:")


def confirmed(path, stamp, admitted, now):
    with open(LOG, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink == 0:
            raise OSError("Log rotated or unavailable")
        if info.st_size > LIMIT:
            stream.seek(-LIMIT, os.SEEK_END)
            stream.readline(LIMIT)
        tail = stream.read(LIMIT)
    return matches(tail, path.encode(), stamp, admitted, now)


def matches(tail, path, stamp, admitted, now):
    # An ID may be reused. Only the latest open for this exact path counts.
    task = closed = None
    done = False
    for line in tail.splitlines():
        if b"warpGetInfoV2" in line:
            start = OPEN.search(line)
            if not start:
                if path in line:
                    return False
                continue
            name, when, ident = start.groups()
            if name == path:
                task, opened = ident, int(when)
                closed, done = None, False
            elif task == ident:
                return False
        elif task and b"warpCloseV2" in line:
            close = CLOSE.search(line)
            if close and close[2] == task:
                closed, done = int(close[1]), False
        elif closed and b"TranscodeDestroy end" in line:
            end = DONE.search(line)
            if end and end[1] == task:
                done = True
    if not done or not (opened < closed <= now * 1000) or closed // 1000 != stamp:
        return False
    # An older close must never release a newly issued direct link.
    return admitted is None or (
        opened <= admitted * 1000 <= closed and admitted - opened / 1000 <= 8
    )
