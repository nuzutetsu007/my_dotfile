#!/usr/bin/env python3
"""aa_race.py — download one file from several mirror URLs at once and keep the
first copy that arrives intact.

Why: Anna's Archive "Slow Partner Server" links do not support HTTP Range, so a
connection that dies at 60% cannot be resumed — it can only be restarted. They
also throttle per connection and some hosts go silent mid-transfer. Racing
several independent downloads is therefore the only reliable strategy: whoever
finishes first wins, the rest are cancelled.

Usage:
    aa_race.py --out book.epub urls.txt
    aa_race.py --out book.epub --urls urls.txt --jobs 8 --deadline 1800
    cat urls.txt | aa_race.py --out book.epub -

Exit codes: 0 success, 1 no copy could be verified, 2 bad arguments.
"""

import argparse
import hashlib
import json
import os
import queue
import sys
import threading
import time
import urllib.error
import urllib.request
import zipfile

CHUNK = 256 * 1024
UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36"
)


def human(n):
    n = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024


def verify(path, expect):
    """Return (ok, note). Structural checks catch truncated transfers that a
    plain byte count would not notice (servers do not always send a length)."""
    size = os.path.getsize(path)
    if size < 512:
        return False, f"only {size}B"
    ext = (expect or os.path.splitext(path)[1]).lower()
    try:
        if ext in (".epub", ".zip", ".apk", ".cbz"):
            with zipfile.ZipFile(path) as z:
                bad = z.testzip()
                if bad:
                    return False, f"corrupt entry {bad}"
                names = z.namelist()
                if ext == ".epub":
                    if "mimetype" not in names:
                        return False, "no mimetype entry"
                    if z.read("mimetype").strip() != b"application/epub+zip":
                        return False, "wrong mimetype"
                return True, f"{len(names)} entries"
        if ext == ".pdf":
            with open(path, "rb") as f:
                head = f.read(2048)
                if b"%PDF" not in head:
                    return False, "no %PDF header"
                f.seek(max(0, size - 4096))
                if b"%%EOF" not in f.read():
                    return False, "truncated pdf (no %%EOF)"
                return True, "pdf"
        if ext in (".mobi", ".azw", ".azw3"):
            with open(path, "rb") as f:
                f.seek(60)
                ok = f.read(8) == b"BOOKMOBI"
            return ok, "mobi header" if ok else "no BOOKMOBI header"
    except zipfile.BadZipFile as exc:
        return False, f"bad zip: {exc}"
    except Exception as exc:  # noqa: BLE001 - any parse error means unusable
        return False, f"{type(exc).__name__}: {exc}"
    return True, "size only"


class Cfg:
    def __init__(self, args):
        self.out = args.out
        self.jobs = args.jobs
        self.attempts = args.attempts
        self.timeout = args.timeout
        self.low_window = args.low_speed_window
        self.low_limit = args.low_speed_limit
        self.deadline = args.deadline
        self.expect = args.expect
        self.keep_parts = args.keep_parts


class State:
    def __init__(self):
        self.stop = threading.Event()
        self.done = threading.Event()
        self.lock = threading.Lock()
        self.winner = None
        self.note = None
        self.live = {}  # url -> (bytes, rate, started)


def fetch(url, idx, cfg, state):
    """One URL, retried until the global deadline; each attempt restarts."""
    tmp = f"{cfg.out}.part{idx}"
    for attempt in range(1, cfg.attempts + 1):
        if state.stop.is_set():
            return
        started = time.time()
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": UA, "Accept": "*/*"}
            )
            with urllib.request.urlopen(req, timeout=cfg.timeout) as resp:
                length = resp.headers.get("Content-Length")
                length = int(length) if length and length.isdigit() else None
                ctype = (resp.headers.get("Content-Type") or "").lower()
                if "text/html" in ctype:
                    raise RuntimeError("got an HTML page, not the file")
                got = 0
                mark_t, mark_b = time.time(), 0
                with open(tmp, "wb") as fh:
                    while True:
                        if state.stop.is_set():
                            return
                        chunk = resp.read(CHUNK)
                        if not chunk:
                            break
                        fh.write(chunk)
                        got += len(chunk)
                        now = time.time()
                        state.live[url] = (got, got / max(now - started, 0.001))
                        if now - mark_t >= cfg.low_window:
                            rate = (got - mark_b) / (now - mark_t)
                            if rate < cfg.low_limit:
                                raise RuntimeError(
                                    f"stalled at {human(got)} ({human(rate)}/s)"
                                )
                            mark_t, mark_b = now, got
            if length and got != length:
                raise RuntimeError(f"short read {human(got)} of {human(length)}")
            ok, note = verify(tmp, cfg.expect)
            if not ok:
                raise RuntimeError(f"verification failed: {note}")
            with state.lock:
                if state.done.is_set():
                    return
                os.replace(tmp, cfg.out)
                state.winner, state.note = url, note
                state.done.set()
                state.stop.set()
            return
        except Exception as exc:  # noqa: BLE001 - every failure means "try again"
            if state.stop.is_set():
                return
            print(f"  ! {url.split('/')[2]} try{attempt}: {str(exc)[:110]}", flush=True)
            if isinstance(exc, urllib.error.HTTPError) and exc.code in (403, 404, 410):
                return  # permanent for this link
            time.sleep(min(2 * attempt, 8))


def reporter(cfg, state, t0):
    while not state.done.is_set():
        time.sleep(5)
        if state.done.is_set():
            break
        parts = [
            f"{u.split('/')[2]}={human(b)}({human(r)}/s)"
            for u, (b, r) in list(state.live.items())[-6:]
        ]
        print(f"[{time.time() - t0:4.0f}s] " + "  ".join(parts), flush=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("sources", nargs="*", help="URLs or files with one URL per line ('-' = stdin)")
    ap.add_argument("--urls", help="file with one URL per line")
    ap.add_argument("--out", required=True, help="destination path")
    ap.add_argument("--jobs", type=int, default=6, help="parallel downloads (default 6)")
    ap.add_argument("--attempts", type=int, default=6, help="attempts per URL (default 6)")
    ap.add_argument("--timeout", type=float, default=45, help="socket timeout seconds")
    ap.add_argument("--low-speed-window", type=float, default=20, help="stall check window")
    ap.add_argument("--low-speed-limit", type=float, default=1024, help="bytes/s floor")
    ap.add_argument("--deadline", type=float, default=1800, help="total wall clock seconds")
    ap.add_argument("--expect", help="force format, e.g. .epub")
    ap.add_argument("--keep-parts", action="store_true", help="keep failed .part files")
    args = ap.parse_args()

    urls = []
    for src in args.sources + ([args.urls] if args.urls else []):
        if src == "-":
            urls += [ln.strip() for ln in sys.stdin if ln.strip()]
        elif os.path.exists(src):
            with open(src) as fh:
                urls += [ln.strip() for ln in fh if ln.strip()]
        else:
            urls.append(src)
    urls = list(dict.fromkeys(u for u in urls if u.startswith(("http://", "https://"))))
    if not urls:
        print("no URLs given", file=sys.stderr)
        return 2

    cfg = Cfg(args)
    state = State()
    t0 = time.time()
    os.makedirs(os.path.dirname(os.path.abspath(cfg.out)) or ".", exist_ok=True)

    q = queue.Queue()
    for i, u in enumerate(urls):
        q.put((i, u))

    def run():
        while not state.stop.is_set():
            try:
                i, u = q.get_nowait()
            except queue.Empty:
                return
            fetch(u, i, cfg, state)

    threads = [threading.Thread(target=run, daemon=True) for _ in range(min(cfg.jobs, len(urls)))]
    threading.Thread(target=reporter, args=(cfg, state, t0), daemon=True).start()
    for t in threads:
        t.start()

    while time.time() - t0 < cfg.deadline:
        if state.done.wait(timeout=1):
            break
    state.stop.set()
    for t in threads:
        t.join(timeout=5)

    if not state.done.is_set():
        print(f"FAILED: no verified copy after {len(urls)} links", file=sys.stderr)
        if not cfg.keep_parts:
            for i in range(len(urls)):
                try:
                    os.remove(f"{cfg.out}.part{i}")
                except OSError:
                    pass
        return 1

    size = os.path.getsize(cfg.out)
    h = hashlib.sha256()
    with open(cfg.out, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    if not cfg.keep_parts:
        for i in range(len(urls)):
            try:
                os.remove(f"{cfg.out}.part{i}")
            except OSError:
                pass
    print(json.dumps({
        "ok": True,
        "path": os.path.abspath(cfg.out),
        "bytes": size,
        "sha256": h.hexdigest(),
        "verified": state.note,
        "winner": state.winner.split("/")[2],
        "links": len(urls),
        "seconds": round(time.time() - t0, 1),
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
