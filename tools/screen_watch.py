"""Let Seris "watch" your screen.

Discord doesn't let bots receive screenshare (Go Live) video, so this little
script runs on YOUR computer instead: it takes a screenshot whenever your screen
changes (at most every few seconds) and posts it to a Discord channel webhook.
Seris recognises those posts, comments on what she sees (out loud too if she's
in your voice channel), deletes the frame to keep the channel clean, and keeps
the latest frame in mind when you talk to her.

Setup (once):
    pip install mss pillow           (pillow is optional but makes uploads smaller)
    In Discord: Channel settings -> Integrations -> Webhooks -> New Webhook -> Copy Webhook URL
    Give that webhook's ID (the number in the URL after /webhooks/) to the bot as SCREEN_WEBHOOK_IDS.

Run:
    python screen_watch.py --webhook "https://discord.com/api/webhooks/..."
    (or set the SERIS_SCREEN_WEBHOOK environment variable)

Options:
    --interval 8      minimum seconds between snapshots (default 8)
    --monitor 1       which monitor to capture (1 = primary)
    --threshold 0.02  fraction of the screen that must change to send a new frame

Press Ctrl+C to stop. Nothing is sent while the screen isn't changing.
The webhook URL is a secret: anyone with it can post in that channel.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid

MARKER = "[seris-screen]"


def grab(sct, monitor_index: int):
    monitors = sct.monitors
    if monitor_index >= len(monitors):
        monitor_index = 1
    return sct.grab(monitors[monitor_index])


def fingerprint(shot, step: int = 97) -> bytes:
    """Cheap sample of the raw pixels for change detection."""
    raw = shot.bgra
    return bytes(raw[i] for i in range(0, len(raw), step * 4))


def changed_fraction(a: bytes, b: bytes) -> float:
    if not a or len(a) != len(b):
        return 1.0
    diff = sum(1 for x, y in zip(a, b) if abs(x - y) > 24)
    return diff / len(a)


def encode(shot) -> tuple[bytes, str, str]:
    try:
        from PIL import Image

        img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
        img.thumbnail((1600, 1600))
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=80)
        return buf.getvalue(), "screen.jpg", "image/jpeg"
    except ImportError:
        import mss.tools

        return mss.tools.to_png(shot.rgb, shot.size), "screen.png", "image/png"


def post(webhook: str, data: bytes, filename: str, mime: str) -> None:
    boundary = uuid.uuid4().hex
    payload = json.dumps({"content": MARKER, "username": "screen", "allowed_mentions": {"parse": []}})
    body = (
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"payload_json\"\r\n"
        f"Content-Type: application/json\r\n\r\n{payload}\r\n"
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"files[0]\"; filename=\"{filename}\"\r\n"
        f"Content-Type: {mime}\r\n\r\n"
    ).encode() + data + f"\r\n--{boundary}--\r\n".encode()
    req = urllib.request.Request(
        webhook, data=body, method="POST",
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}", "User-Agent": "seris-screen-watch/1.0"},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        resp.read()


def main() -> int:
    parser = argparse.ArgumentParser(description="Send your screen to Seris.")
    parser.add_argument("--webhook", default=os.environ.get("SERIS_SCREEN_WEBHOOK"))
    parser.add_argument("--interval", type=float, default=8.0)
    parser.add_argument("--monitor", type=int, default=1)
    parser.add_argument("--threshold", type=float, default=0.02)
    args = parser.parse_args()
    if not args.webhook or "/api/webhooks/" not in args.webhook:
        print("Give the Discord webhook URL with --webhook or SERIS_SCREEN_WEBHOOK.")
        return 1
    try:
        import mss
    except ImportError:
        print("Missing dependency. Run:  pip install mss pillow")
        return 1

    print("Seris is watching your screen. Ctrl+C to stop.")
    last_print = b""
    with mss.mss() as sct:
        while True:
            started = time.monotonic()
            try:
                shot = grab(sct, args.monitor)
                fp = fingerprint(shot)
                if changed_fraction(last_print, fp) >= args.threshold:
                    data, name, mime = encode(shot)
                    post(args.webhook, data, name, mime)
                    last_print = fp
                    print(time.strftime("%H:%M:%S"), f"sent frame ({len(data) // 1024} KB)")
            except urllib.error.HTTPError as exc:
                print("Webhook error:", exc.code, exc.read()[:200])
                if exc.code == 429:
                    time.sleep(10)
            except KeyboardInterrupt:
                raise
            except Exception as exc:  # keep running through transient errors
                print("Error:", exc)
            time.sleep(max(0.5, args.interval - (time.monotonic() - started)))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nStopped.")
