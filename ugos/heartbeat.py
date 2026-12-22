"""One-way local heartbeat. No SQL server, identifiers or credentials exposed."""

import socket
import subprocess
import sys
import time

SQL = """
SELECT coalesce(max(play_history_last_access_time), 0)
FROM public.view_video_play_history
WHERE play_history_recently_played_file_path ILIKE '%.strm'
  AND play_history_last_access_time >= extract(epoch FROM now())::bigint - 86400
"""


def sample():
    result = subprocess.run(
        [
            "/usr/bin/psql",
            "-X",
            "-w",
            "-At",
            "-v",
            "ON_ERROR_STOP=1",
            "-h",
            "/var/run/postgresql",
            "-p",
            "5433",
            "-d",
            "video",
            "-c",
            SQL,
        ],
        env={
            "PGOPTIONS": "-c default_transaction_read_only=on -c statement_timeout=2500",
            "PGCONNECT_TIMEOUT": "2",
        },
        capture_output=True,
        text=True,
        timeout=4,
        check=True,
    )
    stamp = int(result.stdout.strip())
    if not 0 <= stamp <= time.time() + 2:
        raise ValueError("Unexpected time unit")
    return stamp


def main():
    failed = False
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        while True:
            try:
                payload = f"sg1 {int(time.time())} {sample()}"
                sock.sendto(payload.encode("ascii"), ("127.0.0.1", 19092))
                if failed:
                    print("UGOS playback query recovered", flush=True)
                failed = False
            except (ValueError, OSError, subprocess.SubprocessError) as exc:
                if not failed:
                    print(
                        "UGOS playback query failed:",
                        type(exc).__name__,
                        file=sys.stderr,
                    )
                failed = True
            time.sleep(5)


if __name__ == "__main__":
    main()
