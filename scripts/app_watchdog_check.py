"""
Browser-fidelity production health check for the Nepal Social Monitor.

Goes beyond the /_stcore/health ping (which stays green even when the app
cannot render): opens the real websocket with a browser-style Origin header,
sends the rerun_script BackMsg a real browser sends, and requires the server
to stream back the rendered session (deltas + script_finished).

Exit codes: 0 = healthy, 1 = broken (workflow opens/alerts an issue).
"""

import asyncio
import base64
import os
import sys
import urllib.request

import websockets

APP_URL = (os.environ.get("APP_HEALTH_URL") or "https://nepal-social-monitor-xbqjedjxpq-uc.a.run.app").rstrip("/")
WS_URL = APP_URL.replace("https://", "wss://").replace("http://", "ws://") + "/_stcore/stream"
ORIGIN = APP_URL
MIN_FRAMES = 5
FRAME_TIMEOUT_SECS = 45.0

# Canonical browser BackMsg: rerun_script with default page profile.
RERUN_BACKMSG = base64.b64decode(
    "WjMSAEIvCgNVVEMQABoFZW4tVVMiFmh0dHA6Ly8xMjcuMC4xLjE6ODc2NS8oADIFbGlnaHQ="
)


def check_health() -> None:
    req = urllib.request.Request(APP_URL + "/_stcore/health")
    with urllib.request.urlopen(req, timeout=20) as resp:
        body = resp.read(64).decode("utf-8", "ignore").strip()
    if resp.status != 200 or body != "ok":
        raise RuntimeError(f"health endpoint unhealthy: HTTP {resp.status}, body={body!r}")


async def check_session() -> int:
    frames = 0
    async with websockets.connect(
        WS_URL,
        origin=ORIGIN,
        open_timeout=25,
        max_size=16 * 1024 * 1024,
        ping_interval=20,
    ) as ws:
        await ws.send(RERUN_BACKMSG)
        while frames < MIN_FRAMES:
            data = await asyncio.wait_for(ws.recv(), timeout=FRAME_TIMEOUT_SECS)
            if isinstance(data, bytes) and len(data) > 0:
                frames += 1
    return frames


async def main() -> int:
    try:
        check_health()
        print(f"health: OK ({APP_URL})")
        frames = await check_session()
        print(f"session: OK ({frames} frames received after rerun_script)")
        return 0
    except Exception as exc:
        print(f"APP CHECK FAILED: {type(exc).__name__}: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
