#!/usr/bin/env python3
"""Smoke test for SubCast's local server, using the built-in fake Chromecast.

Usage (from the repo folder, with pychromecast installed, e.g. in .venv):
    .venv/bin/python tests/smoke_test.py

Needs ffmpeg/ffprobe. Quit any running SubCast first: the test uses port 8642.
Checks: API key on every call, Host-header check, CORS only on media URLs (incl. HLS
preflight), QR image, opening a file, casting to the fake device, moving playback to a second
fake device, and a clean log file.
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
BASE = "http://127.0.0.1:8642"
failures = []


def check(name, ok, detail=""):
    print(("PASS " if ok else "FAIL ") + name + (f"  ({detail})" if detail and not ok else ""))
    if not ok:
        failures.append(name)


def req(path, key=None, method="GET", body=None, headers=None):
    h = dict(headers or {})
    if key:
        h["X-Key"] = key
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        h["Content-Type"] = "application/json"
    r = urllib.request.Request(BASE + path, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(r, timeout=60) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def main():
    try:
        urllib.request.urlopen(BASE + "/api/ping", timeout=1)
        sys.exit("SubCast is already running on port 8642: quit it first.")
    except OSError:
        pass
    tmp = Path(tempfile.mkdtemp(prefix="subcast-test-"))
    video = tmp / "test.mkv"
    srt = tmp / "test.srt"
    srt.write_text("1\n00:00:01,000 --> 00:00:03,000\nHello\n", encoding="utf-8")
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                    "testsrc=size=640x360:rate=25", "-f", "lavfi", "-i", "sine", "-i", str(srt), "-map", "0",
                    "-map", "1", "-map", "2", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-c:s", "srt",
                    "-metadata:s:s:0", "language=eng", "-t", "20", str(video)], check=True)
    env = dict(os.environ, XDG_CONFIG_HOME=str(tmp / "cfg"), XDG_CACHE_HOME=str(tmp / "cache"), SUBCAST_FAKE="1")
    cmd = [sys.executable, str(REPO / "subcast.py"), "--no-browser"]
    srv = subprocess.Popen(cmd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(50):
            time.sleep(0.2)
            try:
                urllib.request.urlopen(BASE + "/api/ping", timeout=1)
                break
            except OSError:
                pass
        cfg = json.loads((tmp / "cfg" / "subcast" / "config.json").read_text())
        key = cfg["token"]

        # --- API protection
        check("API without key is refused (also from localhost)", req("/api/state")[0] == 403)
        code, hdr, _ = req("/api/state", key)
        check("API with key works", code == 200)
        check("API sends no CORS header", "Access-Control-Allow-Origin" not in hdr)
        check("Domain-name Host is refused (DNS rebinding)",
              req("/api/state", key, headers={"Host": "evil.example:8642"})[0] == 403)
        check("localhost Host is accepted", req("/api/state", key, headers={"Host": "localhost:8642"})[0] == 200)
        check("POST without key is refused", req("/api/settings", method="POST", body={})[0] == 403)
        check("Page itself loads without key (reload keeps working)", req("/")[0] == 200)
        code, _, page = req(f"/?k={key}")
        check("Page with ?k= works", code == 200)
        check("UI loads the QR image with the key", b"/api/qr.svg?k=" in page)
        code, hdr, body = req(f"/api/qr.svg?k={key}")
        check("QR image loads with key in URL", code == 200 and body.startswith(b"<svg"), str(code))
        check("QR image refused without key", req("/api/qr.svg")[0] == 403)

        # --- open a file through a second start (like right-click > Open with)
        subprocess.run(cmd + [str(video)], env=env, timeout=120, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        st = json.loads(req("/api/state", key)[2])
        check("Second start passes the file on", st.get("media_src") == str(video), str(st.get("media_src")))
        check("Opening a non-http(s) link is refused",
              b"error" in req("/api/open", key, "POST", {"src": "file:///etc/hosts"})[2])

        # --- cast to the fake Chromecast and check the media URLs
        info = json.loads(req("/api/info", key, "POST", {"sub": "auto"})[2])
        code, _, b = req("/api/play", key, "POST", {"device": "fake1", "sub": info.get("sub"), "start": 0})
        check("Cast starts", code == 200, b.decode(errors="replace"))
        time.sleep(6)
        st = json.loads(req("/api/state", key)[2])
        check("Fake Chromecast is playing", (st.get("playing") or {}).get("state") == "PLAYING", str(st.get("playing")))
        log = (tmp / "cfg" / "subcast" / "subcast.log").read_bytes()
        m = re.search(rb"LOAD (http://[^ ]+)", log)
        check("LOAD URL found in log", bool(m))
        if m:
            url = m.group(1).decode()
            path = url.split(":8642", 1)[1]
            lan_host = url.split("/")[2]
            code, hdr, _ = req(path, headers={"Host": lan_host, "Range": "bytes=0-99"})
            check("Media URL works without API key (Chromecast)", code in (200, 206), str(code))
            check("Media URL sends CORS header", hdr.get("Access-Control-Allow-Origin") == "*")
            code, hdr, _ = req(path, method="OPTIONS", headers={"Host": lan_host, "Origin": "https://www.gstatic.com",
                                                                 "Access-Control-Request-Method": "GET",
                                                                 "Access-Control-Request-Headers": "range"})
            check("Media preflight (OPTIONS) allowed with CORS", code == 204 and
                  hdr.get("Access-Control-Allow-Origin") == "*", str(code))
            bad = re.sub(r"/m/[^/]+/", "/m/wrongtoken/", path)
            check("Media URL with wrong session token is refused", req(bad, headers={"Host": lan_host})[0] == 404)
        code, _, b = req("/api/switch_device", key, "POST", {"device": "fake2"})
        time.sleep(5)
        st = json.loads(req("/api/state", key)[2])
        check("Switching Chromecast moves playback", code == 200 and st.get("device") == "fake2" and
              (st.get("playing") or {}).get("state") == "PLAYING", b.decode(errors="replace"))
        log = (tmp / "cfg" / "subcast" / "subcast.log").read_bytes()
        check("Log file has no NUL bytes", b"\x00" not in log)
    finally:
        try:
            req("/api/quit", key, "POST", {})
        except Exception:
            pass
        time.sleep(1)
        srv.kill()
    print()
    print("All checks passed." if not failures else f"{len(failures)} check(s) failed.")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
